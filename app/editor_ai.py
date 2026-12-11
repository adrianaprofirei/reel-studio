"""The AI editor for long reels: Gemini watches the reel and decides the cuts.

It is given a small proxy of the whole run of clips (picture AND sound — it can
hear a voice change between clips, which nothing reading a transcript can), the
line each clip was meant to say, the words Whisper heard with their times, and
the free editor's cut as a starting point. It answers with the ranges to keep,
in JSON constrained by a schema, plus anything worth telling a person.

Nothing it says is used unchecked: `longreel.validate_edl` clamps, merges and
refuses, and any failure here falls back to the free cut. It runs in the user's
own Google project, billed there, like every other model in this app.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import gcloud
import generate
import media

# Verified 2026-12-09 against a live project: served at `global`; the GA name
# and 3.1 variants 404 there. `thinkingLevel` is Gemini 3's control.
MODEL = "gemini-3-flash-preview"
LOCATION = "global"
THINKING = "MEDIUM"

# Vertex list price for Gemini 3 Flash (preview), USD per million tokens. Only
# used to show what an edit cost; the bill itself is Google's. Thinking is
# billed as output.
PRICE_IN = {"TEXT": 0.50, "IMAGE": 0.50, "VIDEO": 0.50, "AUDIO": 1.00}
PRICE_OUT = 3.00
# Measured on 2026-12-09: a 30 s reel was 4,492 tokens in and 280 out (thinking
# included), $0.0035. Tokens grow with the reel, so a 90 s one is about a cent.
EST_COST_USD = 0.01

# Inline video only — no bucket needed. The proxy of a 280s reel is well under
# this; anything larger means something is wrong with it.
MAX_PROXY_BYTES = 14 * 1024 * 1024

ISSUES = ["voice_change", "glitch", "cut_off", "wrong_language", "repeat", "other"]

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "keep": {
            "type": "ARRAY",
            "description": "Stretches of the reel timeline to keep, in order, in seconds.",
            "items": {"type": "OBJECT",
                      "properties": {"start": {"type": "NUMBER"}, "end": {"type": "NUMBER"}},
                      "required": ["start", "end"]},
        },
        "dropped_clips": {
            "type": "ARRAY",
            "items": {"type": "OBJECT",
                      "properties": {"clip": {"type": "INTEGER"},
                                     "reason": {"type": "STRING"}},
                      "required": ["clip", "reason"]},
        },
        "flags": {
            "type": "ARRAY",
            "items": {"type": "OBJECT",
                      "properties": {"clip": {"type": "INTEGER"},
                                     "issue": {"type": "STRING", "enum": ISSUES},
                                     "detail": {"type": "STRING"}},
                      "required": ["clip", "issue", "detail"]},
        },
        "summary": {"type": "STRING"},
    },
    "required": ["keep", "summary"],
}

PROMPT = """You are the video editor for a vertical (9:16) talking-head reel in podcast style.
It was assembled from {n} short AI-generated clips of the same person, laid end to end
in story order. The attached video is that raw, untrimmed run: {total:.2f} seconds.
Your job is to choose which stretches to keep so the result plays as one natural,
tight take.

CLIPS on the reel timeline (seconds), each with the line it was meant to say:
{clips}

WORDS a speech recogniser heard, with start-end times on the same timeline:
{words}

DRAFT cut made by simple rules (a safe baseline - improve it, do not start over):
{draft}

Editing rules:
- Keep clip order. Never move material.
- Cut dead air at the start and end of every clip, and shorten any pause longer than
  about {pause:.2f}s to roughly a quarter of a second, so the delivery feels natural.
- Remove false starts, stutters, repeated words, garbled or unintelligible bits, and
  words that are clearly not part of the intended line.
- If a clip is broken - a visibly different person, a heavy visual glitch, the wrong
  language, a clearly different voice, or speech cut off so that it makes no sense -
  you may drop the whole clip; say why in dropped_clips. When in doubt, keep it.
- Never cut inside a word: every start and end must fall in a gap between the words
  listed above.
- Flag, without fixing, anything a person should know: a voice that changes between
  clips, visual glitches, mouth not matching the voice, a line that was cut off.
