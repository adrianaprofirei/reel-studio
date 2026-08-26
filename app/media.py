"""ffmpeg wrappers. No opinions about styling live here — that is the n8n Code
node's job. This module only probes, extracts, burns and thumbnails."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

FONTS_DIR = os.environ.get("FONTS_DIR", "/usr/share/fonts/truetype/montserrat")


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
