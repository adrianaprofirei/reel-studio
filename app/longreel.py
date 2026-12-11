"""Long reels: several short clips cut and joined into one.

Omni makes ten seconds at a time. A ninety-second piece to camera — the podcast
format — is about ten of those, and joining them by hand means cutting the dead
air at every seam, matching the levels, and captioning the result. This does it.

A long reel walks through these states:

    waiting          (generated reels only) the clips are still being made
    needs_attention  some clips failed: retry them, or delete the reel
    queued           every clip is in; waiting for the encoder
    assembling       measuring levels, building a small proxy of the whole run
    transcribing     the proxy is on the ordinary captions road, for the words
    editing          deciding the cuts (rules, or Gemini) and rendering them
    captioning       the finished cut is on the captions road again, words given
    done | failed | cancelled

The output is ONE ordinary row in `jobs`, with `longreel_id` set. Everything
that works on a clip — the caption editor, re-render, download, the 72h purge —
works on it unchanged, and deleting it is deleting a clip.

Two editors share one renderer:
  * rules  — free. Each clip from just before its first word to just after its
             last; every pause longer than `pause_max` shortened.
  * gemini — Gemini watches a small proxy and reads the words, and returns the
             cuts. Checked, and the rules draft is used whenever it is wrong.

The timeline everything is measured on is the proxy's: the clips end to end,
each cut to a whole number of frames, so a time on it names one clip and one
moment in that clip without any rounding between them.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

import db as store
import media

FPS = media.LR_FPS

# Seconds kept around speech. Whisper's word edges are good to about a tenth of
# a second, and a cut that clips a consonant is far worse than one that keeps a
# breath, so these lean generous.
HEAD_PAD = 0.12          # before the first word of a clip
TAIL_PAD = 0.20          # after the last word of a clip
KEEP_AFTER = 0.15        # of a shortened pause, after the word that ends it
KEEP_BEFORE = 0.12       # ...and before the word that resumes
MIN_PIECE = 0.25         # shorter than this is a flash, not a shot
DEFAULT_PAUSE_MAX = 0.55

MAX_PARTS = 30
MIN_PARTS = 2
# The captions pipeline refuses anything over 300s (main._prepare).
MAX_TOTAL_SECONDS = 280.0
MAX_SEGMENT_CHARS = 400
MIN_FREE_BYTES = 2 * 1024 ** 3

EDITORS = ("rules", "gemini")
ACTIVE = ("waiting", "queued", "assembling", "transcribing", "editing", "captioning")
LIVE_GEN = ("queued", "submitting", "generating", "downloading")


class LongReelError(RuntimeError):
    """A sentence worth showing to the person who asked for the reel."""


class _Cancelled(Exception):
    pass


# --------------------------------------------------------------- time grid


def q_floor(t: float) -> float:
    return math.floor(t * FPS + 1e-6) / FPS


def q_ceil(t: float) -> float:
    return math.ceil(t * FPS - 1e-6) / FPS


# ------------------------------------------------------------- the script


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in re.split(r"\n+", (text or "").replace("\r", "")):
        line = " ".join(line.split())
        if not line:
            continue
        # The shortest run that ends in . ! ? or …, with any closing quote or
        # bracket after it, followed by a space or the end of the line. A full
        # stop inside "3.5" is not followed by a space, so it is not an end.
        for m in re.finditer(r'.+?(?:[.!?…]+(?:\s*[»"”’\')\]])*(?=\s|$)|$)', line):
            s = m.group(0).strip()
            if s:
                out.append(s)
    return out


def _pack(pieces: list[str], max_chars: int) -> list[str]:
    out, cur = [], ""
    for p in pieces:
        if not cur:
            cur = p
        elif len(cur) + 1 + len(p) <= max_chars:
            cur += " " + p
        else:
            out.append(cur)
            cur = p
    if cur:
        out.append(cur)
    return out


def _split_long(sentence: str, max_chars: int) -> list[str]:
    """A sentence longer than a clip can hold: at commas and the like first,
    then between words. Never inside a word."""
    clauses = [c.strip() for c in re.findall(r"[^,;:—–]+[,;:—–]?", sentence) if c.strip()]
    pieces: list[str] = []
    for c in clauses:
        if len(c) <= max_chars:
            pieces.append(c)
        else:
            pieces.extend(_pack(c.split(), max_chars))
    return _pack(pieces, max_chars)


def split_script(text: str, max_chars: int = 130) -> list[str]:
    """Cut a whole script into lines a single clip can say.

    130 characters is what a ten-second clip holds when the voice is asked to
    speak slowly — the voice-overs in the library average 124. Sentences are
    packed together while they fit, so a run of short ones shares a clip.
    """
    max_chars = max(40, min(int(max_chars or 130), MAX_SEGMENT_CHARS))
    pieces: list[str] = []
    for s in _sentences(text):
        pieces.extend([s] if len(s) <= max_chars else _split_long(s, max_chars))
    return _pack(pieces, max_chars)


# ----------------------------------------------------------- deciding cuts
#
# A piece is {"seg": clip index, "start": s, "end": e, "zoom": bool} with s and
# e on the proxy timeline, both on the frame grid, inside that clip.


def segments_of(timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"i": t["i"], "start": t["offset"], "end": round(t["offset"] + t["dur"], 6)}
            for t in timeline]


def _mid(w: dict[str, Any]) -> float:
    return (w["start"] + w["end"]) / 2


def _words_in(seg: dict[str, Any], words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [w for w in words if seg["start"] <= _mid(w) < seg["end"]]


def normalize(pieces: list[dict[str, Any]], segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Snap to frames, keep inside each clip, merge what touches, absorb slivers."""
    bounds = {s["i"]: s for s in segments}
    snapped = []
    for p in pieces:
        seg = bounds.get(p["seg"])
        if seg is None:
            continue
        a = max(seg["start"], q_floor(p["start"]))
        b = min(seg["end"], q_ceil(p["end"]))
        if b - a > 1e-6:
            snapped.append({"seg": p["seg"], "start": round(a, 6), "end": round(b, 6)})
    snapped.sort(key=lambda p: p["start"])

    merged: list[dict[str, Any]] = []
    for p in snapped:
        prev = merged[-1] if merged else None
        if prev and prev["seg"] == p["seg"] and p["start"] <= prev["end"] + 1.5 / FPS:
            prev["end"] = max(prev["end"], p["end"])
        else:
            merged.append(p)

    out: list[dict[str, Any]] = []
    for p in merged:
        prev = out[-1] if out else None
        if p["end"] - p["start"] < MIN_PIECE and prev and prev["seg"] == p["seg"]:
            prev["end"] = p["end"]          # fold the sliver back into its clip
        else:
            out.append(p)
    # A sliver at the very start of a clip folds forward instead.
    final: list[dict[str, Any]] = []
    for i, p in enumerate(out):
        nxt = out[i + 1] if i + 1 < len(out) else None
        if p["end"] - p["start"] < MIN_PIECE and nxt and nxt["seg"] == p["seg"]:
            nxt["start"] = p["start"]
            continue
        final.append(p)
    return final