- Clip numbers in dropped_clips and flags are the numbers listed above (1 = first).
- Write summary, reasons and details in plain English, one short sentence each.
"""


def _clips_block(timeline: list[dict[str, Any]]) -> str:
    lines = []
    for t in timeline:
        end = t["offset"] + t["dur"]
        line = (t.get("text") or "").strip() or "(no script known)"
        lines.append(f"{t['i'] + 1}. {t['offset']:.2f}-{end:.2f}: {line}")
    return "\n".join(lines)


def _words_block(words: list[dict[str, Any]]) -> str:
    if not words:
        return "(none heard)"
    return "\n".join(f"{w['start']:.2f}-{w['end']:.2f} {w['text']}" for w in words)


def _draft_block(draft: list[dict[str, Any]]) -> str:
    return "\n".join(f"keep {p['start']:.3f}-{p['end']:.3f}" for p in draft)


def build_prompt(timeline: list[dict[str, Any]], words: list[dict[str, Any]],
                 draft: list[dict[str, Any]], options: dict[str, Any]) -> str:
    total = timeline[-1]["offset"] + timeline[-1]["dur"] if timeline else 0.0
    return PROMPT.format(n=len(timeline), total=total, clips=_clips_block(timeline),
                         words=_words_block(words), draft=_draft_block(draft),
                         pause=float(options.get("pause_max") or 0.55))


def cost_of(usage: dict[str, Any]) -> float:
    cost = 0.0
    details = usage.get("promptTokensDetails") or []
    if details:
        for d in details:
            cost += d.get("tokenCount", 0) * PRICE_IN.get(d.get("modality", "TEXT"), 0.5)
    else:
        cost += usage.get("promptTokenCount", 0) * 0.5
    out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    cost += out * PRICE_OUT
    return round(cost / 1_000_000, 4)


def notes_from(data: dict[str, Any], n_clips: int) -> list[str]:
    notes: list[str] = []
    summary = str(data.get("summary") or "").strip()
    if summary:
        notes.append(summary[:400])
    for d in (data.get("dropped_clips") or [])[:n_clips]:
        try:
            clip = int(d.get("clip"))
        except (TypeError, ValueError):
            continue
        if 1 <= clip <= n_clips:
            notes.append(f"Dropped clip {clip}: {str(d.get('reason') or '').strip()[:200]}")
    for f in (data.get("flags") or [])[:20]:
        try:
            clip = int(f.get("clip"))
        except (TypeError, ValueError):
            clip = 0
        issue = str(f.get("issue") or "other").replace("_", " ")
        detail = str(f.get("detail") or "").strip()[:200]
        where = f"Clip {clip}" if 1 <= clip <= n_clips else "Note"
        notes.append(f"{where} — {issue}: {detail}")
    return notes


async def review(*, user_id: str, proxy: Path, work: Path, timeline: list[dict[str, Any]],
                 words: list[dict[str, Any]], draft: list[dict[str, Any]],
                 options: dict[str, Any]) -> dict[str, Any]:
    cred = generate.credentials_for(user_id)
    if cred is None:
        raise RuntimeError("no Google account is linked")

    mp4 = work / "proxy-ai.mp4"
    async with media.ENCODE_LOCK:
        await media.lr_finalize(proxy, mp4, audio_kbps=64, mono=True)
    size = mp4.stat().st_size
    if size > MAX_PROXY_BYTES:
        raise RuntimeError(f"the reel is too large to send ({size // 1048576} MB)")
    video_b64 = base64.b64encode(mp4.read_bytes()).decode()
    mp4.unlink(missing_ok=True)

    body = {
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "video/mp4", "data": video_b64}},
            {"text": build_prompt(timeline, words, draft, options)},
        ]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": SCHEMA,
            "maxOutputTokens": 16384,
            "thinkingConfig": {"thinkingLevel": THINKING},
        },
    }
    data, usage = await gcloud.generate_json(cred, model=MODEL, body=body,
                                             location=LOCATION, timeout=300)
    if not isinstance(data, dict):
        raise RuntimeError("the answer was not an object")
    cost = cost_of(usage)
    notes = notes_from(data, len(timeline))
    notes.append(f"Gemini cost about ${cost:.3f} "
                 f"({usage.get('promptTokenCount', 0):,} tokens in, "
                 f"{usage.get('candidatesTokenCount', 0) + usage.get('thoughtsTokenCount', 0):,} out).")
    print(f"[longreel ai] {len(data.get('keep') or [])} range(s), ${cost:.4f}", flush=True)
    return {"keep": data.get("keep"), "notes": notes, "cost_usd": cost}
