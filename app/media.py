"""ffmpeg wrappers. No opinions about styling live here — that is the n8n Code
node's job. This module probes, extracts, burns and thumbnails, and cuts and
joins the pieces of a long reel (see longreel.py)."""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
from typing import Any

FONTS_DIR = os.environ.get("FONTS_DIR", "/usr/share/fonts/truetype/captions")


async def run(cmd: list[str], timeout: float = 300.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"timed out after {timeout:.0f}s: {cmd[0]}")
    return proc.returncode or 0, out, err


def _rotation(stream: dict) -> int:
    """Phone footage carries its orientation as metadata, not baked-in pixels."""
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            return int(round(float(sd["rotation"]))) % 360
    tag = (stream.get("tags") or {}).get("rotate")
    if tag is not None:
        try:
            return int(round(float(tag))) % 360
        except ValueError:
            pass
    return 0


async def probe(path: Path) -> dict[str, Any]:
    code, out, err = await run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)], timeout=30)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-400:] or "ffprobe failed")

    info = json.loads(out)
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise RuntimeError("file has no video stream")

    w, h = int(video["width"]), int(video["height"])
    # ffmpeg auto-inserts the rotation before any -vf filter, so the subtitles
    # filter sees display-oriented frames. Report those dimensions, or a portrait
    # reel shot sideways gets its captions positioned against 1920x1080.
    if _rotation(video) % 180 == 90:
        w, h = h, w

    duration = 0.0
    for candidate in (info.get("format", {}).get("duration"), video.get("duration")):
        try:
            duration = float(candidate)
            break
        except (TypeError, ValueError):
            continue

    return {"width": w, "height": h, "duration": duration,
            "acodec": (audio or {}).get("codec_name"), "has_audio": audio is not None}


async def extract_audio(src: Path, dst: Path) -> None:
    """16 kHz mono mp3 — exactly what Whisper resamples to internally, so this
    discards nothing it would have used, and a 10s clip lands around 80 KB."""
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-y", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "64k", "-threads", "1", str(dst)], timeout=120)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-400:] or "audio extract failed")


def _escape(value: str) -> str:
    """Escape a path for use *inside* an ffmpeg filter argument."""
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


async def burn(src: Path, ass: Path, dst: Path, acodec: str | None) -> None:
    vf = f"subtitles='{_escape(str(ass))}':fontsdir='{_escape(FONTS_DIR)}'"
    # Re-muxing AAC is free; anything else (Opus in webm, say) has to be
    # converted or it cannot live in an mp4 container.
    audio_args = ["-c:a", "copy"] if acodec == "aac" else ["-c:a", "aac", "-b:a", "128k"]
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-y", "-i", str(src), "-vf", vf,
         "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-threads", "1",
         *audio_args, "-movflags", "+faststart", str(dst)], timeout=900)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-600:] or "burn failed")


async def poster(src: Path, dst: Path, at: float) -> None:
    """Thumbnail from the *rendered* clip, so the list shows the captions."""
    await run(
        ["nice", "-n", "15", "ffmpeg", "-y", "-ss", f"{max(0.0, at):.2f}", "-i", str(src),
         "-frames:v", "1", "-vf", "scale=200:-2", "-q:v", "6", "-threads", "1", str(dst)],
        timeout=60)


# ------------------------------------------------------------------ long reels
#
# A long reel is a handful of ~10s clips cut and joined into one. Everything
# below exists for that, and three decisions shape all of it:
#
#   * Pieces are cut from the ORIGINAL clips, never from an intermediate, so the
#     picture is encoded once here and once more when the captions are burned.
#   * Every piece carries PCM audio in Matroska and the join is a stream copy.
#     AAC pieces joined the same way each bring ~21 ms of encoder priming, and
#     across forty cuts that is most of a second of drift between mouth and
#     voice. PCM has none; AAC is encoded exactly once, at the very end.
#   * One ffmpeg per piece, not one filtergraph for the whole reel. `split` into
#     forty `trim`s holds every decoded frame for the later branches in memory,
#     and this container has 900 MB.
#
# Cut points are on a 24 fps grid (`longreel.q_*`), so a piece's video and audio
# are the same length by construction rather than by luck.

