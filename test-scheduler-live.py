#!/usr/bin/env python3
"""Drives the REAL scheduler in app/generate.py against a temp database.

test-scheduler.py models the two designs to compare them; this one calls the
actual `enqueue` / `_next_ready` / `submitter` / `_run_submit`, with only the
Vertex call replaced. If the shipped code and the model ever disagree, this is
the one that is right.

    docker run --rm -v "$PWD:/w" -w /w -e DATA_DIR=/tmp/live \\
      captions-api:latest python /w/test-scheduler-live.py
"""

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["DATA_DIR"] = str(TMP)
# The working tree first, so this tests the code on disk rather than whatever
# was baked into the image — the whole point is to check the edit before a build.
sys.path.insert(0, "/app")
sys.path.insert(0, "/w/app")

import db as store            # noqa: E402
import generate               # noqa: E402

store.DATA_DIR = TMP
store.DB_PATH = TMP / "jobs.db"
store.init()

passed = failed = 0


def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok    {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}  {detail}")


def seed(user_id: str, n: int, prefix: str) -> list[str]:
    ids = []
    conn = store.db()
    for i in range(n):
        gid = f"{prefix}{i:04d}"
        conn.execute(
            "INSERT INTO generations (id, workspace_id, user_id, model_id, prompt_text,"
            " aspect_ratio, duration_seconds, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,'queued',?,?)",
            (gid, "ws1", user_id, "gemini-omni-flash-preview", "x", "9:16", "8",
             time.time(), time.time()))
        ids.append(gid)
    conn.commit()
    return ids


def reset_scheduler():
    generate.PENDING.clear()
    generate._RING.clear()
    generate._RESERVED.clear()
    generate._QUEUED.clear()


# --------------------------------------------------------------------------
print("=== enqueue / qsize are idempotent ===")
reset_scheduler()
ids = seed("u1", 3, "a")
for g in ids:
    generate.enqueue(g)
for g in ids:
    generate.enqueue(g)            # the sweeper does exactly this
check("three queued, duplicates free", generate.qsize() == 3, f"got {generate.qsize()}")
check("unknown id is ignored", (generate.enqueue("nope"), generate.qsize())[1] == 3)

print("\n=== _next_ready hands out at most PER_USER_LIMIT per user ===")
reset_scheduler()
seed("u2", 20, "b")
for g in [f"b{i:04d}" for i in range(20)]:
    generate.enqueue(g)
handed = []
while True:
    nxt = generate._next_ready()
    if nxt is None:
        break
    handed.append(nxt)
check(f"stopped at the limit ({generate.PER_USER_LIMIT})",
      len(handed) == generate.PER_USER_LIMIT, f"handed {len(handed)}")
check("the rest is still queued", generate.qsize() == 20 - generate.PER_USER_LIMIT)
check("reservations counted", generate._RESERVED["u2"] == generate.PER_USER_LIMIT)

print("\n=== a full user is skipped, not waited on ===")
# u3 is at its limit; u4 has one item. The old code slept 3s on u3 before ever
# looking at u4. _next_ready must return u4's work immediately.
reset_scheduler()
seed("u3", 10, "c")
seed("u4", 1, "d")
for g in [f"c{i:04d}" for i in range(10)]:
    generate.enqueue(g)
generate.enqueue("d0000")
t0 = time.monotonic()
picks = []
for _ in range(generate.PER_USER_LIMIT + 1):
    nxt = generate._next_ready()
    if nxt:
        picks.append(nxt[0])
elapsed = time.monotonic() - t0
# The property that matters: u4's single clip is served almost immediately,
# not after u3's whole batch. The ring gives it the second slot.
check(f"the one-clip user is served early (order {picks})",
      "u4" in picks[:2], f"got {picks}")
check("u3 is capped even though it has work left",
      picks.count("u3") <= generate.PER_USER_LIMIT, f"got {picks}")
check("without blocking", elapsed < 0.05, f"took {elapsed:.3f}s")

print("\n=== round-robin is fair between two busy users ===")
reset_scheduler()
seed("u5", 50, "e")
seed("u6", 50, "f")
for i in range(50):
    generate.enqueue(f"e{i:04d}")
    generate.enqueue(f"f{i:04d}")
order = []
for _ in range(8):
    nxt = generate._next_ready()
    if nxt:
        order.append(nxt[0])
check("alternates users", order == ["u5", "u6"] * 4, f"got {order}")


# --------------------------------------------------------------------------
print("\n=== the real submitter loop, with Vertex replaced ===")


async def run_submitter():
    reset_scheduler()
    DURATION = 0.30          # 'Google-side' time, compressed
    CALL = 0.05              # the submit HTTP call

    seed("u7", 24, "g")
    seed("u8", 6, "h")
    for i in range(24):
        generate.enqueue(f"g{i:04d}")
    for i in range(6):
        generate.enqueue(f"h{i:04d}")

    done_at: dict[str, float] = {}
    started: dict[str, float] = {}
    t_start = time.monotonic()

    async def fake_submit(gen_id: str) -> None:
        row = store.db().execute("SELECT * FROM generations WHERE id=?",
                                 (gen_id,)).fetchone()
        if row is None or row["status"] != "queued":
            return
        generate._set(gen_id, status="submitting")
        await asyncio.sleep(CALL)
        generate._set(gen_id, status="generating", operation_name="op-" + gen_id,
                      submitted_at=time.time())
        started[gen_id] = time.monotonic() - t_start

        async def finish():
            await asyncio.sleep(DURATION)
            generate._set(gen_id, status="done")
            done_at[gen_id] = time.monotonic() - t_start
            generate._WAKE.set()
        asyncio.create_task(finish())

    generate._submit_one = fake_submit
    task = asyncio.create_task(generate.submitter())

    # peak concurrency, sampled while it runs
    peak = {"u7": 0, "u8": 0}
    while len(done_at) < 30 and time.monotonic() - t_start < 30:
        for u in peak:
            peak[u] = max(peak[u], generate._in_flight(u))
        await asyncio.sleep(0.01)
    task.cancel()
    return started, done_at, peak, time.monotonic() - t_start


started, done_at, peak, wall = asyncio.run(run_submitter())
check("everything was submitted", len(started) == 30, f"got {len(started)}")
check("everything finished", len(done_at) == 30, f"got {len(done_at)}")
check(f"u7 never exceeded the limit (peak {peak['u7']})",
      peak["u7"] <= generate.PER_USER_LIMIT)
check(f"u8 never exceeded the limit (peak {peak['u8']})",
      peak["u8"] <= generate.PER_USER_LIMIT)
check("both users actually ran concurrently", peak["u8"] >= 2, f"u8 peak {peak['u8']}")
check("the queue drained", generate.qsize() == 0, f"{generate.qsize()} left")
check("no reservation leaked", all(v == 0 for v in generate._RESERVED.values()),
      dict(generate._RESERVED))

# The small user must not be stuck behind the big one: its last clip should be
# finished well before the big user's last. With the old FIFO it was interleaved
# by accident; here it is by construction.
u8_last = max(v for k, v in started.items() if k.startswith("h"))
u7_last = max(v for k, v in started.items() if k.startswith("g"))
check(f"small batch finished first ({u8_last:.2f}s vs {u7_last:.2f}s)",
      u8_last < u7_last)

print(f"\n  wall clock: {wall:.2f}s for 30 generations")
print("=" * 60)
print(f"  {passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
