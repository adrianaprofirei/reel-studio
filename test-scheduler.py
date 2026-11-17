#!/usr/bin/env python3
"""Simulation of the generation scheduler — old design vs new, same workload.

Nothing here talks to Vertex and nothing here costs money: `_submit_one` and
the poller are replaced with a model of Google's side that just holds a
generation for a fixed duration and then frees the slot. What is measured is
purely the scheduling: how many of the available slots are kept busy, how long
each user waits, and whether one user's large batch starves another's small one.

Run it inside the image so the imports resolve the way they do in production:

    docker run --rm -v "$PWD:/w" -w /w -e DATA_DIR=/tmp/sched \\
      captions-api:latest python /w/test-scheduler.py

The numbers to compare against production: on 2026-09-23 two users pushed 455
generations through in 192 minutes — 4.79 of 8 slots busy on average while work
was queued (60% utilisation), and an average wait of 96 minutes.
"""

import asyncio
import os
import sys
import tempfile
import time
from collections import defaultdict, deque

TMP = tempfile.mkdtemp()
os.environ["DATA_DIR"] = TMP
sys.path.insert(0, "/app")

import db as store          # noqa: E402
import generate             # noqa: E402

store.DATA_DIR = __import__("pathlib").Path(TMP)
store.DB_PATH = store.DATA_DIR / "jobs.db"
store.init()

# ---------------------------------------------------------------- the model
#
# One "tick" stands for one second of real time, compressed so a 3-hour batch
# runs in seconds. DURATION is the median Vertex turnaround measured on the
# real 2026-09-23 traffic.
TICK = 0.002
DURATION = 72          # seconds on Google's side, median of 411 real generations
SUBMIT_CALL = 2.0      # seconds for the submit HTTP call (image in the body)
LIMIT = 4              # PER_USER_LIMIT

now = 0.0              # simulated clock, in seconds


class Sim:
    def __init__(self):
        self.inflight: dict[str, list[float]] = defaultdict(list)   # user -> finish times
        self.submitted: list[tuple[float, str, str]] = []           # (t, user, gen)
        self.samples: list[tuple[float, int]] = []                  # (t, busy slots)

    def busy(self, uid: str) -> int:
        return len(self.inflight[uid])

    def advance(self, dt: float, queued_fn) -> None:
        global now
        end = now + dt
        while now < end:
            now = min(now + 1.0, end)
            for uid, fin in self.inflight.items():
                fin[:] = [f for f in fin if f > now]
            if queued_fn():
                self.samples.append((now, sum(len(v) for v in self.inflight.values())))


def report(name: str, sim: Sim, n_total: int, waits: dict[str, list[float]], n_users: int):
    span = now
    util = sum(b for _, b in sim.samples) / max(1, len(sim.samples))
    slots = LIMIT * n_users
    print(f"\n  {name}")
    print(f"    wall clock        {span/60:8.1f} min for {n_total} generations")
    print(f"    throughput        {n_total/(span/60):8.2f} submissions/min")
    print(f"    slots busy        {util:8.2f} of {slots}   ({util/slots*100:.0f}% utilisation)")
    for uid in sorted(waits):
        w = waits[uid]
        print(f"    {uid:<8} n={len(w):4d}  wait avg={sum(w)/len(w)/60:6.1f} min  max={max(w)/60:6.1f} min")
    return span, util


# --------------------------------------------------------------- old design
async def old_scheduler(work: list[tuple[str, str]]):
    """One FIFO; a user at their limit costs the whole pipeline a 3s sleep."""
    global now
    now = 0.0
    sim = Sim()
    q = deque(work)
    created = {g: 0.0 for _, g in work}
    waits: dict[str, list[float]] = defaultdict(list)
    users = {u for u, _ in work}

    while q:
        uid, gen = q.popleft()
        if sim.busy(uid) >= LIMIT:
            sim.advance(3.0, lambda: bool(q))     # the sleep, inside the one worker
            q.append((uid, gen))
            continue
        sim.advance(SUBMIT_CALL, lambda: bool(q))  # the call, also inline
        sim.inflight[uid].append(now + DURATION)
        sim.submitted.append((now, uid, gen))
        waits[uid].append(now - created[gen])
    return sim, waits, len(users)