def rules_edl(segments: list[dict[str, Any]], words: list[dict[str, Any]], *,
              shorten_pauses: bool = True,
              pause_max: float = DEFAULT_PAUSE_MAX) -> tuple[list[dict[str, Any]], list[str]]:
    """The free editor. Returns (pieces, notes)."""
    pause_max = max(0.3, min(float(pause_max or DEFAULT_PAUSE_MAX), 3.0))
    pieces: list[dict[str, Any]] = []
    notes: list[str] = []
    for seg in segments:
        ws = _words_in(seg, words)
        if not ws:
            # Probably a shot with no line in it; it was chosen, so it stays.
            pieces.append({"seg": seg["i"], "start": seg["start"], "end": seg["end"]})
            notes.append(f"Clip {seg['i'] + 1}: no speech heard, kept whole.")
            continue
        a = max(seg["start"], ws[0]["start"] - HEAD_PAD)
        b = min(seg["end"], ws[-1]["end"] + TAIL_PAD)
        cur = a
        if shorten_pauses:
            for w1, w2 in zip(ws, ws[1:]):
                if w2["start"] - w1["end"] > pause_max:
                    cut_a, cut_b = w1["end"] + KEEP_AFTER, w2["start"] - KEEP_BEFORE
                    if cut_b - cut_a > 1 / FPS:
                        pieces.append({"seg": seg["i"], "start": cur, "end": cut_a})
                        cur = cut_b
        pieces.append({"seg": seg["i"], "start": cur, "end": b})
    return normalize(pieces, segments), notes


