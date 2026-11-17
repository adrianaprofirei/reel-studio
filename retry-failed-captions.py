"""Re-run the captions step for clips that failed it, without regenerating them.

Why this exists: when the transcription call is refused for a while, every
clip in that window lands as `failed` although its video is fine on disk. The
usual cause is an OpenAI account with no credit left: Whisper answers 429
("You have no credits remaining") and n8n words every 429 as "The service is
receiving too many requests from you". A failed clip has no Download button and
no retry in the UI, and regenerating it would pay Google again for a video that
already exists. This hands the existing mp4/mp3 back to the workflow, with the
same payload _prepare() in app/main.py sends after an upload.

Run it inside the container, which has the DB, the token and httpx:

    docker exec -i captions-api python3 - < retry-failed-captions.py
    docker exec -i captions-api python3 - --apply < retry-failed-captions.py

Without --apply it only lists what it would do and opens the DB read-only.
With --apply it sends ONE clip first and waits until that one is transcribed.
If it fails again (still no credit, or anything else), nothing more is sent, so
it is safe to run before you are sure the top-up has gone through.

Options: --match TEXT (default "too many requests"), --workspace ID,
--limit N, --pace SECONDS between sends (default 1), --wait SECONDS for the
first clip (default 240). Ctrl-C while it follows progress is harmless: what
was sent keeps going on the server.
"""
import argparse
import collections
import datetime as dt
import os
import sqlite3
import sys
import time
from pathlib import Path

DB = "/data/jobs.db"
WHISPER_USD_PER_MIN = 0.006
BUSY = ("queued", "transcribing", "queued_render", "rendering")

ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true")
ap.add_argument("--match", default="too many requests")
ap.add_argument("--workspace")
ap.add_argument("--limit", type=int)
ap.add_argument("--pace", type=float, default=1.0)
ap.add_argument("--wait", type=int, default=240)
args = ap.parse_args()

def when(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%m-%d %H:%M UTC")


conn = sqlite3.connect(f"file:{DB}" + ("" if args.apply else "?mode=ro"),
                       uri=True, timeout=30)
conn.row_factory = sqlite3.Row

sql = ("SELECT j.*, w.name AS ws_name, u.email AS owner FROM jobs j "
       "LEFT JOIN workspaces w ON w.id = j.workspace_id "
       "LEFT JOIN users u ON u.id = j.user_id "
       "WHERE j.status = 'failed' AND j.error LIKE ?")
params: list = [f"%{args.match}%"]
if args.workspace:
    sql += " AND j.workspace_id = ?"
    params.append(args.workspace)
rows = conn.execute(sql + " ORDER BY j.created_at", params).fetchall()


def on_disk(p) -> bool:
    return bool(p) and Path(p).exists()


ok = [r for r in rows if on_disk(r["src_path"]) and on_disk(r["audio_path"])]
gone = len(rows) - len(ok)
if args.limit is not None:
    ok = ok[:args.limit]

print(f"failed with '{args.match}': {len(rows)}   retryable: {len(ok)}   files already gone: {gone}")
per = collections.Counter(
    (dt.datetime.fromtimestamp(r["created_at"], dt.timezone.utc).date().isoformat(),
     r["ws_name"], r["owner"]) for r in ok)
for (day, ws, owner), n in sorted(per.items()):
    print(f"  {day}  workspace '{ws}' ({owner}): {n}")
if ok:
    secs = sum(r["duration"] or 0 for r in ok)
    retention = float(os.environ.get("RETENTION_HOURS", "72")) * 3600
    print(f"audio: {secs / 60:.1f} min -> Whisper about ${secs / 60 * WHISPER_USD_PER_MIN:.2f}")
    print(f"the oldest is deleted at {when(ok[0]['created_at'] + retention)}; "
          "download before then")
if not args.apply:
    print("\ndry run, nothing sent. Add --apply to do it.")
    sys.exit(0)
if not ok:
    sys.exit(0)

import httpx  # noqa: E402 — only needed past this point

URL = os.environ.get("N8N_WEBHOOK_URL", "")
TOKEN = os.environ.get("CAPTIONS_TOKEN", "")
BASE = os.environ.get("INTERNAL_BASE", "http://captions-api:8080").rstrip("/")
if not URL or not TOKEN:
    sys.exit("N8N_WEBHOOK_URL / CAPTIONS_TOKEN are not set: run this inside captions-api")


def send(r) -> str | None:
    """Same payload _prepare() sends. Returns None, or why it was not sent."""
    cur = conn.execute("UPDATE jobs SET status='queued', error=NULL, updated_at=? "
                       "WHERE id=? AND status='failed'", (time.time(), r["id"]))
    conn.commit()
    if cur.rowcount != 1:
        return "changed or removed since it was listed, skipped"
    payload = {"job_id": r["id"], "filename": r["filename"],
               "width": r["width"], "height": r["height"], "duration": r["duration"],
               "audio_url": f"{BASE}/api/jobs/{r['id']}/audio",
               "burn_url": f"{BASE}/api/jobs/{r['id']}/burn",
               "fail_url": f"{BASE}/api/jobs/{r['id']}/fail"}
    try:
        resp = httpx.post(URL, json=payload, headers={"X-Captions-Token": TOKEN}, timeout=30)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        # Put the row back as it was, so a dead n8n does not hide the old reason.
        conn.execute("UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?",
                     (r["error"], time.time(), r["id"]))
        conn.commit()
        return f"n8n refused it: {exc}"
    return None


def state(job_id: str) -> tuple[str, str | None]:
    row = conn.execute("SELECT status, error FROM jobs WHERE id=?", (job_id,)).fetchone()
    return (row["status"], row["error"]) if row else ("removed", None)


first = ok[0]
print(f"\nfirst clip {first['id']} ...", flush=True)
why = send(first)
if why:
    sys.exit(f"  not sent: {why}")
deadline = time.time() + args.wait
while True:
    st, err = state(first["id"])
    if st in ("queued_render", "rendering", "done"):
        print(f"  transcribed ({st}), captions work again", flush=True)
        break
    if st in ("failed", "removed") or time.time() > deadline:
        print(f"  {st}: {err or f'no answer within {args.wait}s'}")
        sys.exit("stopped after the first clip; nothing else was sent")
    time.sleep(3)

sent, skipped = [first["id"]], 0
for r in ok[1:]:
    time.sleep(args.pace)
    why = send(r)
    if why:
        skipped += 1
        print(f"  {r['id']}: {why}")
    else:
        sent.append(r["id"])
    if len(sent) % 25 == 0:
        print(f"  {len(sent)}/{len(ok)} sent", flush=True)
print(f"\nsent {len(sent)}, skipped {skipped}. They render one at a time:", flush=True)

try:
    while True:
        counts = collections.Counter(state(j)[0] for j in sent)
        print("  " + "  ".join(f"{k} {v}" for k, v in sorted(counts.items())), flush=True)
        if not any(counts[b] for b in BUSY):
            break
        time.sleep(30)
except KeyboardInterrupt:
    print("\nstopped following; the clips keep rendering on the server")
    sys.exit(0)

failed = [(j, state(j)[1]) for j in sent if state(j)[0] == "failed"]
for j, err in failed[:10]:
    print(f"  failed again {j}: {(err or '')[:200]}")