LR_W, LR_H, LR_FPS = 720, 1280, 24
PROXY_W, PROXY_H = 360, 640
# Reels are listened to on phones next to everything else in the feed; -14 LUFS
# is where the platforms normalise to, so nothing gets turned down or up there.
TARGET_LUFS = -14.0
MAX_GAIN_DB = 20.0

# One encode at a time across the whole app: the caption burns and the long-reel
# pieces share a single core (`cpus: 1.0`), and two x264s side by side only
# make both slower while doubling the memory.
ENCODE_LOCK = asyncio.Lock()


def _f(v: float) -> str:
    return f"{v:.4f}"


async def av_info(path: Path) -> dict[str, Any]:
    """Like `probe`, but with the video and audio durations kept apart.

    A container's duration is the longer of the two. Cutting a clip whose audio
    runs 0.2s past its picture to that length and joining it to the next would
    leave the picture short and push every later piece out of sync.
    """
    code, out, err = await run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)], timeout=30)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-400:] or "ffprobe failed")
    info = json.loads(out)
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise RuntimeError("file has no video stream")

    def stream_dur(s: dict | None) -> float | None:
        if s is None:
            return None
        for cand in (s.get("duration"), (s.get("tags") or {}).get("DURATION")):
            if cand is None:
                continue
            try:
                return float(cand)
            except (TypeError, ValueError):
                pass
            try:                      # Matroska keeps it as HH:MM:SS.nnnnnnnnn
                h, m, sec = str(cand).split(":")
                return int(h) * 3600 + int(m) * 60 + float(sec)
            except ValueError:
                pass
        return None

    fmt_dur = None
    try:
        fmt_dur = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        pass
    vdur = stream_dur(video) or fmt_dur or 0.0
    adur = stream_dur(audio) if audio is not None else None
    if audio is not None and adur is None:
        adur = fmt_dur
    w, h = int(video["width"]), int(video["height"])
    if _rotation(video) % 180 == 90:
        w, h = h, w
    return {"width": w, "height": h, "vdur": vdur, "adur": adur,
            "has_audio": audio is not None, "acodec": (audio or {}).get("codec_name")}


async def loudness(path: Path) -> float | None:
    """Integrated loudness in LUFS, or None for silence / no audio."""
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-vn", "-af", "loudnorm=print_format=json", "-f", "null", "-"], timeout=180)
    text = err.decode("utf-8", "replace")
    start = text.rfind("{")
    end = text.rfind("}")
    if code != 0 or start < 0 or end < start:
        return None
    try:
        value = float(json.loads(text[start:end + 1])["input_i"])
    except (KeyError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > -70 else None


def gain_for(lufs: float | None, target: float = TARGET_LUFS) -> float:
    """dB to bring a clip to the target. Clamped: a clip that measured -60 is
    almost certainly silence with a little noise, and +46 dB of that is a hiss."""
    if lufs is None:
        return 0.0
    return max(-MAX_GAIN_DB, min(MAX_GAIN_DB, target - lufs))


def _video_chain(w: int, h: int, zoom: bool = False) -> str:
    chain = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={LR_FPS},"
             # A picture that ends a frame early is held, never left short.
             "tpad=stop_mode=clone:stop_duration=1")
    if zoom:
        # 110%, centred. Alternating this at every cut is what makes a jump cut
        # read as a second camera instead of a glitch.
        zw, zh = int(round(w * 1.1 / 2)) * 2, int(round(h * 1.1 / 2)) * 2
        chain += f",scale={zw}:{zh}:flags=bicubic,crop={w}:{h}"
    return chain + ",format=yuv420p"


# 48 kHz over 24 fps is exactly 2000 samples a frame, so a piece's length can be
# stated as a whole number of frames for the picture AND of samples for the
# sound, with no rounding anywhere. That is what keeps forty joins in sync.
SAMPLES_PER_FRAME = 48000 // LR_FPS