def validate_edl(keep: Any, segments: list[dict[str, Any]],
                 words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn an AI's list of kept ranges into pieces, or raise ValueError.

    Nothing it says is trusted: ranges are clamped to the reel, overlaps merged,
    any edge that lands inside a word is moved out to keep the whole word, and a
    result that throws away most of the reel or most of the words is refused.
    """
    if not segments:
        raise ValueError("no clips")
    total = segments[-1]["end"]
    if not isinstance(keep, list) or not keep:
        raise ValueError("it returned no ranges to keep")

    ranges: list[list[float]] = []
    for item in keep[:500]:
        try:
            a, b = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(a) and math.isfinite(b)):
            continue
        a, b = max(0.0, a), min(total, b)
        if b - a >= 0.05:
            ranges.append([a, b])
    if not ranges:
        raise ValueError("none of its ranges were usable")

    for r in ranges:
        for w in words:
            if w["start"] < r[0] < w["end"]:
                r[0] = max(0.0, w["start"] - 0.05)
            if w["start"] < r[1] < w["end"]:
                r[1] = min(total, w["end"] + 0.08)
    ranges.sort()

    pieces: list[dict[str, Any]] = []
    for a, b in ranges:
        for seg in segments:
            s, e = max(a, seg["start"]), min(b, seg["end"])
            if e - s > 0.04:
                pieces.append({"seg": seg["i"], "start": s, "end": e})
    pieces = normalize(pieces, segments)
    if not pieces:
        raise ValueError("nothing was left after checking its ranges")

    kept = sum(p["end"] - p["start"] for p in pieces)
    if kept < 0.3 * total:
        raise ValueError(f"it kept only {kept:.1f}s of {total:.1f}s")
    if words:
        kept_words = sum(1 for w in words
                         if any(p["start"] <= _mid(w) < p["end"] for p in pieces))
        if kept_words < 0.6 * len(words):
            raise ValueError(f"it dropped {len(words) - kept_words} of {len(words)} words")
    return pieces


def assign_zoom(pieces: list[dict[str, Any]], enabled: bool) -> list[dict[str, Any]]:
    for k, p in enumerate(pieces):
        p["zoom"] = bool(enabled) and k % 2 == 1
    return pieces


def remap_words(words: list[dict[str, Any]],
                pieces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Move every kept word onto the cut's timeline. Words whose middle was cut
    away go with it; a word clipped at an edge is trimmed to the edge."""
    out: list[dict[str, Any]] = []
    offset = 0.0
    for p in pieces:
        a, b = p["start"], p["end"]
        for w in words:
            if a <= _mid(w) < b:
                s = max(w["start"], a) - a + offset
                e = min(w["end"], b) - a + offset
                out.append({"text": w["text"], "start": round(s, 3),
                            "end": round(max(e, s + 0.05), 3)})
        offset += b - a
    return out


def seconds(pieces: list[dict[str, Any]]) -> float:
    return sum(p["end"] - p["start"] for p in pieces)


def cut_summary(total: float, pieces: list[dict[str, Any]]) -> str:
    kept = seconds(pieces)
    cuts = max(0, len(pieces) - 1)
    return (f"{total:.1f}s of clips became {kept:.1f}s: {total - kept:.1f}s of "
            f"silence and pauses removed, {cuts} cut{'' if cuts == 1 else 's'}.")


def clean_options(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    try:
        pause_max = float(raw.get("pause_max", DEFAULT_PAUSE_MAX))
    except (TypeError, ValueError):
        pause_max = DEFAULT_PAUSE_MAX
    return {
        "zoom": bool(raw.get("zoom", True)),
        "shorten_pauses": bool(raw.get("shorten_pauses", True)),
        "captions": bool(raw.get("captions", True)),
        "pause_max": round(max(0.3, min(pause_max, 3.0)), 2),
    }


# ------------------------------------------------------------- wiring
#
# main.py owns the jobs table helpers and the captions road; it hands them over
# at startup, the same way generate.set_job_factory does, so there is no import
# cycle.

_h: dict[str, Any] = {}
QUEUE: asyncio.Queue[str] | None = None
_PENDING: set[str] = set()


def wire(**hooks: Any) -> None:
    _h.update(hooks)


def _dirs() -> tuple[Path, Path, Path]:
    return _h["in_dir"], _h["work_dir"], _h["data_dir"]


# ----------------------------------------------------------- persistence


def get(lr_id: str) -> sqlite3.Row | None:
    return store.db().execute("SELECT * FROM longreels WHERE id = ?", (lr_id,)).fetchone()


def _set(lr_id: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    for k, v in list(fields.items()):
        if isinstance(v, (dict, list)):
            fields[k] = json.dumps(v, ensure_ascii=False)
    cols = ", ".join(f"{k} = ?" for k in fields)
    store.db().execute(f"UPDATE longreels SET {cols} WHERE id = ?", (*fields.values(), lr_id))
    store.db().commit()


def _loads(value: Any, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def spoken_line(clip_id: str) -> str:
    """What a clip says, when we know: its voice-over from the library, or its
    line in the long reel that generated it."""
    g = store.db().execute("SELECT text_id, batch_id FROM generations WHERE id = ?",
                           (clip_id,)).fetchone()
    if g is None:
        return ""
    if g["text_id"]:
        t = store.db().execute("SELECT body FROM library_texts WHERE id = ?",
                               (g["text_id"],)).fetchone()
        if t and t["body"]:
            return t["body"].strip()
    if g["batch_id"]:
        lr = get(g["batch_id"])
        if lr is not None:
            for p in _loads(lr["parts"], []):
                if p.get("id") == clip_id:
                    return (p.get("text") or "").strip()
    return ""


def is_longreel_batch(batch_id: str | None) -> bool:
    if not batch_id:
        return False
    return store.db().execute("SELECT 1 FROM longreels WHERE id = ?",
                              (batch_id,)).fetchone() is not None


def _title(text: str, fallback: str) -> str:
    t = " ".join((text or "").split())[:56].strip()
    return t or fallback


def create(*, user_id: str, workspace_id: str, kind: str, parts: list[dict[str, Any]],
           editor: str, options: dict[str, Any], title: str, status: str,
           est_cost_usd: float | None = None, source_id: str | None = None,
           lr_id: str | None = None) -> str:
    lr_id = lr_id or store.new_id()
    now = time.time()
    store.db().execute(
        "INSERT INTO longreels (id, workspace_id, user_id, title, kind, parts, editor, "
        "options, status, est_cost_usd, source_id, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (lr_id, workspace_id, user_id, title[:120], kind,
         json.dumps(parts, ensure_ascii=False), editor if editor in EDITORS else "rules",
         json.dumps(clean_options(options)), status, est_cost_usd, source_id, now, now))
    store.db().commit()
    return lr_id


def as_json(row: sqlite3.Row) -> dict[str, Any]:
    parts = _loads(row["parts"], [])
    d: dict[str, Any] = {
        "id": row["id"], "title": row["title"], "kind": row["kind"],
        "editor": row["editor"], "options": _loads(row["options"], {}),
        "status": row["status"], "error": row["error"],
        "notes": _loads(row["notes"], []), "ai_cost_usd": row["ai_cost_usd"],
        "est_cost_usd": row["est_cost_usd"], "job_id": row["job_id"],
        "source_id": row["source_id"], "parts": len(parts),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "texts": [p.get("text", "") for p in parts],
    }
    if row["kind"] == "generate":
        ids = [p["id"] for p in parts]
        counts = {"done": 0, "failed": 0, "working": 0}
        failed_parts = []
        if ids:
            gens = {g["id"]: g for g in store.db().execute(
                f"SELECT id, status, error FROM generations WHERE id IN ({','.join('?' * len(ids))})",
                ids)}
            for n, p in enumerate(parts, 1):
                g = gens.get(p["id"])
                if g is None:
                    continue
                if g["status"] == "done":
                    counts["done"] += 1
                elif g["status"] in ("failed", "cancelled"):
                    counts["failed"] += 1
                    # Which line, what it says and why the model refused it, so
                    # the line can be rewritten and only that clip made again.
                    failed_parts.append({"id": p["id"], "n": n, "text": p.get("text", ""),
                                         "error": g["error"] or g["status"]})
                else:
                    counts["working"] += 1
        d["progress"] = counts
        d["failed_parts"] = failed_parts
    if row["job_id"]:
        job = store.db().execute(
            "SELECT status, duration, poster_path, error FROM jobs WHERE id = ?",
            (row["job_id"],)).fetchone()
        d["job"] = None if job is None else {
            "status": job["status"], "duration": job["duration"],
            "has_poster": bool(job["poster_path"]), "error": job["error"]}
    return d


def list_for(workspace_id: str, limit: int = 10, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    total = store.db().execute("SELECT COUNT(*) n FROM longreels WHERE workspace_id = ?",
                               (workspace_id,)).fetchone()["n"]
    rows = store.db().execute(
        "SELECT * FROM longreels WHERE workspace_id = ? ORDER BY created_at DESC, id "
        "LIMIT ? OFFSET ?", (workspace_id, limit, offset)).fetchall()
    active = store.db().execute(
        f"SELECT COUNT(*) n FROM longreels WHERE workspace_id = ? AND status IN "
        f"({','.join('?' * len(ACTIVE))})", (workspace_id, *ACTIVE)).fetchone()["n"]
    return {"longreels": [as_json(r) for r in rows], "total": total, "limit": limit,
            "offset": offset, "any_active": active > 0}


# ------------------------------------------------------------- the worker


def enqueue(lr_id: str) -> None:
    if QUEUE is None or lr_id in _PENDING:
        return
    _PENDING.add(lr_id)
    QUEUE.put_nowait(lr_id)


async def worker() -> None:
    """Single consumer. What it does with an id depends on the reel's status,
    so the queue never needs to say, and a restart can simply re-enqueue."""
    while True:
        lr_id = await QUEUE.get()
        _PENDING.discard(lr_id)
        try:
            row = get(lr_id)
            if row is None:
                continue
            if row["status"] == "queued":
                await _assemble(row)
            elif row["status"] == "editing":
                await _edit(row)
        except _Cancelled:
            print(f"[longreel] {lr_id}: cancelled mid-way", flush=True)
            _cleanup(lr_id)
        except Exception as exc:  # noqa: BLE001 — the worker must never die
            _fail(lr_id, exc)
        finally:
            QUEUE.task_done()


def _fail(lr_id: str, exc: Exception) -> None:
    message = str(exc)[:900] or exc.__class__.__name__
    print(f"[longreel] {lr_id}: failed: {message}", flush=True)
    row = get(lr_id)
    if row is None:
        return
    if row["status"] == "cancelled":
        # Whatever broke, it broke because the reel was stopped under it.
        _cleanup(lr_id)
        return
    _set(lr_id, status="failed", error=message)
    if row["job_id"]:
        job = _h["raw_job"](row["job_id"])
        if job is not None and job["status"] not in ("done", "failed"):
            _h["set_job"](row["job_id"], status="failed", error=message)
    _cleanup(lr_id)


def _cleanup(lr_id: str) -> None:
    _, work_dir, _ = _dirs()
    shutil.rmtree(work_dir / f"lr-{lr_id}", ignore_errors=True)


def _check_cancelled(lr_id: str) -> None:
    row = get(lr_id)
    if row is None or row["status"] == "cancelled":
        raise _Cancelled()


def is_proxy(path: str | None) -> bool:
    """True while a reel's clip still points at its working copy — the small
    uncut run the words are heard from, which must never be captioned."""
    p = Path(path or "")
    return p.name == "proxy.mkv" and p.parent.name.startswith("lr-")


def _safe_name(title: str) -> str:
    stem = "".join(c for c in title if c.isalnum() or c in " -_").strip()[:48] or "long reel"
    return f"Long reel - {stem}.mp4"


async def _assemble(row: sqlite3.Row) -> None:
    lr_id = row["id"]
    in_dir, work_dir, data_dir = _dirs()
    if shutil.disk_usage(data_dir).free < MIN_FREE_BYTES:
        raise LongReelError("the server's disk is nearly full, so nothing new is being "
                            "built right now. Try again later.")

    # The output clip exists from the first moment, so Clips shows it working.
    job_id = store.new_id()
    now = time.time()
    store.db().execute(
        "INSERT INTO jobs (id, filename, workspace_id, user_id, status, longreel_id, "
        "caption_style, created_at, updated_at) VALUES (?,?,?,?, 'combining', ?, "
        "(SELECT caption_style FROM workspaces WHERE id=?), ?, ?)",
        (job_id, _safe_name(row["title"]), row["workspace_id"], row["user_id"],
         lr_id, row["workspace_id"], now, now))
    store.db().commit()
    _set(lr_id, status="assembling", error=None, job_id=job_id, notes=None)

    work = work_dir / f"lr-{lr_id}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    timeline: list[dict[str, Any]] = []
    offset = 0.0
    for i, part in enumerate(_loads(row["parts"], [])):
        job = _h["raw_job"](part["id"])
        if job is None:
            raise LongReelError(f"clip {i + 1} is gone — clips are deleted "
                                f"{_h['retention_hours']:.0f} hours after they are made")
        if job["status"] != "done":
            raise LongReelError(f"clip {i + 1} is not finished yet ({job['status']})")
        src = Path(job["src_path"] or "")
        if not src.exists():
            raise LongReelError(f"clip {i + 1}'s original file is gone — sources are kept "
                                f"for {_h['retention_hours']:.0f} hours")
        info = await media.av_info(src)
        length = info["vdur"]
        if info["has_audio"] and info["adur"]:
            length = min(length, info["adur"])
        frames = int(math.floor(length * FPS + 1e-6))
        dur = frames / FPS
        if dur < 0.5:
            raise LongReelError(f"clip {i + 1} is shorter than half a second")
        lufs = None
        if info["has_audio"]:
            async with media.ENCODE_LOCK:
                lufs = await media.loudness(src)
        timeline.append({"i": i, "job_id": part["id"], "src": str(src),
                         "offset": round(offset, 6), "dur": round(dur, 6), "frames": frames,
                         "gain": round(media.gain_for(lufs), 2),
                         "has_audio": info["has_audio"], "text": part.get("text", "")})
        offset += dur
    if offset > MAX_TOTAL_SECONDS:
        raise LongReelError(f"these clips add up to {offset:.0f}s; a long reel can be "
                            f"at most {MAX_TOTAL_SECONDS:.0f}s")

    proxies = []
    for t in timeline:
        _check_cancelled(lr_id)
        dst = work / f"proxy-{t['i']:03d}.mkv"
        async with media.ENCODE_LOCK:
            await media.lr_proxy_part(Path(t["src"]), dst, frames=t["frames"],
                                      gain_db=t["gain"], has_audio=t["has_audio"])
        proxies.append(dst)
    proxy = work / "proxy.mkv"
    async with media.ENCODE_LOCK:
        await media.lr_concat(proxies, proxy)
    for p in proxies:
        p.unlink(missing_ok=True)

    _check_cancelled(lr_id)
    _h["set_job"](job_id, src_path=str(proxy))
    _set(lr_id, status="transcribing", timeline=timeline)
    print(f"[longreel] {lr_id}: {len(timeline)} clip(s), {offset:.1f}s -> job {job_id}, "
          "transcribing", flush=True)
    # The ordinary first pass: probe, mp3, n8n, Whisper. It comes back through
    # /burn, where main.py hands the words to `words_arrived` instead of burning.
    await _h["prepare"](job_id)
    job = _h["raw_job"](job_id)
    if job is not None and job["status"] == "failed":
        raise LongReelError(job["error"] or "the captions step refused the clip")


def words_arrived(lr_id: str) -> bool:
    """Called by /burn on the first pass. True if this reel was waiting for its
    words, in which case the caller has stored them and must not render."""
    row = get(lr_id)
    if row is None or row["status"] != "transcribing":
        return False
    _set(lr_id, status="editing")
    enqueue(lr_id)
    return True


async def _edit(row: sqlite3.Row) -> None:
    lr_id = row["id"]
    job_id = row["job_id"]
    in_dir, work_dir, _ = _dirs()
    job = _h["raw_job"](job_id) if job_id else None
    if job is None:
        raise LongReelError("the clip was deleted before it could be edited")
    opts = clean_options(_loads(row["options"], {}))
    if job["src_path"] and not is_proxy(job["src_path"]):
        # The cut was made and stored before a restart: its words are already on
        # the new timeline, so cutting again from them would be wrong. Only the
        # last step is left.
        final = Path(job["src_path"])
        if not final.exists():
            raise LongReelError("the finished cut went missing — start the reel again")
        await _finish(row, job, final, await media.probe(final),
                      _loads(job["words"], []), opts, _loads(row["notes"], []))
        return
    proxy = Path(job["src_path"] or "")
    if not proxy.exists():
        raise LongReelError("the working copy went missing — start the reel again")
    timeline = _loads(row["timeline"], [])
    if not timeline:
        raise LongReelError("lost track of the clips — start the reel again")
    words = _loads(job["words"], [])
    segments = segments_of(timeline)
    total = segments[-1]["end"]
    work = work_dir / f"lr-{lr_id}"
    work.mkdir(parents=True, exist_ok=True)

    pieces, notes = rules_edl(segments, words, shorten_pauses=opts["shorten_pauses"],
                              pause_max=opts["pause_max"])
    ai_cost = None
    if row["editor"] == "gemini":
        import editor_ai               # only loaded by the people who use it
        try:
            result = await editor_ai.review(
                user_id=row["user_id"], proxy=proxy, work=work, timeline=timeline,
                words=words, draft=pieces, options=opts)
            ai_cost = result.get("cost_usd")
            pieces = validate_edl(result.get("keep"), segments, words)
            notes = ["Edited by Gemini."] + list(result.get("notes") or [])
        except Exception as exc:  # noqa: BLE001 — the free cut is always there
            notes.append(f"Gemini could not edit this one ({str(exc)[:200]}), so the free "
                         "cut was used instead.")
    assign_zoom(pieces, opts["zoom"])
    notes.insert(0, cut_summary(total, pieces))
    _set(lr_id, notes=notes, ai_cost_usd=ai_cost, edl=pieces)

    by_index = {t["i"]: t for t in timeline}
    rendered = []
    for k, p in enumerate(pieces):
        _check_cancelled(lr_id)
        t = by_index[p["seg"]]
        dst = work / f"piece-{k:03d}.mkv"
        start_frame = int(round((p["start"] - t["offset"]) * FPS))
        frames = int(round((p["end"] - p["start"]) * FPS))
        if frames < 1:
            continue
        async with media.ENCODE_LOCK:
            await media.lr_piece(Path(t["src"]), dst, start_frame=start_frame,
                                 frames=frames, gain_db=t["gain"],
                                 has_audio=t["has_audio"], zoom=p.get("zoom", False))
        rendered.append(dst)
    joined = work / "joined.mkv"
    async with media.ENCODE_LOCK:
        await media.lr_concat(rendered, joined)
    for f in rendered:
        f.unlink(missing_ok=True)
    final_part = work / "final.mp4"
    async with media.ENCODE_LOCK:
        await media.lr_finalize(joined, final_part)
    joined.unlink(missing_ok=True)

    _check_cancelled(lr_id)
    final = in_dir / f"{job_id}.mp4"
    final_part.replace(final)
    meta = await media.probe(final)
    new_words = remap_words(words, pieces)
    try:
        cleaned = _h["clean_words"](new_words) if new_words else []
    except ValueError:
        cleaned = []
    _h["set_job"](job_id, src_path=str(final), width=meta["width"], height=meta["height"],
                  duration=meta["duration"], acodec=meta["acodec"],
                  words=json.dumps(cleaned, ensure_ascii=False) if cleaned else None,
                  error=None)
    proxy.unlink(missing_ok=True)
    _cleanup(lr_id)
    await _finish(row, job, final, meta, cleaned, opts, notes)
    print(f"[longreel] {lr_id}: cut {seconds(pieces):.1f}s in {len(pieces)} piece(s)",
          flush=True)


async def _finish(row: sqlite3.Row, job: sqlite3.Row, final: Path, meta: dict[str, Any],
                  cleaned: list[dict[str, Any]], opts: dict[str, Any],
                  notes: list[str]) -> None:
    """Caption the cut, or hand it over as it is."""
    lr_id, job_id = row["id"], job["id"]
    if opts["captions"] and cleaned:
        _set(lr_id, status="captioning")
        _h["set_job"](job_id, status="queued")
        error = await _h["to_n8n"]({
            "job_id": job_id, "filename": job["filename"],
            "width": meta["width"], "height": meta["height"], "duration": meta["duration"],
            "words": cleaned,
            "style": job["caption_style"],
            "burn_url": f"{_h['internal_base']}/api/jobs/{job_id}/burn",
            "fail_url": f"{_h['internal_base']}/api/jobs/{job_id}/fail",
        })
        if error:
            raise LongReelError(error)
        return

    if opts["captions"] and not cleaned:
        notes.append("No words were heard, so there are no captions to burn.")
        _set(lr_id, notes=notes)
    _h["set_job"](job_id, status="done", out_path=str(final),
                  out_bytes=final.stat().st_size)
    asyncio.create_task(_h["poster_only"](job_id))
    _set(lr_id, status="done")
    print(f"[longreel] {lr_id}: done without captions", flush=True)


# ------------------------------------------------------------ bookkeeping


def reconcile() -> None:
    """The slow half of the state machine: things that happen elsewhere."""
    rows = store.db().execute(
        "SELECT * FROM longreels WHERE status IN ('waiting','transcribing','captioning')"
    ).fetchall()
    for row in rows:
        if row["status"] == "waiting":
            _check_parts(row)
            continue
        job = _h["raw_job"](row["job_id"]) if row["job_id"] else None
        if job is None:
            _set(row["id"], status="failed", error="the clip was deleted")
        elif job["status"] == "failed":
            _set(row["id"], status="failed",
                 error=job["error"] or "the captions step failed")
        elif row["status"] == "captioning" and job["status"] == "done":
            _set(row["id"], status="done")
            print(f"[longreel] {row['id']}: done", flush=True)


def _check_parts(row: sqlite3.Row) -> None:
    ids = [p["id"] for p in _loads(row["parts"], [])]
    if not ids:
        _set(row["id"], status="failed", error="it has no clips")
        return
    gens = store.db().execute(
        f"SELECT id, status FROM generations WHERE id IN ({','.join('?' * len(ids))})",
        ids).fetchall()
    done = sum(1 for g in gens if g["status"] == "done")
    live = sum(1 for g in gens if g["status"] in LIVE_GEN)
    if done == len(ids):
        _set(row["id"], status="queued", error=None)
        enqueue(row["id"])
        print(f"[longreel] {row['id']}: all {done} clip(s) in, queued", flush=True)
    elif not live:
        bad = len(ids) - done
        _set(row["id"], status="needs_attention",
             error=f"{bad} of {len(ids)} clips failed. Retry them, or delete this reel.")


async def reconcile_loop() -> None:
    while True:
        try:
            reconcile()
        except Exception as exc:  # noqa: BLE001
            print(f"[longreel] reconcile: {exc}", flush=True)
        await asyncio.sleep(15)


def recover_on_boot() -> None:
    """Whatever was mid-way when the process stopped is started again from the
    last step that is safe to repeat."""
    conn = store.db()
    for row in conn.execute(
            "SELECT * FROM longreels WHERE status IN ('queued','assembling','editing')"
    ).fetchall():
        if row["status"] == "assembling":
            if row["job_id"]:
                job = _h["raw_job"](row["job_id"])
                if job is not None:
                    _h["drop_files"](job)
                    conn.execute("DELETE FROM jobs WHERE id = ?", (row["job_id"],))
            conn.execute("UPDATE longreels SET status='queued', job_id=NULL, updated_at=? "
                         "WHERE id=?", (time.time(), row["id"]))
            conn.commit()
            _cleanup(row["id"])
        enqueue(row["id"])
        print(f"[boot] long reel {row['id']} resumed ({row['status']})", flush=True)


def purge(cutoff: float) -> None:
    """Reels older than the retention window have no clips left to show."""
    rows = store.db().execute(
        "SELECT id FROM longreels WHERE created_at < ? AND status NOT IN "
        f"({','.join('?' * len(ACTIVE))})", (cutoff, *ACTIVE)).fetchall()
    for r in rows:
        _cleanup(r["id"])
        store.db().execute("DELETE FROM longreels WHERE id = ?", (r["id"],))
    store.db().commit()


# ----------------------------------------------------------- user actions


def rewrite_part(row: sqlite3.Row, gen_id: str, text: Any,
                 render: Callable[[str], str]) -> None:
    """Give one failed clip of a reel a new line, and make that clip again.

    For when the model keeps refusing a line ("prominent individuals", a word
    its filter dislikes): Retry sends the same words and fails the same way.
    Only this clip changes. The others, done or still being made, are kept, and
    the reel is cut together as usual once the last one lands.

    The clip's prompt keeps everything but the line: the old line is swapped
    for the new one inside it. `render` (the workspace template applied to the
    new line) is only the fallback, if the old line is not in it exactly once.
    """
    if row["kind"] != "generate":
        raise LongReelError("only a reel made from a script has lines to rewrite")
    if row["status"] not in ("waiting", "needs_attention", "failed"):
        raise LongReelError("this reel is past making its clips")
    new = " ".join(str(text or "").split())
    if not new:
        raise LongReelError("the line is empty")
    if len(new) > MAX_SEGMENT_CHARS:
        raise LongReelError(f"the line is longer than {MAX_SEGMENT_CHARS} characters")
    parts = _loads(row["parts"], [])
    part = next((p for p in parts if p.get("id") == gen_id), None)
    if part is None:
        raise LongReelError("no such clip in this reel")
    gen = store.db().execute(
        "SELECT status, prompt_text FROM generations WHERE id = ?", (gen_id,)).fetchone()
    if gen is None or gen["status"] not in ("failed", "cancelled"):
        raise LongReelError("only a clip that failed can be rewritten")
    old, prompt = part.get("text", ""), gen["prompt_text"] or ""
    prompt = prompt.replace(old, new) if old and prompt.count(old) == 1 else render(new)
    part["text"] = new
    conn = store.db()
    with conn:
        conn.execute(
            "UPDATE generations SET prompt_text=?, status='queued', error=NULL, error_hint=NULL, "
            "operation_name=NULL, gcs_uri=NULL, updated_at=? WHERE id=?",
            (prompt, time.time(), gen_id))
    _set(row["id"], parts=json.dumps(parts, ensure_ascii=False), status="waiting", error=None)


def retry(row: sqlite3.Row) -> dict[str, Any]:
    """Failed clips are made again; a reel whose clips are all fine but whose
    edit failed is assembled again from scratch."""
    lr_id = row["id"]
    # While its clips are being made, the failed ones can be sent again beside
    # the rest — they do not depend on each other.
    making = row["status"] == "waiting" and row["kind"] == "generate"
    if row["status"] in ACTIVE and not making:
        raise LongReelError("this reel is still working")
    parts = _loads(row["parts"], [])
    if row["kind"] == "generate":
        ids = [p["id"] for p in parts]
        bad = store.db().execute(
            f"SELECT id FROM generations WHERE id IN ({','.join('?' * len(ids))}) "
            "AND status IN ('failed','cancelled')", ids).fetchall()
        if bad:
            conn = store.db()
            with conn:
                conn.executemany(
                    "UPDATE generations SET status='queued', error=NULL, error_hint=NULL, "
                    "operation_name=NULL, gcs_uri=NULL, updated_at=? WHERE id=?",
                    [(time.time(), b["id"]) for b in bad])
            _set(lr_id, status="waiting", error=None)
            return {"retrying_clips": [b["id"] for b in bad]}
    if making:
        raise LongReelError("its clips are still being made, and none has failed")
    # Every clip is there: build it again. The failed output, if any, goes.
    if row["job_id"]:
        job = _h["raw_job"](row["job_id"])
        if job is not None and job["status"] == "failed":
            _h["drop_files"](job)
            store.db().execute("DELETE FROM jobs WHERE id = ?", (row["job_id"],))
            store.db().commit()
    _set(lr_id, status="queued", error=None, job_id=None)
    enqueue(lr_id)
    return {"retrying_clips": []}


def cancel(row: sqlite3.Row) -> int:
    """Clips not yet sent to Google are dropped; the rest land and are kept."""
    n = 0
    if row["kind"] == "generate":
        ids = [p["id"] for p in _loads(row["parts"], [])]
        if ids:
            conn = store.db()
            with conn:
                n = conn.execute(
                    f"UPDATE generations SET status='cancelled', updated_at=? "
                    f"WHERE id IN ({','.join('?' * len(ids))}) AND status='queued'",
                    (time.time(), *ids)).rowcount
    if row["status"] in ACTIVE or row["status"] == "needs_attention":
        _set(row["id"], status="cancelled")
        if row["job_id"]:
            job = _h["raw_job"](row["job_id"])
            if job is not None and job["status"] not in ("done", "failed"):
                _h["set_job"](row["job_id"], status="failed", error="cancelled")
        # A reel mid-assembly or mid-cut is the worker's to tidy up (it checks
        # between steps). In every other state nothing is running on it here.
        if row["status"] not in ("assembling", "editing"):
            _cleanup(row["id"])
    return n
