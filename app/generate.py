"""The Veo generation pipeline.

Two long-lived tasks, mirroring the render worker that already lives in main.py:

  * a **submitter** that drains a queue and starts operations on Vertex
  * a **poller** that sweeps everything in flight and collects the results

Generation runs on Google's hardware, so unlike the ffmpeg burn there is no
reason to serialise it. The only cap is per user, and it exists to protect them
from their own Vertex quota rather than to protect this box.

When a clip lands it becomes an ordinary row in `jobs` and the existing captions
pipeline picks it up untouched — that is the whole point of doing it this way.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable

import db as store
import gcloud
import library
import longreel
import secretbox

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
IN_DIR = DATA_DIR / "in"

# In-flight generations per user. Vertex quota for Veo is low by default, and a
# 300-clip batch will hit it; failing slowly here beats a wall of 429s.
PER_USER_LIMIT = int(os.environ.get("VEO_CONCURRENCY", "4"))
POLL_EVERY = float(os.environ.get("VEO_POLL_SECONDS", "10"))
# How often to look for work the in-memory queue has lost. See `sweeper`.
SWEEP_EVERY = float(os.environ.get("VEO_SWEEP_SECONDS", "60"))
# Veo can take minutes. Well past that and something has gone quietly wrong.
STUCK_AFTER = float(os.environ.get("VEO_TIMEOUT_SECONDS", "1800"))

# How many finished operations to collect at once. `_collect` downloads the
# video inline, so a single sequential sweep means one 20 MB download stalls
# everybody else's poll — including a different user's.
COLLECT_CONCURRENCY = int(os.environ.get("VEO_COLLECT_CONCURRENCY", "4"))

# The scheduler. One global FIFO used to sit here, and it cost far more than it
# looked like: when a user was at `PER_USER_LIMIT` the submitter slept three
# seconds *inside its single worker*, so the whole pipeline — every user —
# stopped while it waited. Measured on the two-user day of 2026-09-23: 455
# generations, only 4.79 of 8 slots occupied on average while work was queued,
# i.e. **40% of the capacity the box already had was spent asleep**, and both
# users waited an average of 96 minutes from queue to submit.
#
# So work is held per user and handed out round-robin. A user at their limit is
# *skipped*, never waited on, which is what stops one person's 200-clip batch
# from being everybody else's problem.
PENDING: dict[str, deque[str]] = defaultdict(deque)
_RING: deque[str] = deque()                    # users with work, round-robin order
_RESERVED: dict[str, int] = defaultdict(int)   # slots handed out, not yet visible in the DB
_QUEUED: set[str] = set()                      # membership, so a duplicate enqueue is free
_WAKE = asyncio.Event()                        # new work arrived, or a slot came free

# main.py registers this so we can hand a finished video to the captions
# pipeline without importing main and creating a cycle.
_make_job: Callable[..., str] | None = None


def set_job_factory(fn: Callable[..., str]) -> None:
    global _make_job
    _make_job = fn


# --------------------------------------------------------------- credentials


def credentials_for(user_id: str) -> gcloud.Credentials | None:
    row = store.db().execute(
        "SELECT * FROM google_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    key_json = secretbox.open_(row["key_ciphertext"], row["key_nonce"], aad=user_id)
    keys = row.keys()
    return gcloud.Credentials(
        key_json=key_json, project_id=row["project_id"], location=row["location"],
        bucket=row["bucket"], client_email=row["client_email"],
        kind=(row["auth_kind"] if "auth_kind" in keys else "service_account"))


# ---------------------------------------------------------------- generation


def _set(gen_id: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    store.db().execute(f"UPDATE generations SET {cols} WHERE id = ?",
                       (*fields.values(), gen_id))
    store.db().commit()


def _pair_of(gen_id: str):
    """The row, for the two library ids hanging off it. Only read on an outcome,
    so the cost is one query per finished generation rather than per poll."""
    return store.db().execute(
        "SELECT id, batch_id, workspace_id, asset_id, text_id FROM generations "
        "WHERE id = ?", (gen_id,)).fetchone()


def _mark_pair(gen_id: str, *, used: bool, error: str = "") -> None:
    """Push the outcome back onto the image and the voice-over that made it.

    Only for batch rows. `status` is the batch pipeline's lifecycle — a single
    generation reusing one reference photo ten times must not find it marked
    used after the first, which is exactly how it behaved before batches
    existed. See library.py.
    """
    row = _pair_of(gen_id)
    if row is None or not row["batch_id"]:
        return
    # A long reel uses one photo for every clip on purpose. Marking it used would
    # take the person's face out of the next batch's "all unused" pool.
    if longreel.is_longreel_batch(row["batch_id"]):
        return
    try:
        for kind_name, row_id in (("images", row["asset_id"]),
                                  ("voiceovers", row["text_id"])):
            if not row_id:
                continue
            if used:
                library.mark_used(kind_name, row_id, gen_id)
            else:
                library.mark_failed(kind_name, row_id, gen_id, error)
    except Exception as exc:  # noqa: BLE001 — bookkeeping must never fail a clip
        print(f"[veo mark] {gen_id}: could not update the library: {exc}", flush=True)


def _fail(gen_id: str, exc: Exception) -> None:
    if isinstance(exc, gcloud.GoogleError):
        message, hint = exc.message[:800], exc.hint[:400]
    else:
        message, hint = str(exc)[:800], ""
    _set(gen_id, status="failed", error=message, error_hint=hint)
    # Recorded on both halves of the pair, so the library itself shows which
    # image and which line went wrong and why. The queue does not stop.
    _mark_pair(gen_id, used=False, error=message)
    row = _pair_of(gen_id)
    batch = f" batch={row['batch_id']}" if row is not None and row["batch_id"] else ""
    print(f"[veo fail]{batch} {gen_id}: {message}", flush=True)


def enqueue(gen_id: str) -> None:
    """Hand a generation to the scheduler. Idempotent — the sweeper and
    `resume_on_boot` both re-enqueue liberally and must stay free to do so."""
    if gen_id in _QUEUED:
        return
    row = store.db().execute(
        "SELECT user_id FROM generations WHERE id = ?", (gen_id,)).fetchone()
    if row is None:
        return
    uid = row["user_id"] or ""
    PENDING[uid].append(gen_id)
    _QUEUED.add(gen_id)
    if uid not in _RING:
        _RING.append(uid)
    _WAKE.set()


def qsize() -> int:
    """Everything waiting to be submitted, across all users."""
    return len(_QUEUED)


def _next_ready() -> tuple[str, str] | None:
    """The next (user_id, gen_id) that can actually be submitted right now.

    Walks the user ring at most once. A user at their limit is skipped, not
    waited on — that skip is the whole point of this function. Returns None
    when nothing is eligible, which means either nothing is queued or everyone
    is genuinely full; the caller then waits on `_WAKE` instead of spinning.

    A slot is reserved here and released in `_run_submit`, because the DB does
    not show the generation as in-flight until `_submit_one` sets `submitting`,
    and without the reservation several tasks would read the same free slot.
    """
    checked, users = 0, len(_RING)
    while checked < users and _RING:
        uid = _RING[0]
        queued = PENDING.get(uid)
        if not queued:
            _RING.popleft()          # out of work: drop out of the ring entirely
            users -= 1
            continue
        _RING.rotate(-1)             # its turn is spent either way — keeps it fair
        checked += 1
        if _in_flight(uid) + _RESERVED[uid] >= PER_USER_LIMIT:
            continue
        gen_id = queued.popleft()
        _QUEUED.discard(gen_id)
        _RESERVED[uid] += 1
        return uid, gen_id
    return None


def _in_flight(user_id: str) -> int:
    return store.db().execute(
        "SELECT COUNT(*) n FROM generations "
        "WHERE user_id = ? AND status IN ('submitting','generating','downloading')",
        (user_id,)).fetchone()["n"]


def _reference_image(row) -> tuple[bytes | None, str]:
    if not row["asset_id"]:
        return None, "image/jpeg"
    asset = store.db().execute("SELECT * FROM library_assets WHERE id = ?",
                               (row["asset_id"],)).fetchone()
    if asset and Path(asset["path"]).exists():
        return Path(asset["path"]).read_bytes(), (asset["mime"] or "image/jpeg")
    return None, "image/jpeg"


def _finish(row, gen_id: str, size: int) -> None:
    """Hand a finished video to the captions pipeline. Shared by both paths."""
    if _make_job is None:  # pragma: no cover — wiring bug, not a runtime one
        _fail(gen_id, RuntimeError("job factory not registered"))
        return
    stem = (row["prompt_text"] or "reel").strip().split("\n")[0][:48].strip()
    stem = "".join(c for c in stem if c.isalnum() or c in " -_").strip() or "reel"
    job_id = _make_job(path=IN_DIR / f"{gen_id}.mp4", filename=f"{stem}.mp4",
                       workspace_id=row["workspace_id"], user_id=row["user_id"],
                       auto_caption=bool(row["auto_caption"]))
    _set(gen_id, status="done", job_id=job_id, error=None, error_hint=None)
    _mark_pair(gen_id, used=True)
    batch = f" batch={row['batch_id']}" if row["batch_id"] else ""
    print(f"[veo done]{batch} {gen_id}: {size} bytes -> job {job_id}", flush=True)


async def _submit_one(gen_id: str) -> None:
    row = store.db().execute("SELECT * FROM generations WHERE id = ?",
                             (gen_id,)).fetchone()
    if row is None or row["status"] != "queued":
        return

    if _in_flight(row["user_id"]) >= PER_USER_LIMIT:
        # Should not happen: the scheduler reserves a slot before handing work
        # over. Kept as a net so the cap is never exceeded if it ever does —
        # and it puts the work back rather than dropping it. It must not sleep:
        # sleeping here is exactly the bug this scheduler was written to fix.
        enqueue(gen_id)
        return

    try:
        cred = credentials_for(row["user_id"])
        if cred is None:
            raise gcloud.GoogleError(
                "no Google Cloud account is linked",
                hint="Settings → Google Cloud, upload a service account key.")

        model = store.model(row["model_id"]) or {}
        image_bytes, image_mime = _reference_image(row)
        _set(gen_id, status="submitting")

        if model.get("api") == "gemini":
            # Same rhythm as Veo — start it, keep the name, let the poller
            # collect it — just a different API underneath. See gcloud.py.
            name = await gcloud.interaction_create(
                cred, model=row["model_id"], prompt=row["prompt_text"],
                duration=row["duration_seconds"], aspect_ratio=row["aspect_ratio"],
                image_bytes=image_bytes, image_mime=image_mime,
                location=model.get("location"), output_prefix=f"{gen_id}/")
            _set(gen_id, status="generating", operation_name=name,
                 submitted_at=time.time(), error=None, error_hint=None)
            return
        operation = await gcloud.submit(
            cred,
            model=row["model_id"],
            prompt=row["prompt_text"],
            negative_prompt=row["negative_prompt"] or "",
            duration=row["duration_seconds"],
            aspect_ratio=row["aspect_ratio"],
            resolution=row["resolution"],
            generate_audio=bool(row["generate_audio"]),
            person_generation=row["person_generation"],
            seed=row["seed"],
            image_bytes=image_bytes,
            image_mime=image_mime,
            output_prefix=f"{gen_id}/",
        )
        _set(gen_id, status="generating", operation_name=operation,
             submitted_at=time.time(), error=None, error_hint=None)
    except Exception as exc:  # noqa: BLE001 — surfaced on the card
        _fail(gen_id, exc)


async def _collect(row) -> None:
    """A finished operation: pull the video down and hand it to the captions
    pipeline as a perfectly ordinary upload."""
    gen_id = row["id"]
    cred = credentials_for(row["user_id"])
    if cred is None:
        _fail(gen_id, gcloud.GoogleError("the linked Google account was removed"))
        return

    model = store.model(row["model_id"]) or {}
    gemini = model.get("api") == "gemini"

    if gemini:
        result = await gcloud.interaction_poll(cred, row["operation_name"],
                                               model.get("location"))
    else:
        result = await gcloud.poll(cred, row["model_id"], row["operation_name"])

    if not result.get("done"):
        if row["submitted_at"] and time.time() - row["submitted_at"] > STUCK_AFTER:
            _fail(gen_id, gcloud.GoogleError(
                f"gave up after {STUCK_AFTER / 60:.0f} minutes with no result",
                hint="Check the operation in Cloud Console; it may still finish there."))
        return

    dest = IN_DIR / f"{gen_id}.mp4"
    if gemini:
        # Three ways a video can come back, and all three happen: inline bytes
        # for a small clip, a gs:// object because we asked for URI delivery
        # into the linked bucket, or a plain https URI if the model ignores that.
        uri = result.get("uri") or ""
        _set(gen_id, status="downloading", gcs_uri=uri or None)
        if result.get("data") is not None:
            dest.write_bytes(result["data"])
            size = len(result["data"])
        elif uri.startswith("gs://"):
            # Same download-then-delete as Veo, so nothing is left costing them
            # storage.
            size = await gcloud.fetch_output(cred, uri, dest)
        else:
            size = await gcloud.fetch_file(cred, uri, dest)
    elif result.get("data") is not None:
        # No bucket: the operation carried the video itself.
        _set(gen_id, status="downloading")
        dest.write_bytes(result["data"])
        size = len(result["data"])
    else:
        _set(gen_id, status="downloading", gcs_uri=result["gcs_uri"])
        size = await gcloud.fetch_output(cred, result["gcs_uri"], dest)

    if not size:
        _fail(gen_id, gcloud.GoogleError("the downloaded video was empty"))
        dest.unlink(missing_ok=True)
        return

    _finish(row, gen_id, size)


async def _run_submit(uid: str, gen_id: str) -> None:
    """One submission, off the scheduler loop.

    It runs as its own task because `_submit_one` makes a network call to
    Vertex — with the reference image in the body, so seconds, not
    milliseconds. Awaiting it inline would put the single scheduler back to
    sleep for the duration and re-create the stall this design removes.
    """
    try:
        await _submit_one(gen_id)
    except Exception as exc:  # noqa: BLE001 — one submission must not kill the loop
        print(f"[veo submit] {gen_id}: {exc}", flush=True)
    finally:
        # By now the row is `generating` or `failed`, so the DB tells the truth
        # about this slot again and the reservation can go.
        _RESERVED[uid] = max(0, _RESERVED[uid] - 1)
        _WAKE.set()


async def submitter() -> None:
    while True:
        try:
            nxt = _next_ready()
        except Exception as exc:  # noqa: BLE001 — the worker must never die
            print(f"[veo submit] scheduler: {exc}", flush=True)
            nxt = None
        if nxt is None:
            # Nothing eligible: either nothing is queued, or every user is at
            # their limit. Wait to be woken rather than polling. The ceiling is
            # a backstop for a wake-up that never comes — it costs a second,
            # where the old code cost three per item, always.
            _WAKE.clear()
            try:
                await asyncio.wait_for(_WAKE.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            continue
        asyncio.create_task(_run_submit(*nxt))


async def poller() -> None:
    while True:
        try:
            # Both surfaces are long-running and both leave a name behind — a Veo
            # operation or a Gemini interaction — so one loop collects them and
            # `_collect` picks the right API. The guard is for rows that reached
            # `generating` without a name, which should not happen and would
            # otherwise be polled with a null every tick forever.
            rows = store.db().execute(
                "SELECT * FROM generations WHERE status = 'generating' "
                "AND operation_name IS NOT NULL ORDER BY submitted_at").fetchall()

            # Collected a few at a time rather than strictly one after another.
            # `_collect` downloads the finished video inline, so sequentially a
            # single slow download held up every other user's poll behind it —
            # and `ORDER BY submitted_at` meant whoever started first was always
            # first in that queue.
            sem = asyncio.Semaphore(COLLECT_CONCURRENCY)

            async def collect_one(r) -> None:
                async with sem:
                    try:
                        await _collect(r)
                    except Exception as exc:  # noqa: BLE001 — one bad row must not
                        _fail(r["id"], exc)      # stall everybody else's

            if rows:
                await asyncio.gather(*(collect_one(r) for r in rows))
                # Something may have finished and freed a slot; do not make the
                # submitter discover that on its own a second later.
                _WAKE.set()
        except Exception as exc:  # noqa: BLE001
            print(f"[veo poll] {exc}", flush=True)
        await asyncio.sleep(POLL_EVERY)


async def sweeper() -> None:
    """Re-enqueue anything left `queued` that nobody is working on.

    The queue of record is the `generations` table; the in-memory scheduler is
    only a nudge to the submitter. Those two can drift — a task cancelled at
    just the wrong moment, an exception between the INSERT and the enqueue —
    and on a batch of four hundred running for an hour, "almost never" is not a
    safe bet. Anything the scheduler has lost is picked back up within a minute.

    Re-enqueuing something already pending is free: `enqueue` is idempotent, and
    `_submit_one` re-reads the row and returns unless it is still `queued`.
    """
    while True:
        await asyncio.sleep(SWEEP_EVERY)
        try:
            if qsize():
                continue            # the submitter still has work; leave it alone
            rows = store.db().execute(
                "SELECT id FROM generations WHERE status = 'queued' "
                "ORDER BY created_at LIMIT 200").fetchall()
            if rows:
                print(f"[veo sweep] re-queued {len(rows)} stranded generation(s)",
                      flush=True)
            for row in rows:
                enqueue(row["id"])
        except Exception as exc:  # noqa: BLE001 — the worker must never die
            print(f"[veo sweep] {exc}", flush=True)


def resume_on_boot() -> None:
    """Operations survive a restart on Google's side, so pick them back up.

    This is what makes a batch survive the browser being closed, the tab being
    refreshed, or the container being recreated mid-run: none of the state that
    matters lives in the page. Anything caught mid-submit or mid-download is
    safe to retry from scratch — a submit that never reached Vertex costs
    nothing, and a download that never finished left no job behind.
    """
    conn = store.db()
    queued = [r["id"] for r in conn.execute(
        "SELECT id FROM generations WHERE status IN ('queued','submitting') "
        "ORDER BY created_at")]
    for gen_id in queued:
        conn.execute("UPDATE generations SET status='queued' WHERE id=?", (gen_id,))
        enqueue(gen_id)   # same connection, so it reads back the row it just wrote
    cur = conn.execute(
        "UPDATE generations SET status='generating' "
        "WHERE status='downloading' AND operation_name IS NOT NULL")
    redownload = cur.rowcount

    # Both surfaces keep the work on Google's side — a Veo operation or a Gemini
    # interaction — so anything with a name is genuinely resumable and is left
    # alone above. A row that reached `generating` with no name never got that
    # far, and nothing can be polled for it.
    lost = conn.execute(
        "UPDATE generations SET status='failed', "
        "error='interrupted by a restart before it was accepted', "
        "error_hint='Nothing was started on Google''s side, so retrying is free.' "
        "WHERE status IN ('generating','downloading') AND operation_name IS NULL")
    conn.commit()
    if lost.rowcount:
        print(f"[veo boot] {lost.rowcount} in-call generation(s) lost to the restart",
              flush=True)

    live = conn.execute(
        "SELECT COUNT(*) n FROM generations WHERE status = 'generating'").fetchone()["n"]
    if queued or live:
        print(f"[veo boot] resumed {len(queued)} queued, {live} in flight "
              f"({redownload} to re-download)", flush=True)
