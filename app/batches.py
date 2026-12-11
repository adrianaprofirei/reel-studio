"""Batch generation: pair images with voice-overs and queue the lot.

A batch is not a table. It is a `batch_id` stamped on ordinary `generations`
rows, which means everything that already works for a single generation — the
submitter, the poller, the per-user concurrency cap, `resume_on_boot`, retry,
the cost estimate — works for four hundred of them without being told about
batches at all. Progress is a GROUP BY.

Pairing is positional and nothing else: the *n*th image goes with the *n*th
voice-over. When the two lists are different lengths the extra tail is left
alone and reported back, because silently generating twelve clips when somebody
expected twenty is worse than saying so.
"""

from __future__ import annotations

import time
from typing import Any

import db as store
import library
import prompts

# One click should not be able to queue an unbounded amount of somebody's money.
# Well above any real batch; low enough that a runaway loop is caught here.
MAX_PAIRS = 500


class BatchError(ValueError):
    """Carries a sentence and, where there is one, the fix."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict[str, str]:
        return {"error": self.message, "hint": self.hint}


# ------------------------------------------------------------------- pairing


def plan(workspace_id: str, *, image_ids: list[str] | None = None,
         voice_ids: list[str] | None = None, limit: int | None = None) -> dict[str, Any]:
    """Work out what would be generated, without generating anything.

    Called by the composer to show "12 pairs · about $4.80" before the button is
    pressed, and again by `create` so the two can never disagree.

    With no ids given it takes the oldest unused of each, which is the automatic
    mode. With ids given it keeps the caller's order.
    """
    images = library.kind("images")
    voices = library.kind("voiceovers")

    if image_ids is not None or voice_ids is not None:
        picked_images = library.owned_ids(images, workspace_id, image_ids or [])
        picked_voices = library.owned_ids(voices, workspace_id, voice_ids or [])
        source = "selected"
    else:
        # Ask for one more than the cap so "there were more" is a fact rather
        # than a guess when the library is bigger than a single batch.
        want = min(int(limit or MAX_PAIRS), MAX_PAIRS) + 1
        picked_images = library.unused_ids(images, workspace_id, want)
        picked_voices = library.unused_ids(voices, workspace_id, want)
        source = "auto"

    n = min(len(picked_images), len(picked_voices), MAX_PAIRS)
    if limit is not None:
        n = min(n, max(0, int(limit)))

    return {
        "source": source,
        "pairs": list(zip(picked_images[:n], picked_voices[:n])),
        "images_available": len(picked_images),
        "voices_available": len(picked_voices),
        # What will be left over, and which side of the pair it is on. The
        # composer shows this so nobody has to count two lists by hand.
        "leftover_images": max(0, len(picked_images) - n),
        "leftover_voices": max(0, len(picked_voices) - n),
        "capped": len(picked_images) > MAX_PAIRS or len(picked_voices) > MAX_PAIRS,
    }


def describe(plan_result: dict[str, Any]) -> str:
    """The one-line summary the composer shows. Kept next to `plan` so the
    wording and the arithmetic cannot drift apart."""
    n = len(plan_result["pairs"])
    if not n:
        if not plan_result["images_available"]:
            return "no unused images to pair"
        if not plan_result["voices_available"]:
            return "no unused voice-overs to pair"
        return "nothing to pair"
    bits = [f"{n} pair{'' if n == 1 else 's'}"]
    if plan_result["leftover_images"]:
        bits.append(f"{plan_result['leftover_images']} image(s) left over")
    if plan_result["leftover_voices"]:
        bits.append(f"{plan_result['leftover_voices']} voice-over(s) left over")
    if plan_result["capped"]:
        bits.append(f"capped at {MAX_PAIRS}")
    return " · ".join(bits)


# ------------------------------------------------------------------ creation


def create(*, user_id: str, workspace_id: str, model: dict[str, Any],
           options: dict[str, Any], image_ids: list[str] | None = None,
           voice_ids: list[str] | None = None) -> dict[str, Any]:
    """Turn a plan into queued generations, in one transaction.

    The prompt for each pair is rendered here rather than at submit time. Two
    reasons, both about being able to explain a clip six weeks later: the row
    keeps the exact text that was sent, and editing the template afterwards
    cannot rewrite the history of a batch that already ran.
    """
    planned = plan(workspace_id, image_ids=image_ids, voice_ids=voice_ids)
    pairs = planned["pairs"]
    if not pairs:
        raise BatchError(
            "there is nothing to pair",
            hint="A batch needs at least one unused image and one unused "
                 "voice-over. Add some in the Library, or reset a few to unused.")

    # The workspace's own template if it has one, otherwise the account's, then
    # the built-in. Resolved here so the batch is rendered with whatever was in
    # force at the moment it was queued.
    template, source = prompts.resolve(user_id, workspace_id)
    try:
        prompts.validate(template)
    except prompts.TemplateError as exc:
        raise BatchError(
            str(exc),
            hint=("This workspace has its own template — fix it in Create → Batch."
                  if source == prompts.WORKSPACE else "Settings → Prompt template."))

    # Read every voice-over up front: one query instead of one per pair, and it
    # means a blank one is caught before anything is queued rather than halfway
    # through writing four hundred rows.
    voice_ids_used = [v for _i, v in pairs]
    bodies = {
        r["id"]: (r["body"] or "").strip()
        for r in store.db().execute(
            f"SELECT id, body FROM library_texts WHERE id IN "
            f"({','.join('?' * len(voice_ids_used))})", voice_ids_used)
    }
    blank = [v for v in voice_ids_used if not bodies.get(v)]
    if blank:
        raise BatchError(
            f"{len(blank)} of the chosen voice-overs have no text",
            hint="Every voice-over needs a spoken line. Edit or remove the empty ones.")

    batch_id = store.new_id()
    now = time.time()
    cost = store.estimate_cost(model, options["duration"], options["audio"])

    rows = []
    for asset_id, voice_id in pairs:
        rows.append((
            store.new_id(), batch_id, workspace_id, user_id, model["id"],
            prompts.render(template, bodies[voice_id]),
            options.get("negative_prompt") or None,
            voice_id, asset_id,
            options["aspect"], options["duration"], options["resolution"],
            1 if options["audio"] else 0, options["person_generation"],
            1 if options["auto_caption"] else 0, cost, now, now,
        ))

    conn = store.db()
    with conn:                       # one transaction: all the rows, or none
        conn.executemany(
            """
            INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id,
                prompt_text, negative_prompt, text_id, asset_id, aspect_ratio,
                duration_seconds, resolution, generate_audio, person_generation,
                auto_caption, status, est_cost_usd, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'queued', ?,?,?)
            """, rows)

    return {"batch_id": batch_id, "count": len(rows),
            "generation_ids": [r[0] for r in rows],
            "est_cost_usd": round(cost * len(rows), 2), "plan": planned}


# ------------------------------------------------------------------ progress

# Anything not finished is "working", and that has to agree with generate.py.
LIVE = ("queued", "submitting", "generating", "downloading")


def progress(workspace_id: str, limit: int = 5, offset: int = 0) -> dict[str, Any]:
    """A page of batches with their tallies — one query, not one per batch.

    Paged because a workspace accumulates them: forty runs is forty progress
    bars, and the composer sits above them all.
    """
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    # Long reels stamp their clips with a batch_id too (so retry and cancel
    # work on them), but they have their own list; they are not batches here.
    not_long = "AND batch_id NOT IN (SELECT id FROM longreels)"
    total = store.db().execute(
        "SELECT COUNT(DISTINCT batch_id) n FROM generations "
        f"WHERE workspace_id = ? AND batch_id IS NOT NULL {not_long}",
        (workspace_id,)).fetchone()["n"]
    rows = store.db().execute(
        f"""
        SELECT batch_id,
               COUNT(*)                                              total,
               SUM(status = 'done')                                  done,
               SUM(status = 'failed')                                failed,
               SUM(status IN ('queued','submitting','generating','downloading')) working,
               MIN(created_at)                                       started_at,
               MAX(updated_at)                                       updated_at,
               SUM(COALESCE(est_cost_usd, 0))                        est_cost_usd
          FROM generations
         WHERE workspace_id = ? AND batch_id IS NOT NULL {not_long}
         GROUP BY batch_id
         ORDER BY started_at DESC
         LIMIT ? OFFSET ?
        """, (workspace_id, limit, offset)).fetchall()

    # Whether anything anywhere is still running, not just on this page — the
    # poller's cadence depends on it, and page 3 must not go quiet because
    # page 1 is where the work is.
    live = store.db().execute(
        f"SELECT COUNT(*) n FROM generations WHERE workspace_id = ? "
        f"AND batch_id IS NOT NULL {not_long} AND status IN ({','.join('?' * len(LIVE))})",
        (workspace_id, *LIVE)).fetchone()["n"]

    return {
        "batches": [{
            "batch_id": r["batch_id"], "total": r["total"], "done": r["done"] or 0,
            "failed": r["failed"] or 0, "working": r["working"] or 0,
            "started_at": r["started_at"], "updated_at": r["updated_at"],
            "est_cost_usd": round(r["est_cost_usd"] or 0, 2),
            "finished": (r["working"] or 0) == 0,
        } for r in rows],
        "total": total, "limit": limit, "offset": offset, "any_working": live > 0,
    }


def cancel(workspace_id: str, batch_id: str) -> int:
    """Drop whatever has not started yet.

    Only `queued` rows: once Vertex has the request it is being paid for either
    way, so pretending to cancel it would be a lie. Those are left to land.
    """
    conn = store.db()
    with conn:
        cur = conn.execute(
            "UPDATE generations SET status = 'cancelled', updated_at = ? "
            "WHERE workspace_id = ? AND batch_id = ? AND status = 'queued'",
            (time.time(), workspace_id, batch_id))
        return cur.rowcount
