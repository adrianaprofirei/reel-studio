#!/usr/bin/env python3
"""Long reels, end to end, against a private copy of the app. Free.

Starts the real server (uvicorn, the code in app/) on a throwaway data
directory, beside a stand-in for the n8n captions workflow that "hears" the
beeps in each clip as words — the way Whisper hears speech — and calls back
exactly as n8n does. No OpenAI, no Google, no live data: run it with
--network none and nothing can leave the container even by mistake.

    docker run --rm --network none --cpus 1 -m 1g \
      -v "$PWD:/w" -v "$PWD/app:/app" -w /w \
      --entrypoint python captions-api:latest /w/test-longreel-pipeline.py

What it covers, in order: clips through the ordinary pipeline; refusals;
combine with the free editor and captions (beeps checked against the burned
file's captions); a re-cut without captions; the generate path with Gemini
unavailable (the free cut must take over and say so); a reel stopped while
Whisper listens, then retried; the server killed mid-assembly and mid-cut;
somebody else's reel; removing one from the list; and, in-process, the AI
editor with a canned Gemini answer that drops a clip.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

DATA = Path(tempfile.mkdtemp(prefix="lrstage-"))
FIXTURES = DATA / "fixtures"
FIXTURES.mkdir()
PORT, HOOK_PORT = 8080, 9911
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "stage-" + os.urandom(8).hex()
ENV = {**os.environ, "DATA_DIR": str(DATA), "CAPTIONS_TOKEN": TOKEN, "PUBLIC_BASE": "",
       "N8N_WEBHOOK_URL": f"http://127.0.0.1:{HOOK_PORT}/hook", "INTERNAL_BASE": BASE,
       "CAPTIONS_SECRET_KEY": base64.b64encode(os.urandom(32)).decode()}
os.environ.update({k: ENV[k] for k in ("DATA_DIR", "CAPTIONS_TOKEN", "PUBLIC_BASE",
                                       "N8N_WEBHOOK_URL", "INTERNAL_BASE",
                                       "CAPTIONS_SECRET_KEY")})

FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("   ok    " if cond else "   FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def say(s: str) -> None:
    print(f"\n{s}", flush=True)


# ------------------------------------------------------------------ fixtures
#
# (size, fps, volume, beeps). The beeps are the words. Clip 1 has a 2.2s pause
# and clip 3 a 3.0s one, both past the free editor's 0.55s; every clip starts
# and ends on silence, which is dead air to cut.

FIX = [
    ("720x1280", 24, 0.5, [(1.50, 1.90), (2.20, 2.70), (3.00, 3.40), (5.60, 6.10), (6.40, 6.90)]),
    ("1080x1920", 30, 0.9, [(0.80, 1.30), (1.60, 2.00), (2.30, 2.90), (3.20, 3.60)]),
    ("720x1280", 24, 0.25, [(2.00, 2.60), (2.90, 3.30), (3.60, 4.20), (4.50, 5.00), (8.00, 8.60)]),
]
N_BEEPS = sum(len(f[3]) for f in FIX)


def make_clip(path: Path, size: str, fps: int, vol: float, beeps, dur: float = 10.0) -> None:
    gate = "+".join(f"between(t,{a},{b})" for a, b in beeps)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={dur}",
         "-f", "lavfi", "-i",
         f"aevalsrc='{vol}*sin(2*PI*440*t)*({gate})':s=48000:c=stereo:d={dur}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-shortest", str(path)],
        check=True)


def sound_spans(path: Path, duration: float) -> list[tuple[float, float]]:
    """Where there is sound, from silencedetect: what the stand-in 'hears'."""
    err = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
         "silencedetect=noise=-30dB:d=0.1", "-f", "null", "-"],
        capture_output=True, text=True).stderr
    marks = sorted([(float(x), 0) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
                   + [(float(x), 1) for x in re.findall(r"silence_end: ([\d.]+)", err)])
    spans, since = [], 0.0
    for t, is_end in marks:
        if is_end:
            since = t
        else:
            if since is not None and t - since > 0.08:
                spans.append((max(0.0, since), t))
            since = None
    if since is not None and duration - since > 0.08:
        spans.append((since, duration))
    return spans


def hear(path: Path, duration: float) -> list[dict]:
    return [{"word": f"w{i}", "start": round(a, 3), "end": round(b, 3)}
            for i, (a, b) in enumerate(sound_spans(path, duration))]


def ass_for(words: list[dict], width: int, height: int) -> str:
    def ts(t: float) -> str:
        t = max(0.0, t)
        return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"
    events = "\n".join(
        f"Dialogue: 0,{ts(w['start'])},{ts(w['end'])},Default,,0,0,0,,"
        f"{w.get('text') or w.get('word')}" for w in words)
    return (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
        "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        f"Style: Default,Montserrat,{height // 20},&H00FFFFFF,&H000000FF,&H00000000,"
        f"&H64000000,-1,0,0,0,100,100,0,0,1,3,0,2,40,40,{height // 6},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        f"Effect, Text\n{events}\n")


# -------------------------------------------------- the stand-in workflow

HOOK_LOG: list[dict] = []
HOLD = threading.Event()          # cleared = first passes wait before answering
HOLD.set()


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        good = self.headers.get("x-captions-token") == TOKEN
        self.send_response(200 if good else 401)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")
        if good:
            body = json.loads(raw or b"{}")
            HOOK_LOG.append(body)
            threading.Thread(target=answer, args=(body,), daemon=True).start()

    def log_message(self, *args):  # noqa: D401
        pass


def _retrying(fn):
    """The app may be restarting under us; n8n retries its HTTP nodes too."""
    for _ in range(90):
        try:
            return fn()
        except httpx.TransportError:
            time.sleep(1)
    raise RuntimeError("the app never came back")


def answer(body: dict) -> None:
    h = {"X-Captions-Token": TOKEN}
    try:
        with httpx.Client(timeout=60) as c:
            words = body.get("words")
            if not words:
                HOLD.wait()
                r = _retrying(lambda: c.get(body["audio_url"], headers=h))
                if r.status_code != 200:
                    body["_audio_status"] = r.status_code
                    return
                mp3 = DATA / f"heard-{body['job_id']}-{time.time_ns()}.mp3"
                mp3.write_bytes(r.content)
                words = hear(mp3, float(body["duration"]))
                mp3.unlink()
            payload = {"ass": ass_for(words, body["width"], body["height"]),
                       "words": words, "language": "english", "caption_count": len(words)}
            r = _retrying(lambda: c.post(body["burn_url"], headers=h, json=payload))
            body["_burn_status"] = r.status_code
    except Exception as exc:  # noqa: BLE001
        body["_error"] = repr(exc)
        print("   stand-in n8n:", repr(exc), flush=True)


# ------------------------------------------------------------ the server

SERVER: subprocess.Popen | None = None


def start_server() -> None:
    global SERVER
    log = open(DATA / "server.log", "ab")
    # Its own process group, so a kill takes its ffmpeg children with it — as
    # a container restart does. An orphan would write into the next attempt.
    SERVER = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--workers", "1"],
        cwd="/app", env=ENV, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(150):
        try:
            if httpx.get(BASE + "/healthz", timeout=2).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise SystemExit("server did not start:\n" + (DATA / "server.log").read_text()[-3000:])


def kill_server() -> None:
    try:
        os.killpg(SERVER.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    SERVER.wait()


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DATA / "jobs.db", timeout=15)
    con.row_factory = sqlite3.Row
    return con


def account(email: str) -> tuple[httpx.Client, str, str]:
    pw = "stage-pw-" + os.urandom(6).hex()
    subprocess.run([sys.executable, "manage.py", "create-user", email, pw, "Stage"],
                   cwd="/app", env=ENV, check=True, capture_output=True)
    c = httpx.Client(base_url=BASE, timeout=60)
    c.post("/api/login", data={"email": email, "password": pw}).raise_for_status()
    ws = c.post("/api/workspaces", json={"name": "Long reels"}).json()["id"]
    uid = db().execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]
    return c, ws, uid


def wait_job(c: httpx.Client, jid: str, timeout: float = 240) -> dict:
    end = time.time() + timeout
    while True:
        j = c.get(f"/api/jobs/{jid}").json()
        if j["status"] in ("done", "failed") or time.time() > end:
            return j
        time.sleep(0.5)


def wait_reel(c: httpx.Client, lr: str, until=("done", "failed", "cancelled", "needs_attention"),
              timeout: float = 400, seen: list | None = None, every: float = 0.25) -> dict:
    end = time.time() + timeout
    while True:
        try:
            r = c.get(f"/api/longreels/{lr}").json()
        except httpx.TransportError:
            time.sleep(0.5)
            continue
        if seen is not None and (not seen or seen[-1] != r["status"]):
            seen.append(r["status"])
        if r["status"] in until or time.time() > end:
            return r
        time.sleep(every)


def onset_error(path: Path, duration: float, words: list[dict]) -> float:
    starts = [a for a, _ in sound_spans(path, duration)]
    return max(min(abs(s - w["start"]) for s in starts) for w in words)


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,channels:format=duration",
         "-of", "json", str(path)], capture_output=True, text=True).stdout
    return json.loads(out)


# ------------------------------------------------------------------ tests


def main() -> None:
    hook = ThreadingHTTPServer(("127.0.0.1", HOOK_PORT), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    start_server()

    say("1. three clips through the ordinary pipeline")
    paths = []
    for i, (size, fps, vol, beeps) in enumerate(FIX):
        p = FIXTURES / f"clip{i + 1}.mp4"
        make_clip(p, size, fps, vol, beeps)
        paths.append(p)
    c, ws, uid = account("stage-a@example.com")
    ids = []
    for p in paths:
        r = c.post("/api/jobs", data={"workspace_id": ws},
                   files=[("files", (p.name, p.read_bytes(), "video/mp4"))])
        ids.append(r.json()["accepted"][0]["job_id"])
    jobs = [wait_job(c, j) for j in ids]
    check(all(j["status"] == "done" for j in jobs),
          "uploads captioned through the stand-in workflow (and the shared encode lock)")

    d = c.get("/api/longreels/clips", params={"ids": ",".join(ids)}).json()["clips"]
    check([x["id"] for x in d] == ids and all(x["has_source"] for x in d),
          "the combine dialog sees all three, in order, sources on disk")

    say("2. refusals")
    r = c.post("/api/longreels", json={"workspace_id": ws, "mode": "combine", "job_ids": ids[:1]})
    check(r.status_code == 400, f"one clip is not a long reel ({r.status_code})")
    r = c.post("/api/longreels", json={"workspace_id": ws, "mode": "combine", "job_ids": ids,
                                       "editor": "gemini"})
    check(r.status_code == 400 and "Google" in r.text,
          f"the AI editor needs a linked Google account ({r.status_code})")
    r = c.post("/api/longreels", json={"workspace_id": ws, "mode": "generate",
                                       "segments": ["a", "b"], "photo_id": "x"})
    check(r.status_code == 400 and "Google" in r.text, "generating needs one too")
    r = c.post("/api/longreels", json={"workspace_id": ws, "mode": "combine",
                                       "job_ids": ids + ["0123456789abcdef"]})
    check(r.status_code == 404, f"an unknown clip is refused ({r.status_code})")
    script = ("First sentence here. Second one, a little longer than the first! "
              "Third? « Fourth, quoted. » And a fifth…")
    r = c.post("/api/longreels/split", json={"text": script, "max_chars": 40}).json()
    check(len(r["segments"]) >= 3 and all(len(x) <= 40 for x in r["segments"])
          and " ".join(r["segments"]) == script,
          f"split packs whole sentences into ≤ 40 characters, losing nothing: {r['segments']}")

    say("3. combine — free editor, zoom, captions")
    seen: list[str] = []
    r = c.post("/api/longreels", json={
        "workspace_id": ws, "mode": "combine", "job_ids": ids, "editor": "rules",
        "options": {"zoom": True, "shorten_pauses": True, "captions": True},
        "title": "Stage test"})
    check(r.status_code == 200, f"accepted ({r.status_code} {r.text[:120]})")
    lr = r.json()["id"]
    reel = wait_reel(c, lr, seen=seen)
    check(reel["status"] == "done", f"done, via {' → '.join(seen)}")
    steps = [s for s in ("assembling", "transcribing", "editing", "captioning", "done") if s in seen]
    at = [seen.index(s) for s in steps]
    check(at == sorted(at) and len(steps) >= 4, "the steps came in order")
    job = c.get(f"/api/jobs/{reel['job_id']}").json()
    check(job["status"] == "done" and job["longreel_id"] == lr, "its clip is a finished clip")
    check(job["filename"] == "Long reel - Stage test.mp4", f"named from the title: {job['filename']}")
    check((job["width"], job["height"]) == (720, 1280), "720×1280 although clip 2 was 1080×1920")
    row = db().execute("SELECT edl, timeline, notes FROM longreels WHERE id = ?", (lr,)).fetchone()
    edl = json.loads(row["edl"])
    kept = sum(p["end"] - p["start"] for p in edl)
    check(abs(job["duration"] - kept) < 0.1,
          f"{job['duration']:.2f}s long = the cut's {kept:.2f}s")
    # Kept, by hand: 1.38–7.10 less a 2.2s pause cut to ~0.27, 0.68–3.80, and
    # 1.88–8.80 less a 3.0s pause cut to ~0.27 — about 11s.
    check(9.5 < job["duration"] < 13, f"30s of clips became {job['duration']:.1f}s")
    check(any(p.get("zoom") for p in edl) and not all(p.get("zoom") for p in edl),
          "zoom alternates across the cuts")
    passes = [b for b in HOOK_LOG if b["job_id"] == reel["job_id"]]
    check(len(passes) == 2 and not passes[0].get("words") and passes[1].get("words"),
          "one listening pass, then one captioning pass that skips Whisper")
    words2 = passes[1]["words"] if len(passes) > 1 else []
    check(len(words2) == N_BEEPS, f"all {N_BEEPS} beeps survived as words ({len(words2)})")
    check(all(0 <= w["start"] < w["end"] <= job["duration"] + 0.05 for w in words2)
          and words2 == sorted(words2, key=lambda w: w["start"]),
          "the words are in order and inside the reel")
    out = Path(db().execute("SELECT out_path FROM jobs WHERE id = ?",
                            (reel["job_id"],)).fetchone()["out_path"])
    check(out.exists(), "the captioned file exists")
    if out.exists() and words2:
        err = onset_error(out, job["duration"], words2)
        check(err < 0.07, f"every caption starts on its beep in the final file "
                          f"(worst {err * 1000:.0f} ms)")
        pr = ffprobe(out)
        kinds = {s["codec_type"]: s for s in pr["streams"]}
        check(kinds.get("audio", {}).get("codec_name") == "aac", "AAC audio")
    check(not (DATA / "work" / f"lr-{lr}").exists(), "working files cleaned up")
    check(reel["notes"] and "s of clips became" in reel["notes"][0],
          f"the editor says what it did: {reel['notes'][:1]}")

    say("4. re-cut: no zoom, keep the pauses, no captions")
    r = c.post(f"/api/longreels/{lr}/reassemble",
               json={"editor": "rules",
                     "options": {"zoom": False, "shorten_pauses": False, "captions": False}})
    lr2 = r.json()["id"]
    reel2 = wait_reel(c, lr2)
    check(reel2["status"] == "done" and reel2["source_id"] == lr, "a second cut, linked to the first")
    job2 = c.get(f"/api/jobs/{reel2['job_id']}").json()
    check(job2["status"] == "done" and job2["has_words"],
          "uncaptioned, but its words are kept for the caption editor")
    check(job2["duration"] > job["duration"] + 3,
          f"longer with the pauses kept ({job2['duration']:.1f}s vs {job['duration']:.1f}s)")
    check(len([b for b in HOOK_LOG if b["job_id"] == reel2["job_id"]]) == 1,
          "no captioning pass when captions are off")
    check(c.get(f"/api/jobs/{reel['job_id']}").json()["status"] == "done", "the first cut is untouched")

    say("5. the generate path, with the AI editor unavailable")
    now = time.time()
    lr3 = os.urandom(8).hex()
    lines = ["First line of the script.", "Second line.", "Third and last line."]
    con = db()
    con.execute(
        "INSERT INTO longreels (id, workspace_id, user_id, title, kind, parts, editor, options, "
        "status, est_cost_usd, created_at, updated_at) VALUES (?,?,?,?, 'generate', ?, 'gemini', "
        "?, 'waiting', 3.03, ?, ?)",
        (lr3, ws, uid, "Generated", json.dumps([{"id": j, "text": t} for j, t in zip(ids, lines)]),
         json.dumps({"zoom": True, "shorten_pauses": True, "captions": True}), now, now))
    con.executemany(
        "INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id, prompt_text, "
        "status, created_at, updated_at) VALUES (?,?,?,?, 'gemini-omni-flash-preview', ?, "
        "'done', ?, ?)", [(j, lr3, ws, uid, t, now, now) for j, t in zip(ids, lines)])
    con.commit()
    reel3 = wait_reel(c, lr3, timeout=240)
    check(reel3["status"] == "done", "queued by the reconcile loop once every clip was in, then made")
    check(reel3.get("progress", {}).get("done") == 3, f"progress counts the clips: {reel3.get('progress')}")
    check(any("Gemini could not edit" in n for n in reel3["notes"]),
          "Gemini failing falls back to the free cut, and says so")
    tl = json.loads(db().execute("SELECT timeline FROM longreels WHERE id = ?",
                                 (lr3,)).fetchone()["timeline"])
    check([t["text"] for t in tl] == lines, "each clip's script line travelled with it")
    b = c.get("/api/batches", params={"workspace_id": ws}).json()
    check(b.get("total") == 0, "a long reel's clips are not listed as a batch")

    say("5b. a clip that failed to generate")
    lr6, bad = os.urandom(8).hex(), os.urandom(8).hex()
    con = db()
    con.execute(
        "INSERT INTO longreels (id, workspace_id, user_id, title, kind, parts, editor, options, "
        "status, est_cost_usd, created_at, updated_at) VALUES (?,?,?, 'Half', 'generate', ?, "
        "'rules', '{}', 'waiting', 2, ?, ?)",
        (lr6, ws, uid, json.dumps([{"id": ids[0], "text": "a"}, {"id": bad, "text": "b"}]),
         now, now))
    con.execute(
        "INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id, prompt_text, "
        "status, error, created_at, updated_at) VALUES (?,?,?,?, 'gemini-omni-flash-preview', "
        "'b', 'failed', 'blocked by a filter', ?, ?)", (bad, lr6, ws, uid, now, now))
    con.commit()
    r6 = wait_reel(c, lr6, until=("needs_attention", "done", "failed"), timeout=60)
    check(r6["status"] == "needs_attention" and "1 of 2" in (r6["error"] or ""),
          f"waits for a person: {r6['status']} — {r6['error']}")
    r = c.post(f"/api/longreels/{lr6}/retry")
    check(r.status_code == 200 and r.json().get("retrying_clips") == [bad],
          f"retry sends the failed clip again ({r.status_code} {r.text[:100]})")
    check(c.get(f"/api/longreels/{lr6}").json()["status"] in ("waiting", "needs_attention"),
          "and the reel waits for it")
    r = c.post(f"/api/longreels/{lr6}/cancel")
    check(r.status_code == 200 and c.get(f"/api/longreels/{lr6}").json()["status"] == "cancelled",
          "cancel stops it")
    check(c.delete(f"/api/longreels/{lr6}").status_code == 200, "and it can be removed")

    say("6. stopped while Whisper listens, then tried again")
    HOLD.clear()
    lr4 = c.post("/api/longreels", json={"workspace_id": ws, "mode": "combine",
                                         "job_ids": ids[:2], "editor": "rules"}).json()["id"]
    r4 = wait_reel(c, lr4, until=("transcribing", "failed"), timeout=120)
    check(r4["status"] == "transcribing", "reached the listening step")
    first = None
    for _ in range(120):          # the hand-off follows a moment after the status
        first = next((b for b in HOOK_LOG if b["job_id"] == r4["job_id"]), None)
        if first:
            break
        time.sleep(0.25)
    check(first is not None, "and handed the run to the workflow")
    first = first or {}
    check(c.post(f"/api/longreels/{lr4}/cancel").status_code == 200, "cancel accepted")
    HOLD.set()
    time.sleep(4)
    check(first.get("_burn_status") in (409, 410) or first.get("_audio_status") in (404, 410),
          f"the late callback is refused, not burned onto the draft "
          f"(burn {first.get('_burn_status')}, audio {first.get('_audio_status')})")
    r4 = c.get(f"/api/longreels/{lr4}").json()
    j4 = c.get(f"/api/jobs/{r4['job_id']}").json()
    check(r4["status"] == "cancelled" and j4["status"] == "failed", "reel cancelled, its clip failed")
    check(not (DATA / "work" / f"lr-{lr4}").exists(), "and its working copy is gone")
    r = c.post(f"/api/longreels/{lr4}/retry")
    check(r.status_code == 200, f"retry accepted ({r.status_code})")
    r4 = wait_reel(c, lr4)
    check(r4["status"] == "done", "the retried reel finishes")
    n_jobs = db().execute("SELECT COUNT(*) n FROM jobs WHERE longreel_id = ?", (lr4,)).fetchone()["n"]
    check(n_jobs == 1, f"one clip for it, not two ({n_jobs})")

    say("7. the server killed mid-assembly, and mid-cut")
    for step in ("assembling", "editing"):
        lr5 = c.post("/api/longreels", json={"workspace_id": ws, "mode": "combine",
                                             "job_ids": ids, "editor": "rules"}).json()["id"]
        r5 = wait_reel(c, lr5, until=(step, "done", "failed"), timeout=200, every=0.05)
        caught = r5["status"] == step
        kill_server()
        start_server()
        r5 = wait_reel(c, lr5)
        n_jobs = db().execute("SELECT COUNT(*) n FROM jobs WHERE longreel_id = ?",
                              (lr5,)).fetchone()["n"]
        check(caught and r5["status"] == "done" and n_jobs == 1,
              f"killed while {step}: finished after the restart, one clip "
              f"(caught={caught}, {r5['status']}, {n_jobs} clip(s))")

    say("8. somebody else's")
    c2, ws2, _ = account("stage-b@example.com")
    check(c2.get(f"/api/longreels/{lr}").status_code == 404, "cannot read it")
    for verb, path in (("post", "retry"), ("post", "reassemble"), ("post", "cancel")):
        r = getattr(c2, verb)(f"/api/longreels/{lr}/{path}", json={})
        check(r.status_code == 404, f"cannot {path} it ({r.status_code})")
    check(c2.delete(f"/api/longreels/{lr}").status_code == 404, "cannot delete it")
    r = c2.post("/api/longreels", json={"workspace_id": ws2, "mode": "combine", "job_ids": ids})
    check(r.status_code == 404, f"cannot combine another person's clips ({r.status_code})")
    r = c2.post("/api/longreels", json={"workspace_id": ws, "mode": "combine", "job_ids": ids})
    check(r.status_code in (403, 404), f"nor in their workspace ({r.status_code})")
    check(c2.get("/api/longreels", params={"workspace_id": ws}).status_code in (403, 404),
          "nor list their reels")
    check(c2.get("/api/longreels/clips", params={"ids": ",".join(ids)}).json()["clips"] == [],
          "nor describe their clips")
    check(c.get(f"/api/longreels/{lr}").json()["status"] == "done", "and it is still there for them")

    say("9. removed from the list")
    check(c.delete(f"/api/longreels/{lr2}").status_code == 200, "removed")
    check(c.get(f"/api/jobs/{reel2['job_id']}").json()["status"] == "done", "its clip stays in Clips")
    listed = [x["id"] for x in c.get("/api/longreels", params={"workspace_id": ws}).json()["longreels"]]
    check(lr2 not in listed and lr in listed, "gone from the list, the others still there")

    say("10. the AI editor, with a canned Gemini answer that drops clip 2")
    asyncio.run(ai_editor(ws, uid, ids))

    hook.shutdown()
    kill_server()
    print()
    if FAILS:
        print(f"{len(FAILS)} CHECK(S) FAILED")
        print("--- server log tail ---")
        print((DATA / "server.log").read_text()[-4000:])
        sys.exit(1)
    print("ALL PIPELINE CHECKS PASSED")


async def ai_editor(ws: str, uid: str, ids: list[str]) -> None:
    """In-process: the real _assemble and _edit, with Gemini's answer canned.
    The server keeps running beside it on the same database."""
    sys.path.insert(0, "/app")
    import db as store
    import editor_ai
    import gcloud
    import generate
    import longreel
    import main as app_main

    store.init()
    sent: list[dict] = []

    async def nothing(*_a, **_k):
        return None

    async def to_n8n(payload):
        sent.append(payload)
        return None

    longreel.wire(set_job=app_main._set, raw_job=app_main._raw_job, prepare=nothing,
                  to_n8n=to_n8n, poster_only=nothing, clean_words=app_main._clean_words,
                  drop_files=app_main._drop_files, in_dir=app_main.IN_DIR,
                  work_dir=app_main.WORK_DIR, data_dir=app_main.DATA_DIR,
                  internal_base=BASE, retention_hours=72)
    lines = ["Line one.", "Line two.", "Line three."]
    lr_id = longreel.create(user_id=uid, workspace_id=ws, kind="combine",
                            parts=[{"id": j, "text": t} for j, t in zip(ids, lines)],
                            editor="gemini", options={"zoom": False, "captions": False},
                            title="AI cut", status="queued")
    await longreel._assemble(longreel.get(lr_id))
    row = longreel.get(lr_id)
    job = app_main._raw_job(row["job_id"])
    proxy = Path(job["src_path"])
    total = sum(t["dur"] for t in json.loads(row["timeline"]))
    words = hear(proxy, total)
    check(len(words) == N_BEEPS, f"the proxy carries every beep ({len(words)})")
    # What /burn stores, normalised exactly as it does on a first pass.
    app_main._set(job["id"], status="editing", words=json.dumps(app_main._clean_words(words)))
    longreel._set(lr_id, status="editing")

    asked: dict = {}

    async def fake_generate_json(cred, *, model, body, location=None, timeout=300.0):
        asked.update(model=model, location=location, body=body)
        tl = json.loads(longreel.get(lr_id)["timeline"])
        keep = [{"start": t["offset"], "end": t["offset"] + t["dur"]} for t in tl if t["i"] != 1]
        return ({"keep": keep,
                 "dropped_clips": [{"clip": 2, "reason": "the voice is a different person's"}],
                 "flags": [{"clip": 3, "issue": "glitch", "detail": "a flicker at the start"}],
                 "summary": "Kept clips 1 and 3 whole."},
                {"promptTokenCount": 30000, "candidatesTokenCount": 500,
                 "thoughtsTokenCount": 2000,
                 "promptTokensDetails": [{"modality": "VIDEO", "tokenCount": 26000},
                                         {"modality": "AUDIO", "tokenCount": 2000},
                                         {"modality": "TEXT", "tokenCount": 2000}]})

    gcloud.generate_json = fake_generate_json
    generate.credentials_for = lambda _uid: gcloud.Credentials(
        key_json="{}", project_id="p", location="us-central1", bucket="", client_email="x")

    await longreel._edit(longreel.get(lr_id))
    row = longreel.get(lr_id)
    job = app_main._raw_job(row["job_id"])
    check(row["status"] == "done" and job["status"] == "done", "the AI cut finished")
    check(asked.get("model") == editor_ai.MODEL and asked.get("location") == "global",
          f"asked {asked.get('model')} at {asked.get('location')}")
    body = asked.get("body") or {}
    parts = body.get("contents", [{}])[0].get("parts", [])
    video = next((p["inlineData"] for p in parts if "inlineData" in p), None)
    prompt = next((p["text"] for p in parts if "text" in p), "")
    check(video is not None and video["mimeType"] == "video/mp4", "the reel went inline as mp4")
    if video:
        f = DATA / "sent-to-gemini.mp4"
        f.write_bytes(base64.b64decode(video["data"]))
        pr = ffprobe(f)
        v = next(s for s in pr["streams"] if s["codec_type"] == "video")
        a = next(s for s in pr["streams"] if s["codec_type"] == "audio")
        check((v["width"], v["height"]) == (360, 640) and a["channels"] == 1
              and abs(float(pr["format"]["duration"]) - total) < 0.2,
              f"a 360×640 mono proxy of the whole run ({f.stat().st_size // 1024} KB)")
    check(all(x in prompt for x in lines) and " w0" in prompt and "keep " in prompt,
          "the prompt carries each clip's line, the words heard and the draft cut")
    gc = body.get("generationConfig", {})
    check(gc.get("responseMimeType") == "application/json" and "responseSchema" in gc
          and gc.get("thinkingConfig", {}).get("thinkingLevel"), "JSON out, by schema, with thinking")
    notes = json.loads(row["notes"] or "[]")
    check(any(n.startswith("Dropped clip 2") for n in notes)
          and any(n.startswith("Clip 3 — glitch") for n in notes)
          and "Edited by Gemini." in notes, f"its notes reach the person: {notes}")
    check(abs((row["ai_cost_usd"] or 0) - 0.0235) < 1e-6, f"cost from usage: ${row['ai_cost_usd']}")
    check(abs(job["duration"] - 20.0) < 0.1, f"clip 2 left out: {job['duration']:.2f}s")
    final = Path(job["out_path"])
    first_len = json.loads(row["timeline"])[0]["dur"]
    expected = ([{"start": a} for (a, _b) in FIX[0][3]]
                + [{"start": first_len + a} for (a, _b) in FIX[2][3]])
    err = onset_error(final, job["duration"], expected)
    check(err < 0.07, f"clips 1 and 3 play exactly where they should (worst {err * 1000:.0f} ms)")
    check(not sent, "no captioning pass with captions off")


if __name__ == "__main__":
    try:
        main()
    finally:
        if SERVER and SERVER.poll() is None:
            SERVER.kill()
