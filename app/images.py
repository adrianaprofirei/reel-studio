"""Image generation and editing with the Gemini image models.

Deliberately simpler than the video pipeline next door. An image is one
`generateContent` call that returns bytes — there is no long-running operation
to poll, no Cloud Storage bucket, and nothing for ffmpeg to do. So instead of a
submitter and a poller there is one worker draining one queue.

What makes it worth having is where the result goes: straight into the Library
as an ordinary asset. Edit forty photos with one instruction and they land
beside the originals, ready to pair with voice-overs exactly as an uploaded
picture would be. Nothing downstream knows the difference.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Callable

import db as store
import gcloud

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
LIBRARY_DIR = DATA_DIR / "library"

# Images are quick and cheap, but they are still somebody's money and somebody
# else's quota. Two at a time per person keeps a forty-photo edit polite.
PER_USER_LIMIT = int(os.environ.get("IMAGE_CONCURRENCY", "2"))
SWEEP_EVERY = float(os.environ.get("IMAGE_SWEEP_SECONDS", "60"))
MAX_BATCH = 500

# A 429 from Vertex means "too fast", not "no". The default per-project quota on
# the image models is small — a batch of seventeen exhausts it in under five
# seconds — so treating it as failure turns an ordinary rate limit into fifteen
# dead pictures. Backing off and coming back is the whole fix.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = int(os.environ.get("IMAGE_MAX_ATTEMPTS", "6"))
# 8s, 16s, 32s, 64s, 120s, 120s — long enough for a per-minute quota to refill.
def _backoff(attempt: int) -> float:
    return min(120.0, 8.0 * (2 ** max(0, attempt - 1)))

QUEUE: asyncio.Queue[str] = asyncio.Queue()

# main.py registers this so a finished image becomes a Library asset without
# importing main and creating a cycle — the same arrangement generate.py uses.
_make_asset: Callable[..., str] | None = None


def set_asset_factory(fn: Callable[..., str]) -> None:
    global _make_asset
    _make_asset = fn


def _set(gen_id: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    store.db().execute(f"UPDATE image_gens SET {cols} WHERE id = ?",
                       (*fields.values(), gen_id))
    store.db().commit()


def _fail(gen_id: str, exc: Exception) -> None:
    if isinstance(exc, gcloud.GoogleError):
        message, hint = exc.message[:800], exc.hint[:400]
    else:
        message, hint = str(exc)[:800], ""
    _set(gen_id, status="failed", error=message, error_hint=hint)
    print(f"[image fail] {gen_id}: {message}", flush=True)


def enqueue(gen_id: str) -> None:
    QUEUE.put_nowait(gen_id)


def _in_flight(user_id: str) -> int:
    return store.db().execute(
        "SELECT COUNT(*) n FROM image_gens WHERE user_id = ? AND status = 'working'",
        (user_id,)).fetchone()["n"]


async def _run_one(gen_id: str) -> None:
    row = store.db().execute("SELECT * FROM image_gens WHERE id = ?",
                             (gen_id,)).fetchone()
    if row is None or row["status"] != "queued":
        return

    if _in_flight(row["user_id"]) >= PER_USER_LIMIT:
        await asyncio.sleep(2)          # come back to it; do not spin, do not drop
        QUEUE.put_nowait(gen_id)
        return

    try:
        import generate                 # local import: avoids an import cycle
        cred = generate.credentials_for(row["user_id"])
        if cred is None:
            raise gcloud.GoogleError(
                "no Google Cloud account is linked",
                hint="Settings → Google Cloud. Image generation bills to your "
                     "own project, the same as video does.")

        source_bytes, source_mime = None, "image/jpeg"
        if row["source_asset_id"]:
            asset = store.db().execute(
                "SELECT * FROM library_assets WHERE id = ?",
                (row["source_asset_id"],)).fetchone()
            if asset is None or not Path(asset["path"]).exists():
                raise gcloud.GoogleError(
                    "the picture being edited is gone",
                    hint="It was deleted from the Library after this was queued.")
            source_bytes = Path(asset["path"]).read_bytes()
            source_mime = asset["mime"] or "image/jpeg"

        _set(gen_id, status="working", error=None, error_hint=None)
        model = store.model(row["model_id"]) or {}
        data, mime = await gcloud.generate_image(
            cred, model=row["model_id"], prompt=row["prompt_text"],
            source_bytes=source_bytes, source_mime=source_mime,
            aspect_ratio=row["aspect_ratio"], image_size=row["image_size"],
            mime_type=row["mime_type"], thinking_level=row["thinking_level"],
            location=model.get("location"))

        if _make_asset is None:  # pragma: no cover — wiring bug, not a runtime one
            raise RuntimeError("asset factory not registered")
        asset_id = _make_asset(data=data, mime=mime, workspace_id=row["workspace_id"],
                               user_id=row["user_id"], name=_name_for(row))
        _set(gen_id, status="done", asset_id=asset_id)
        print(f"[image done] {gen_id}: {len(data)} bytes -> asset {asset_id}", flush=True)
    except gcloud.GoogleError as exc:
        # Rate limited or a wobble on Google's side: put it back rather than
        # burning it. The row returns to `queued`, so the composer keeps
        # counting it as in flight instead of reporting a failure that is not one.
        attempts = (row["attempts"] or 0) + 1
        if exc.status in RETRYABLE_STATUS and attempts <= MAX_ATTEMPTS:
            delay = _backoff(attempts)
            _set(gen_id, status="queued", attempts=attempts,
                 error=None, error_hint=None)
            print(f"[image retry] {gen_id}: {exc.status} — attempt {attempts}"
                  f"/{MAX_ATTEMPTS}, waiting {delay:.0f}s", flush=True)
            asyncio.create_task(_requeue_after(gen_id, delay))
            return
        if exc.status in RETRYABLE_STATUS:
            exc = gcloud.GoogleError(
                f"still rate limited after {MAX_ATTEMPTS} attempts",
                hint="Your project's per-minute quota for this model is too small "
                     "for a batch this size. Ask for more in Cloud Console → IAM & "
                     "Admin → Quotas (search the model name), or run fewer at once.",
                status=exc.status)
        _set(gen_id, attempts=attempts)
        _fail(gen_id, exc)
    except Exception as exc:  # noqa: BLE001 — one image must not stop the queue
        _fail(gen_id, exc)


async def _requeue_after(gen_id: str, delay: float) -> None:
    """Put one back on the queue later, without blocking the single worker."""
    try:
        await asyncio.sleep(delay)
        QUEUE.put_nowait(gen_id)
    except asyncio.CancelledError:  # a restart; the sweeper picks it up instead
        pass


def _name_for(row) -> str:
    """A filename somebody can recognise in a grid of forty."""
    stem = (row["prompt_text"] or "image").strip().split("\n")[0][:40].strip()
    stem = "".join(c for c in stem if c.isalnum() or c in " -_").strip() or "image"
    return f"{stem}.jpg" if row["mime_type"] == "image/jpeg" else f"{stem}.png"


# A small gap between calls. The worker is a single consumer, so this is the
# simplest possible rate limit and it costs a batch of forty about twenty
# seconds — far less than one 429 round trip would.
PACE = float(os.environ.get("IMAGE_PACE_SECONDS", "0.5"))


async def worker() -> None:
    while True:
        gen_id = await QUEUE.get()
        try:
            await _run_one(gen_id)
            await asyncio.sleep(PACE)
        except Exception as exc:  # noqa: BLE001 — the worker must never die
            print(f"[image worker] {gen_id}: {exc}", flush=True)
        finally:
            QUEUE.task_done()


async def sweeper() -> None:
    """Pick up anything the in-memory queue lost, exactly as the video side does."""
    while True:
        await asyncio.sleep(SWEEP_EVERY)
        try:
            if QUEUE.qsize():
                continue
            rows = store.db().execute(
                "SELECT id FROM image_gens WHERE status = 'queued' "
                "ORDER BY created_at LIMIT 200").fetchall()
            if rows:
                print(f"[image sweep] re-queued {len(rows)}", flush=True)
            for r in rows:
                QUEUE.put_nowait(r["id"])
        except Exception as exc:  # noqa: BLE001
            print(f"[image sweep] {exc}", flush=True)


def resume_on_boot() -> None:
    """`working` means an HTTP call that a restart has already killed. Unlike a
    Veo operation there is nothing running on Google's side to reattach to, but
    unlike Veo it also costs pennies, so re-queueing is kinder than failing."""
    conn = store.db()
    conn.execute("UPDATE image_gens SET status='queued' WHERE status='working'")
    conn.commit()
    rows = conn.execute(
        "SELECT id FROM image_gens WHERE status='queued' ORDER BY created_at").fetchall()
    for r in rows:
        QUEUE.put_nowait(r["id"])
    if rows:
        print(f"[image boot] resumed {len(rows)} queued", flush=True)


def progress(workspace_id: str, limit: int = 24, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    total = store.db().execute(
        "SELECT COUNT(*) n FROM image_gens WHERE workspace_id = ?",
        (workspace_id,)).fetchone()["n"]
    rows = store.db().execute(
        "SELECT * FROM image_gens WHERE workspace_id = ? "
        "ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (workspace_id, limit, offset)).fetchall()
    working = store.db().execute(
        "SELECT COUNT(*) n FROM image_gens WHERE workspace_id = ? "
        "AND status IN ('queued','working')", (workspace_id,)).fetchone()["n"]
    spend = store.db().execute(
        "SELECT COALESCE(SUM(est_cost_usd),0) s FROM image_gens "
        "WHERE workspace_id = ? AND status != 'failed'", (workspace_id,)).fetchone()["s"]
    # The newest multi-picture run, so the composer can say "3 of 13" while it
    # happens. Without it a long edit looks identical to nothing happening.
    batch = None
    newest = store.db().execute(
        "SELECT batch_id FROM image_gens WHERE workspace_id = ? AND batch_id IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1", (workspace_id,)).fetchone()
    if newest:
        b = store.db().execute(
            "SELECT COUNT(*) total, SUM(status='done') done, SUM(status='failed') failed, "
            "SUM(status IN ('queued','working')) working FROM image_gens "
            "WHERE batch_id = ?", (newest["batch_id"],)).fetchone()
        batch = {"batch_id": newest["batch_id"], "total": b["total"],
                 "done": b["done"] or 0, "failed": b["failed"] or 0,
                 "working": b["working"] or 0}

    return {"images": [dict(r) for r in rows], "total": total, "limit": limit,
            "offset": offset, "working": working, "spend_usd": round(spend, 2),
            "batch": batch}
