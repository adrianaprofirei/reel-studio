#!/usr/bin/env python3
"""The long-reel renderer, end to end on synthetic clips. No network, no cost.

Each source clip has "words": a 440 Hz beep and, at exactly the same moments, a
white flash. After cutting, joining and the final AAC encode, every beep and
every flash must still be where `remap_words` says it is, and on top of each
other. That is the property the whole frame/sample-exact design exists for —
if forty joins drifted, this is where it would show.

    docker run --rm -v "$PWD:/w" -v "$PWD/app:/app" \\
      -w /w --entrypoint python captions-api:latest /w/test-longreel-media.py
"""

import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/app")

import longreel as lr   # noqa: E402
import media            # noqa: E402

TMP = Path(tempfile.mkdtemp())
passed = failed = 0


def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok    {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}" + (f" — {detail}" if detail else ""))


# Beeps ("words") per clip, in clip-local seconds. The long gaps get shortened.
BEEPS = [
    [(1.50, 1.80), (2.00, 2.25), (5.00, 5.40), (7.60, 7.90)],
    [(0.40, 0.70), (3.90, 4.30), (4.45, 4.70)],
    [(2.20, 2.60), (6.00, 6.30), (9.20, 9.55)],
]
VOLUMES = [0.4, 1.0, 0.6]            # deliberately unequal, all within the +20 dB cap
SIZES = ["720x1280", "1080x1920", "720x1280"]   # one clip at another size
DUR = 10.0


def make_clip(i: int) -> Path:
    windows = "+".join(f"between(t,{a},{b})" for a, b in BEEPS[i])
    out = TMP / f"src{i}.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"color=c=0x203040:s={SIZES[i]}:r=24:d={DUR}",
         "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={DUR}",
         "-filter_complex",
         f"[0:v]drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{windows}'[v];"
         f"[1:a]volume='if({windows},{VOLUMES[i]},0)':eval=frame,aformat=channel_layouts=stereo[a]",
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(out)], check=True)
    return out


def audio_onsets(path: Path, duration: float) -> list[float]:
    r = subprocess.run(["ffmpeg", "-v", "info", "-i", str(path), "-vn",
                        "-af", "silencedetect=n=-35dB:d=0.05", "-f", "null", "-"],
                       capture_output=True, text=True)
    # silencedetect also reports the end of the file as the end of a silence.
    return [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", r.stderr)
            if float(x) < duration - 0.05]


def flash_onsets(path: Path) -> list[float]:
    r = subprocess.run(["ffprobe", "-v", "error", "-f", "lavfi",
                        "-i", f"movie={path},signalstats",
                        "-show_entries", "frame=pts_time:frame_tags=lavfi.signalstats.YAVG",
                        "-of", "json"], capture_output=True, text=True)
    frames = json.loads(r.stdout).get("frames", [])
    out, was = [], False
    for f in frames:
        y = float(f.get("tags", {}).get("lavfi.signalstats.YAVG", 0))
        bright = y > 180
        if bright and not was:
            out.append(float(f["pts_time"]))
        was = bright
    return out