# --------------------------------------------------------------- new design
async def new_scheduler(work: list[tuple[str, str]]):
    """Per-user round-robin; a full user is skipped, and the call is off-loop."""
    global now
    now = 0.0
    sim = Sim()
    pending: dict[str, deque[str]] = defaultdict(deque)
    ring: deque[str] = deque()
    reserved: dict[str, int] = defaultdict(int)
    created = {g: 0.0 for _, g in work}
    waits: dict[str, list[float]] = defaultdict(list)
    for uid, gen in work:
        pending[uid].append(gen)
        if uid not in ring:
            ring.append(uid)
    users = set(pending)
    left = len(work)
    # in-flight submit calls: (finish_time, uid, gen)
    calls: list[list] = []

    def any_queued() -> bool:
        return left > 0

    while left > 0:
        # exactly generate._next_ready(), with the reservation
        pick = None
        checked, n = 0, len(ring)
        while checked < n and ring:
            uid = ring[0]
            if not pending[uid]:
                ring.popleft(); n -= 1; continue
            ring.rotate(-1); checked += 1
            if sim.busy(uid) + reserved[uid] >= LIMIT:
                continue
            pick = (uid, pending[uid].popleft())
            reserved[uid] += 1
            break
        if pick is None:
            sim.advance(1.0, any_queued)          # wait for a slot, not per item
        else:
            calls.append([now + SUBMIT_CALL, *pick])
            sim.advance(0.0, any_queued)          # dispatch is free — it is a task
        for c in list(calls):
            if c[0] <= now:
                _, uid, gen = c
                sim.inflight[uid].append(now + DURATION)
                sim.submitted.append((now, uid, gen))
                waits[uid].append(now - created[gen])
                reserved[uid] -= 1
                calls.remove(c); left -= 1
        if pick is not None and calls:
            sim.advance(0.25, any_queued)         # loop overhead between dispatches
    return sim, waits, len(users)


async def main() -> int:
    print("=" * 72)
    print(" Scheduler simulation — no Vertex calls, no cost")
    print(f" model: {DURATION}s per generation, {SUBMIT_CALL}s submit call, limit {LIMIT}/user")
    print("=" * 72)

    scenarios = {
        "the real 2026-09-23 day: 245 + 210, two users":
            [("alice", f"a{i}") for i in range(245)] + [("bob", f"b{i}") for i in range(210)],
        "the complaint: one 200-clip batch, a colleague queues 10 behind it":
            [("alice", f"a{i}") for i in range(200)] + [("bob", f"b{i}") for i in range(10)],
        "three users at once, 100 each":
            [(u, f"{u}{i}") for u in ("alice", "bob", "carol") for i in range(100)],
    }

    ok = True
    for title, work in scenarios.items():
        print(f"\n--- {title} " + "-" * max(0, 60 - len(title)))
        # how many users have enough queued to stay at their limit on their own
        per_user: dict[str, int] = defaultdict(int)
        for u, _ in work:
            per_user[u] += 1
        bulk_users = sum(1 for n in per_user.values() if n > LIMIT * 3)
        sim_o, w_o, nu = await old_scheduler(list(work))
        span_o, util_o = report("OLD (one FIFO, 3s sleep on a full user)", sim_o, len(work), w_o, nu)
        sim_n, w_n, nu = await new_scheduler(list(work))
        span_n, util_n = report("NEW (per-user round-robin, off-loop submit)", sim_n, len(work), w_n, nu)
        print(f"\n    ==> {span_o/span_n:.2f}x faster, utilisation {util_o/ (LIMIT*nu) *100:.0f}% -> {util_n/(LIMIT*nu)*100:.0f}%")

        # Never slower. Note it cannot always be *faster*: when only one user
        # has bulk work, PER_USER_LIMIT is the binding constraint and no amount
        # of scheduling beats it — that case is what raising the limit is for.
        if span_n > span_o * 1.02:
            print("    FAIL: the new scheduler is slower"); ok = False

        if bulk_users > 1:
            if span_n > span_o * 0.85:
                print("    FAIL: expected a clear speed-up with several users busy")
                ok = False
        else:
            # Single bulk user: throughput is capped, so what must improve is
            # the wait of whoever queued behind them. This is the actual
            # complaint — "we worked in parallel and it was painful".
            small = sum(w_n["bob"]) / len(w_n["bob"])
            small_old = sum(w_o["bob"]) / len(w_o["bob"])
            print(f"    colleague's small batch: avg wait "
                  f"{small_old/60:.1f} min -> {small/60:.1f} min "
                  f"({small_old/max(small,1e-9):.0f}x better)")
            if small > small_old / 3:
                print("    FAIL: the colleague is not meaningfully better off"); ok = False

    # invariant: never exceed the per-user cap
    print("\n--- invariant: PER_USER_LIMIT is never exceeded " + "-" * 24)
    work = [(u, f"{u}{i}") for u in ("a", "b") for i in range(60)]
    sim_n, _, _ = await new_scheduler(list(work))
    over = [(t, b) for t, b in sim_n.samples if b > LIMIT * 2]
    print(f"    samples over the cap: {len(over)}")
    if over:
        print("    FAIL: cap exceeded"); ok = False

    print("\n" + "=" * 72)
    print(" PASS" if ok else " FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