def _audio_chain(gain_db: float, frames: int, fades: bool = False) -> str:
    dur = frames / LR_FPS
    chain = ("aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo,"
             "asetpts=N/SR/TB,"
             f"volume={gain_db:.2f}dB,alimiter=limit=0.891:level=0:latency=1")
    if fades and dur > 0.05:
        # 8–12 ms each side: inaudible as a fade, but it removes the click a
        # waveform makes when it is cut away from zero.
        chain += f",afade=t=in:d=0.008,afade=t=out:st={_f(dur - 0.012)}:d=0.012"
    return chain + f",apad,atrim=end_sample={frames * SAMPLES_PER_FRAME}"


def _silence_input(has_audio: bool) -> tuple[list[str], list[str]]:
    """A clip without a soundtrack still needs one, or the join has a hole."""
    if has_audio:
        return [], ["-map", "0:v:0", "-map", "0:a:0"]
    return (["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"],
            ["-map", "0:v:0", "-map", "1:a:0"])


async def lr_proxy_part(src: Path, dst: Path, *, frames: int, gain_db: float,
                        has_audio: bool) -> None:
    """A small copy of one clip: what Whisper listens to, and what Gemini
    watches. Exactly `frames` long, picture and sound, so the proxies laid end
    to end ARE the timeline every cut is measured on."""
    extra_in, maps = _silence_input(has_audio)
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-y", "-i", str(src), *extra_in, *maps,
         "-frames:v", str(frames),
         "-vf", _video_chain(PROXY_W, PROXY_H),
         "-af", _audio_chain(gain_db, frames),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-g", "48",
         "-threads", "1", "-c:a", "pcm_s16le", str(dst)], timeout=300)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-500:] or "proxy failed")


async def lr_piece(src: Path, dst: Path, *, start_frame: int, frames: int, gain_db: float,
                   has_audio: bool, zoom: bool) -> None:
    """One kept stretch of one clip, at full size. `-ss` before `-i` is frame-
    accurate when re-encoding, and only decodes from the nearest keyframe. The
    seek lands a tenth of a millisecond early so a frame sitting exactly on the
    cut is not rounded away."""
    extra_in, maps = _silence_input(has_audio)
    start = max(0.0, start_frame / LR_FPS - 0.0001)
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-y", "-ss", f"{start:.6f}", "-i", str(src),
         *extra_in, *maps, "-frames:v", str(frames),
         "-vf", _video_chain(LR_W, LR_H, zoom),
         "-af", _audio_chain(gain_db, frames, fades=True),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-g", "48",
         "-threads", "1", "-c:a", "pcm_s16le", str(dst)], timeout=300)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-500:] or "cutting a piece failed")


async def lr_concat(pieces: list[Path], dst: Path) -> None:
    """Stream-copy join. Every piece came out of the same command line, so they
    share one set of encoder parameters and the copy is clean."""
    listing = dst.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in pieces), encoding="utf-8")
    try:
        code, _, err = await run(
            ["nice", "-n", "10", "ffmpeg", "-y", "-f", "concat", "-safe", "0",
             "-i", str(listing), "-map", "0", "-c", "copy", str(dst)], timeout=300)
    finally:
        listing.unlink(missing_ok=True)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-500:] or "joining failed")


async def lr_finalize(src: Path, dst: Path, *, audio_kbps: int = 192, mono: bool = False) -> None:
    """Picture copied, audio encoded to AAC exactly once. Also used to turn the
    proxy into an mp4 Gemini will accept (it does not take Matroska)."""
    channels = ["-ac", "1"] if mono else []
    code, _, err = await run(
        ["nice", "-n", "10", "ffmpeg", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0",
         "-c:v", "copy", "-c:a", "aac", "-b:a", f"{audio_kbps}k", *channels,
         "-movflags", "+faststart", str(dst)], timeout=600)
    if code != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[-500:] or "finishing failed")