def count(path: Path, stream: str) -> int:
    key = "nb_read_frames" if stream == "v" else "nb_read_packets"
    r = subprocess.run(["ffprobe", "-v", "error", "-count_frames" if stream == "v" else "-count_packets",
                        "-select_streams", f"{stream}:0", "-show_entries", f"stream={key}",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return int(r.stdout.strip() or 0)


async def main() -> None:
    srcs = [make_clip(i) for i in range(3)]
    work = TMP / "work"
    work.mkdir()

    print("\n=== measuring and proxying the clips ===")
    timeline, offset = [], 0.0
    for i, src in enumerate(srcs):
        info = await media.av_info(src)
        frames = int(min(info["vdur"], info["adur"]) * 24 + 1e-6)
        lufs = await media.loudness(src)
        timeline.append({"i": i, "src": str(src), "offset": offset, "dur": frames / 24,
                         "frames": frames, "gain": media.gain_for(lufs),
                         "has_audio": True})
        offset += frames / 24
    check("every clip measured at 240 frames", all(t["frames"] == 240 for t in timeline),
          str([t["frames"] for t in timeline]))
    gains = [t["gain"] for t in timeline]
    check("quiet clips get more gain than loud ones", gains[0] > gains[2] > gains[1], str(gains))
    check("gain is capped at +20 dB for near-silence", media.gain_for(-60.0) == 20.0)
    check("and nothing for silence", media.gain_for(None) == 0.0)
    check("a loud clip is turned down", media.gain_for(-10.0) == -4.0)

    proxies = []
    for t in timeline:
        dst = work / f"proxy-{t['i']}.mkv"
        await media.lr_proxy_part(Path(t["src"]), dst, frames=t["frames"],
                                  gain_db=t["gain"], has_audio=True)
        proxies.append(dst)
    levels = [await media.loudness(p) for p in proxies]
    check("after gain, the clips are within 1.5 LU of each other",
          max(levels) - min(levels) < 1.5, str(levels))
    proxy = work / "proxy.mkv"
    await media.lr_concat(proxies, proxy)
    pinfo = await media.av_info(proxy)
    check("the proxy is exactly the three clips long",
          abs(pinfo["vdur"] - 30.0) < 0.05 and abs((pinfo["adur"] or 0) - 30.0) < 0.05,
          f"v {pinfo['vdur']} a {pinfo['adur']}")
    check("the proxy is small", proxy.stat().st_size < 12_000_000, f"{proxy.stat().st_size}")

    print("\n=== cutting with the free editor ===")
    words = [{"text": f"w{i}{k}", "start": t["offset"] + a, "end": t["offset"] + b}
             for i, t in enumerate(timeline) for k, (a, b) in enumerate(BEEPS[i])]
    segments = lr.segments_of(timeline)
    pieces, notes = lr.rules_edl(segments, words, shorten_pauses=True, pause_max=0.55)
    lr.assign_zoom(pieces, True)
    expected_total = sum(round((p["end"] - p["start"]) * 24) for p in pieces)
    rendered = []
    by_i = {t["i"]: t for t in timeline}
    for k, p in enumerate(pieces):
        t = by_i[p["seg"]]
        dst = work / f"piece-{k:03d}.mkv"
        await media.lr_piece(Path(t["src"]), dst,
                             start_frame=int(round((p["start"] - t["offset"]) * 24)),
                             frames=int(round((p["end"] - p["start"]) * 24)),
                             gain_db=t["gain"], has_audio=True, zoom=p["zoom"])
        rendered.append(dst)
    joined = work / "joined.mkv"
    await media.lr_concat(rendered, joined)
    final = work / "final.mp4"
    await media.lr_finalize(joined, final)

    meta = await media.probe(final)
    check("full size out, whatever went in", (meta["width"], meta["height"]) == (720, 1280),
          f"{meta['width']}x{meta['height']}")
    check("AAC audio", meta["acodec"] == "aac", str(meta["acodec"]))
    vframes = count(final, "v")
    check("exactly the frames the cut list asked for", vframes == expected_total,
          f"{vframes} vs {expected_total}")
    info = await media.av_info(final)
    check("sound and picture end together",
          abs(info["vdur"] - (info["adur"] or 0)) < 0.06, f"v {info['vdur']} a {info['adur']}")
    check("the cut is much shorter than the clips", info["vdur"] < 30 * 0.55,
          f"{info['vdur']:.2f}s of 30s")

    print("\n=== every word is where the remapped timeline says ===")
    expect = [w["start"] for w in lr.remap_words(words, pieces)]
    heard = audio_onsets(final, info["vdur"])
    seen = flash_onsets(final)
    check("every beep survived", len(heard) == len(expect), f"{heard} vs {expect}")
    check("every flash survived", len(seen) == len(expect), f"{seen} vs {expect}")
    if len(heard) == len(expect) == len(seen):
        audio_err = max(abs(a - e) for a, e in zip(heard, expect))
        video_err = max(abs(v - e) for v, e in zip(seen, expect))
        sync_err = max(abs(a - v) for a, v in zip(heard, seen))
        print(f"        worst errors: audio {audio_err * 1000:.0f} ms, "
              f"video {video_err * 1000:.0f} ms, a/v {sync_err * 1000:.0f} ms")
        check("beeps within 30 ms of their place", audio_err < 0.030)
        check("flashes within one frame of their place", video_err < 0.043)
        check("sound and picture never drift apart", sync_err < 0.045)

    print("\n=== a clip with no audio track still joins cleanly ===")
    silent = TMP / "silent.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=720x1280:r=30:d=4", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", str(silent)], check=True)
    sinfo = await media.av_info(silent)
    check("no audio is noticed", not sinfo["has_audio"])
    piece = work / "silent-piece.mkv"
    await media.lr_piece(silent, piece, start_frame=12, frames=48, gain_db=0.0,
                         has_audio=False, zoom=False)
    pi = await media.av_info(piece)
    check("it gets a silent track of the same length",
          pi["has_audio"] and abs(pi["vdur"] - 2.0) < 0.05 and abs((pi["adur"] or 0) - 2.0) < 0.05,
          f"v {pi['vdur']} a {pi['adur']}")

    shutil.rmtree(TMP, ignore_errors=True)


asyncio.run(main())
print(f"\n{'ALL ' + str(passed) + ' CHECKS PASSED' if not failed else str(failed) + ' FAILED, ' + str(passed) + ' passed'}\n")
sys.exit(1 if failed else 0)
