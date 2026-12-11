"""The caption styles a clip can be burned in.

The looks themselves live in workflow/ass-generator.js (PRESETS), which is what
n8n runs; this is only the list the app offers and validates against.
test-units.py fails if the two ever disagree, and an unknown or missing style
renders as classic, so an old clip never changes look by accident.
"""
from __future__ import annotations

from pathlib import Path

DEFAULT = "classic"

# key, name shown in the picker, one line on what it looks like
STYLES: list[tuple[str, str, str]] = [
    ("classic", "Classic", "Bold caps, the spoken word in amber"),
    ("box", "Highlight box", "The spoken word on a violet box"),
    ("punch", "One word", "One big word at a time, slammed in"),
    ("karaoke", "Karaoke", "Words fill with green as they are said"),
    ("clean", "Clean", "Calm sentence case with a soft shadow"),
    ("subtitle", "Subtitle bar", "White on a dark bar, like film subtitles"),
    ("neon", "Neon", "Tall glowing letters, the spoken word in pink"),
    ("comic", "Comic", "Yellow comic lettering that bounces in"),
    ("serif", "Elegant", "Italic serif, the spoken word in gold"),
    ("reveal", "Build-up", "Words appear one by one as they are said"),
]
KEYS = {key for key, _, _ in STYLES}


def clean(value: object) -> str:
    return value if isinstance(value, str) and value in KEYS else DEFAULT


def listing(static_dir: Path) -> list[dict[str, str]]:
    """With preview URLs stamped by file time, so a rebuilt preview is never
    served from a stale cache (Cloudflare keeps static files for hours)."""
    out = []
    for key, name, blurb in STYLES:
        urls = {}
        for ext, field in (("jpg", "poster"), ("mp4", "video")):
            f = static_dir / "styles" / f"{key}.{ext}"
            v = int(f.stat().st_mtime) if f.exists() else 0
            urls[field] = f"static/styles/{key}.{ext}?v={v}"
        out.append({"key": key, "name": name, "blurb": blurb, **urls})
    return out
