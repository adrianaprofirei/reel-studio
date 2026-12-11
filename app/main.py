"""captions-api — multi-user reel captioning.

Flow (unchanged):
    browser  --POST /api/jobs-->  here  --webhook-->  n8n
    n8n  --GET  /api/jobs/{id}/audio-->  here     (small mp3, ~80 KB for 10s)
    n8n  --POST /api/jobs/{id}/burn -->  here     (ASS text; returns 202 at once)
    here     renders from its own queue, one clip at a time

Video never passes through n8n. Renders are decoupled from the n8n execution,
so a workflow run finishes in seconds no matter how deep the queue is.

Access: every browser route resolves through db.visible_workspace_ids. The three
n8n callbacks use the service token and can reach a job by id — they have to,
they are told the id — but they can only move a clip through the pipeline, never
list or read anybody's library.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import time
import unicodedata
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import httpx
from fastapi import (
    Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile,
)
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response,
    StreamingResponse,
)
from starlette.background import BackgroundTask

import auth
import batches
import caption_styles
import db as store
import gcloud
import generate
import images
import library
import longreel
import media
import prompts
import secretbox

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
IN_DIR, OUT_DIR, WORK_DIR = DATA_DIR / "in", DATA_DIR / "out", DATA_DIR / "work"
# Library photos are meant to persist, so they live outside the directories the
# 72h retention sweep touches.
LIBRARY_DIR = DATA_DIR / "library"
STATIC_DIR = Path(__file__).parent / "static"

TOKEN = os.environ.get("CAPTIONS_TOKEN", "")
N8N_WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
INTERNAL_BASE = os.environ.get("INTERNAL_BASE", "http://captions-api:8080").rstrip("/")
RETENTION_HOURS = float(os.environ.get("RETENTION_HOURS", "72"))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024

ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
MAX_IMAGE_BYTES = int(os.environ.get("MAX_IMAGE_MB", "20")) * 1024 * 1024
JOB_ID_RE = re.compile(r"\A[0-9a-f]{16}\Z")
BUSY = ("uploading", "preparing", "queued", "transcribing", "queued_render", "rendering",
        "combining", "editing")

RENDER_QUEUE: asyncio.Queue[str]

# One zip at a time. A 155-clip zip is ~540 MB of temp file and, measured on
# this box, walks the container's page cache from 118 MB to its 900 MB cap.
# Two people clicking at once — or one person clicking twice because the build
# gives no feedback — would double both. Renders are already serialised for the
# same reason; this is the same bargain.
ZIP_LOCK: asyncio.Lock

# One thumbnail at a time for clips that skip captioning. Each is a single
# decoded frame, but a batch lands four clips at once and the boot backfill
# walks every clip still on disk — serialising keeps both off the render's CPU.
POSTER_LOCK: asyncio.Lock


# ------------------------------------------------------------------- job helpers


def _set(job_id: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    store.db().execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))
    store.db().commit()


def _raw_job(job_id: str) -> sqlite3.Row | None:
    """No access check — for the pipeline only, never for a browser route."""
    if not JOB_ID_RE.match(job_id):
        return None
    return store.db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def _job_json(row: sqlite3.Row, names: dict[str, str] | None = None) -> dict[str, Any]:
    # `words` is deliberately not in here. It is about 1 KB per clip, and a page
    # of 24 would put 25 KB of transcript into a list nothing reads it from —
    # the editor fetches it per clip from /transcript instead.
    d = {k: row[k] for k in row.keys() if not k.endswith("_path") and k != "words"}
    d["has_poster"] = bool(row["poster_path"])
    d["has_words"] = bool(row["words"])
    if names is not None:
        d["uploader"] = names.get(row["user_id"] or "", "")
    return d


def _drop_files(row: sqlite3.Row) -> None:
    for key in ("src_path", "audio_path", "out_path", "poster_path"):
        if row[key]:
            Path(row[key]).unlink(missing_ok=True)
    (WORK_DIR / f"{row['id']}.ass").unlink(missing_ok=True)


# A reel is ~25 words. This is not a limit anybody editing captions will meet;
# it is there so a scripted caller cannot hand ffmpeg a million-line ASS file.
MAX_WORDS = 2000


def _clean_words(raw: Any) -> list[dict[str, Any]]:
    """Normalise a word array to exactly [{text,start,end}], or raise ValueError.

    Two callers: the workflow, handing back what it just rendered, and the
    caption editor, handing back what somebody typed. Both end up inside an ASS
    file that ffmpeg burns, so neither is trusted. ASS metacharacters are the
    generator's problem — it escapes them — and shape is this function's.
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError("send at least one word")
    if len(raw) > MAX_WORDS:
        raise ValueError(f"{len(raw)} words is past the {MAX_WORDS} this takes")

    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("every word must be an object with text, start and end")
        text = str(item.get("text") or item.get("word") or "").strip()
        if not text:
            continue          # an emptied word is how the editor deletes one
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"“{text[:30]}” has no usable start and end time")
        if not (math.isfinite(start) and math.isfinite(end)):
            raise ValueError(f"“{text[:30]}” has a start or end that is not a number")
        # Clamped rather than rejected: a word slightly past the end of the clip
        # simply never gets shown, which is not worth failing a render over.
        start = min(max(start, 0.0), 36000.0)
        end = min(max(end, start + 0.05), start + 600.0)
        out.append({"text": text[:200], "start": round(start, 3), "end": round(end, 3)})

    if not out:
        raise ValueError("every word was blank — there would be nothing to burn")
    out.sort(key=lambda w: w["start"])
    return out


def _uploader_names() -> dict[str, str]:
    return {r["id"]: (r["name"] or r["email"])
            for r in store.db().execute("SELECT id, name, email FROM users")}


def _image_info(path: Path) -> tuple[int | None, int | None, str]:
    """Dimensions and a verified type. Pillow's verify() also rejects anything
    that is not really an image, so a renamed .exe cannot land in the library."""
    from PIL import Image

    with Image.open(path) as im:
        im.verify()
    with Image.open(path) as im:
        fmt = (im.format or "").lower()
        return im.width, im.height, {"jpeg": "image/jpeg", "png": "image/png",
                                     "webp": "image/webp"}.get(fmt, "image/jpeg")


def _insert_job(*, path: Path, filename: str, workspace_id: str, user_id: str,
                auto_caption: bool = True) -> str:
    """Register a file already on disk as a captions job and start it moving.

    Used by both the browser upload and the Veo collector, so a generated clip
    travels exactly the same road as one you dragged in yourself.
    """
    job_id = path.stem if JOB_ID_RE.match(path.stem) else store.new_id()
    target = IN_DIR / f"{job_id}{path.suffix or '.mp4'}"
    if path != target:
        path.replace(target)

    now = time.time()
    store.db().execute(
        "INSERT INTO jobs (id, filename, workspace_id, user_id, src_path, status, "
        "caption_style, created_at, updated_at) VALUES (?,?,?,?,?, 'uploading', "
        "(SELECT caption_style FROM workspaces WHERE id=?), ?,?)",
        (job_id, filename, workspace_id, user_id, str(target), workspace_id, now, now))
    store.db().commit()

    if auto_caption:
        asyncio.create_task(_prepare(job_id))
    else:
        _set(job_id, status="done", out_path=str(target),
             out_bytes=target.stat().st_size)
        asyncio.create_task(_poster_only(job_id))
    return job_id


# ---------------------------------------------------------------------- pipeline


async def _to_n8n(payload: dict[str, Any]) -> str | None:
    """Hand a job to the captions workflow. Returns None, or why it was refused.

    Both entry points come through here. The only difference between them is
    whether `words` is in the payload: with it, the workflow's "Re-render?" node
    skips Fetch Audio and Transcribe entirely.

    What a refusal means is the caller's to decide, and the two differ. A first
    pass has nothing to fall back to and fails the clip. A re-render still has a
    perfectly good mp4 on disk, so it has to put the row back the way it was
    instead — otherwise an n8n hiccup would make a finished clip undownloadable.
    """
    if not N8N_WEBHOOK_URL:
        return "N8N_WEBHOOK_URL is not configured"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(N8N_WEBHOOK_URL, json=payload,
                                  headers={"X-Captions-Token": TOKEN})
            r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return f"could not reach the n8n workflow ({exc}). Is it activated?"
    return None


async def _prepare(job_id: str) -> None:
    """Probe, extract audio, then hand off to n8n. Detached from the upload
    response so the browser is not held open while ffmpeg works."""
    row = _raw_job(job_id)
    if row is None:
        return
    src = Path(row["src_path"])
    try:
        _set(job_id, status="preparing")
        meta = await media.probe(src)
        if not meta["has_audio"]:
            raise RuntimeError("clip has no audio track, so there is nothing to transcribe")
        if meta["duration"] > 300:
            raise RuntimeError(f"clip is {meta['duration']:.0f}s; this pipeline is tuned for short reels")

        audio = WORK_DIR / f"{job_id}.mp3"
        await media.extract_audio(src, audio)
        _set(job_id, status="queued", audio_path=str(audio), width=meta["width"],
             height=meta["height"], duration=meta["duration"], acodec=meta["acodec"])
    except Exception as exc:  # noqa: BLE001 — surfaced to the user verbatim
        _set(job_id, status="failed", error=str(exc)[:1000])
        return

    error = await _to_n8n({
        "job_id": job_id, "filename": row["filename"],
        "width": meta["width"], "height": meta["height"], "duration": meta["duration"],
        "style": caption_styles.clean(row["caption_style"]),
        "audio_url": f"{INTERNAL_BASE}/api/jobs/{job_id}/audio",
        "burn_url": f"{INTERNAL_BASE}/api/jobs/{job_id}/burn",
        "fail_url": f"{INTERNAL_BASE}/api/jobs/{job_id}/fail",
    })
    if error:
        _set(job_id, status="failed", error=error)


async def _render_worker() -> None:
    """Single consumer: exactly one ffmpeg encode at a time, no matter how many
    clips are waiting. This is why /burn can answer instantly."""
    while True:
        job_id = await RENDER_QUEUE.get()
        try:
            row = _raw_job(job_id)
            if row is None:
                continue
            src, ass = Path(row["src_path"] or ""), WORK_DIR / f"{job_id}.ass"
            if not src.exists() or not ass.exists():
                _set(job_id, status="failed", error="source or subtitles went missing before rendering")
                continue

            out_path = OUT_DIR / f"{job_id}.mp4"
            _set(job_id, status="rendering")
            started = time.time()
            try:
                async with media.ENCODE_LOCK:
                    await media.burn(src, ass, out_path, row["acodec"])
            except Exception as exc:  # noqa: BLE001
                out_path.unlink(missing_ok=True)
                _set(job_id, status="failed", error=str(exc)[:1000])
                continue

            shot = WORK_DIR / f"{job_id}.jpg"
            try:
                await media.poster(out_path, shot, (row["duration"] or 2.0) * 0.4)
            except Exception:  # noqa: BLE001 — a missing thumbnail is cosmetic
                pass

            _set(job_id, status="done", out_path=str(out_path),
                 poster_path=str(shot) if shot.exists() else None,
                 out_bytes=out_path.stat().st_size,
                 render_seconds=time.time() - started, error=None)

            # The mp3 has done its job; across a 300-clip batch that is real disk.
            if row["audio_path"]:
                Path(row["audio_path"]).unlink(missing_ok=True)
                _set(job_id, audio_path=None)
        except Exception as exc:  # noqa: BLE001 — the worker must never die
            print(f"[render] {job_id}: {exc}", flush=True)
        finally:
            RENDER_QUEUE.task_done()


async def _poster_only(job_id: str) -> None:
    """Thumbnail for a clip that went straight to `done` without captions.

    The render worker is the only other place a poster is made, and a generated
    clip with auto-caption off never passes through it. Until 2026-09-30 none
    of those clips had one — which by then was 99% of the volume (2,986 of
    3,008 generated clips since 09-17): blank tiles in Reels, and ~1,800
    poster 404s a day from the Generations list asking for them anyway.
    """
    row = _raw_job(job_id)
    if row is None or row["poster_path"] or not row["out_path"]:
        return
    src, shot = Path(row["out_path"]), WORK_DIR / f"{job_id}.jpg"
    if not src.exists():
        return
    async with POSTER_LOCK:
        try:
            info = await media.probe(src)
            await media.poster(src, shot, (info["duration"] or 2.0) * 0.4)
        except Exception as exc:  # noqa: BLE001 — a missing thumbnail is cosmetic
            print(f"[poster] {job_id}: {exc}", flush=True)
            return
    if not shot.exists():
        return
    if _raw_job(job_id) is None:        # deleted while we were busy
        shot.unlink(missing_ok=True)
        return
    _set(job_id, poster_path=str(shot))


async def _backfill_posters() -> None:
    """Posters for finished clips that never got one — see `_poster_only`."""
    rows = store.db().execute(
        "SELECT id FROM jobs WHERE status = 'done' AND poster_path IS NULL "
        "AND out_path IS NOT NULL ORDER BY created_at DESC").fetchall()
    for row in rows:
        await _poster_only(row["id"])
    if rows:
        print(f"[boot] poster backfill: {len(rows)} clip(s) checked", flush=True)


async def _purge_loop() -> None:
    while True:
        try:
            cutoff = time.time() - RETENTION_HOURS * 3600
            for row in store.db().execute("SELECT * FROM jobs WHERE created_at < ?",
                                          (cutoff,)).fetchall():
                _drop_files(row)
                store.db().execute("DELETE FROM jobs WHERE id = ?", (row["id"],))
            store.db().commit()
            longreel.purge(cutoff)
        except Exception as exc:  # noqa: BLE001 — never let cleanup kill the app
            print(f"[purge] {exc}", flush=True)
        await asyncio.sleep(3600)


# ---------------------------------------------------------------------- plumbing


@asynccontextmanager
async def lifespan(app: FastAPI):
    global RENDER_QUEUE, ZIP_LOCK, POSTER_LOCK
    for d in (IN_DIR, OUT_DIR, WORK_DIR, LIBRARY_DIR):
        d.mkdir(parents=True, exist_ok=True)
    conn = store.init()
    RENDER_QUEUE = asyncio.Queue()
    ZIP_LOCK = asyncio.Lock()
    POSTER_LOCK = asyncio.Lock()

    # A zip is deleted when its response finishes, including when the browser
    # cancels. It is not deleted when the box dies mid-download — and these are
    # ~540 MB each, in a directory nothing else sweeps. Boot is the one moment
    # we know for certain that no download is in flight.
    for stale in WORK_DIR.glob("zip-*.zip"):
        size = stale.stat().st_size
        stale.unlink(missing_ok=True)
        print(f"[boot] removed stale zip {stale.name} ({size // 1048576} MB)", flush=True)

    for row in conn.execute("SELECT id FROM jobs WHERE status = 'queued_render'").fetchall():
        RENDER_QUEUE.put_nowait(row["id"])
    conn.execute("UPDATE jobs SET status='failed', error='interrupted by a restart' "
                 "WHERE status IN ('uploading','preparing','rendering')")
    conn.commit()

    generate.set_job_factory(_insert_job)
    generate.resume_on_boot()
    longreel.QUEUE = asyncio.Queue()
    longreel.wire(set_job=_set, raw_job=_raw_job, prepare=_prepare, to_n8n=_to_n8n,
                  poster_only=_poster_only, clean_words=_clean_words,
                  drop_files=_drop_files, in_dir=IN_DIR, work_dir=WORK_DIR,
                  data_dir=DATA_DIR, internal_base=INTERNAL_BASE,
                  retention_hours=RETENTION_HOURS)
    longreel.recover_on_boot()
    images.set_asset_factory(_insert_asset)
    images.resume_on_boot()

    tasks = [asyncio.create_task(_render_worker()),
             asyncio.create_task(_purge_loop()),
             asyncio.create_task(generate.submitter()),
             asyncio.create_task(generate.poller()),
             asyncio.create_task(generate.sweeper()),
             asyncio.create_task(images.worker()),
             asyncio.create_task(images.sweeper()),
             asyncio.create_task(longreel.worker()),
             asyncio.create_task(longreel.reconcile_loop()),
             asyncio.create_task(_backfill_posters())]
    if not secretbox.available():
        print("[warn] CAPTIONS_SECRET_KEY is unset — Google accounts cannot be linked",
              flush=True)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        conn.close()


app = FastAPI(title="captions-api", lifespan=lifespan, docs_url=None, redoc_url=None)


def _asset_tag() -> str:
    """A short digest of the static bundle, stamped onto its URLs.

    `index.html` is served fresh on every load while `app.js` sits behind a
    five-minute cache, so a deploy can hand a browser new markup with old code.
    The symptom is a control that exists and does nothing, with no error
    anywhere — a genuinely nasty thing to chase. Versioning the URL makes the
    pair inseparable: new markup asks for a URL the cache has never seen.
    """
    h = hashlib.sha256()
    for name in sorted(("app.js", "app.css", "ui.js")):
        path = STATIC_DIR / name
        if path.exists():
            h.update(path.read_bytes())
    return h.hexdigest()[:12]


def _page(name: str) -> HTMLResponse:
    html = (STATIC_DIR / name).read_text(encoding="utf-8")
    html = re.sub(r'(static/(?:app\.js|app\.css|ui\.js))(\?v=[0-9a-f]+)?',
                  rf"\1?v={_asset_tag()}", html)
    # Never cached: it is what carries the version stamp for everything else.
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/static/{name}")
async def static_file(name: str):
    """Whitelisted, so a path here can never walk out of the directory."""
    allowed = {"app.css": "text/css", "app.js": "text/javascript",
               "ui.js": "text/javascript"}
    if name not in allowed:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(STATIC_DIR / name, media_type=allowed[name],
                        headers={"Cache-Control": "public, max-age=300"})


@app.get("/static/styles/{name}")
async def style_preview(name: str):
    """The caption-style previews (workflow/build-previews.sh makes them)."""
    key, _, ext = name.partition(".")
    if key not in caption_styles.KEYS or ext not in ("jpg", "mp4"):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(STATIC_DIR / "styles" / name,
                        media_type="image/jpeg" if ext == "jpg" else "video/mp4",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/caption-styles")
async def caption_style_list(user: sqlite3.Row = Depends(auth.current_user)):
    return {"default": caption_styles.DEFAULT,
            "styles": caption_styles.listing(STATIC_DIR)}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if auth.user_for_request(request) is None:
        return RedirectResponse(url="login", status_code=303)
    return _page("index.html")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if auth.user_for_request(request) is not None:
        return RedirectResponse(url="./", status_code=303)
    return _page("login.html")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    if auth.user_for_request(request) is None:
        return RedirectResponse(url="login", status_code=303)
    return _page("settings.html")


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    user = auth.user_for_request(request)
    if user is None:
        return RedirectResponse(url="login", status_code=303)
    if not user["is_admin"]:
        return HTMLResponse("<h1>Not for you</h1><p><a href='./'>Back</a></p>", status_code=403)
    return _page("admin.html")


# ------------------------------------------------------------------------ auth


@app.post("/api/login")
async def do_login(request: Request, email: str = Form(...), password: str = Form(...)):
    email = email.strip().lower()
    throttle_key = f"{request.client.host if request.client else '?'}|{email}"
    if auth.too_many_failures(throttle_key):
        raise HTTPException(status_code=429,
                            detail="too many attempts — wait 15 minutes and try again")

    row = store.db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    ok = row is not None and row["active"] and auth.verify_password(
        password, row["pw_hash"], row["pw_salt"])
    if not ok:
        auth.note_failure(throttle_key)
        # Same message either way: never confirm which addresses have accounts.
        raise HTTPException(status_code=401, detail="wrong email or password")

    auth.clear_failures(throttle_key)
    token = auth.start_session(row["id"])
    resp = JSONResponse({"ok": True, "must_change": bool(row["must_change"])})
    auth.set_session_cookie(resp, token)
    return resp


@app.post("/api/logout")
async def do_logout(request: Request):
    token = request.cookies.get(auth.COOKIE_NAME)
    if token:
        auth.end_session(token)
    resp = JSONResponse({"ok": True})
    auth.clear_session_cookie(resp)
    return resp


_CLIENT_ERRORS: dict[str, float] = {}


@app.post("/api/client-error")
async def client_error(payload: dict = Body(...),
                       user: sqlite3.Row = Depends(auth.current_user)):
    """Let the browser report a crash it would otherwise take to the grave.

    Without this a JavaScript exception is invisible from here: the page half
    works, the server sees nothing wrong, and the only symptom is a button that
    does nothing. Diagnosing one of those cost a whole round trip with the user.

    Throttled per person, because an error inside a render loop can fire
    hundreds of times a second and this writes to the container log.
    """
    where = str(payload.get("where", ""))[:200]
    message = str(payload.get("message", ""))[:400]

    # Throttled per *message*, not per person. Keyed by the user alone, one
    # error firing in a loop silenced every other error behind it — including
    # the one actually being chased.
    now = time.time()
    key = f"{user['id']}|{message}"
    if now - _CLIENT_ERRORS.get(key, 0) < 5:
        return {"ok": True, "throttled": True}
    _CLIENT_ERRORS[key] = now
    if len(_CLIENT_ERRORS) > 500:           # never let this grow without bound
        for k in [k for k, t in _CLIENT_ERRORS.items() if now - t > 300]:
            _CLIENT_ERRORS.pop(k, None)

    stack = str(payload.get("stack", ""))[:600]
    print(f"[client] {user['email']}: {message} ({where})", flush=True)
    for line in stack.splitlines()[:6]:
        print(f"[client]   {line.strip()}", flush=True)
    return {"ok": True}


@app.get("/api/me")
async def me(user: sqlite3.Row = Depends(auth.current_user)):
    return {
        "id": user["id"], "email": user["email"], "name": user["name"],
        "is_admin": bool(user["is_admin"]), "must_change": bool(user["must_change"]),
        "workspaces": store.list_workspaces(user),
    }


@app.post("/api/me/password")
async def change_password(payload: dict = Body(...),
                          user: sqlite3.Row = Depends(auth.current_user)):
    current = payload.get("current") or ""
    new = payload.get("new") or ""
    # Skip the current-password check only on a forced first-login change.
    if not user["must_change"] and not auth.verify_password(current, user["pw_hash"], user["pw_salt"]):
        raise HTTPException(status_code=403, detail="current password is wrong")
    try:
        auth.set_password(user["id"], new)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


# ------------------------------------------------------------------ workspaces


def _resolve_ws(user: sqlite3.Row, workspace_id: str | None) -> str:
    """Pick the workspace to act in, defaulting to the user's first one.

    A workspace you do not own is reported as 404, not 403 — there is no reason
    to confirm that somebody else's workspace exists."""
    if workspace_id:
        if not store.can_use_workspace(user, workspace_id):
            raise HTTPException(status_code=404, detail="no such workspace")
        return workspace_id
    row = store.first_workspace(user["id"])
    if row is None:
        raise HTTPException(status_code=400,
                            detail="make a workspace first — nothing is created for you")
    return row["id"]


@app.get("/api/workspaces")
async def get_workspaces(user: sqlite3.Row = Depends(auth.current_user)):
    return {"workspaces": store.list_workspaces(user)}


@app.post("/api/workspaces")
async def make_workspace(payload: dict = Body(...),
                         user: sqlite3.Row = Depends(auth.current_user)):
    try:
        ws_id = store.create_workspace(user["id"], payload.get("name", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"id": ws_id}


@app.patch("/api/workspaces/{ws_id}")
async def rename_workspace(ws_id: str, payload: dict = Body(...),
                           user: sqlite3.Row = Depends(auth.current_user)):
    if store.owned_workspace(user, ws_id) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    sets: dict[str, str] = {}
    if "name" in payload or "caption_style" not in payload:
        name = str(payload.get("name", "")).strip()[:60]
        if not name:
            raise HTTPException(status_code=400, detail="give it a name")
        sets["name"] = name
    if "caption_style" in payload:
        # The style new clips here get. Clips already made keep theirs.
        if payload["caption_style"] not in caption_styles.KEYS:
            raise HTTPException(status_code=400, detail="unknown caption style")
        sets["caption_style"] = payload["caption_style"]
    store.db().execute(f"UPDATE workspaces SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                       (*sets.values(), ws_id))
    store.db().commit()
    return {"ok": True}


@app.delete("/api/workspaces/{ws_id}")
async def remove_workspace(ws_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    if store.owned_workspace(user, ws_id) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    # Deleting your last one is allowed: having none is a normal state now, and
    # the page simply asks you to make one.
    jobs = store.db().execute("SELECT * FROM jobs WHERE workspace_id=?", (ws_id,)).fetchall()
    for job in jobs:
        _drop_files(job)
    store.db().execute("DELETE FROM jobs WHERE workspace_id=?", (ws_id,))
    store.db().execute("DELETE FROM workspaces WHERE id=?", (ws_id,))
    store.db().commit()
    return {"ok": True, "clips_removed": len(jobs)}


# ------------------------------------------------------------------- job intake


@app.post("/api/jobs")
async def create_jobs(request: Request, files: list[UploadFile] = File(...),
                      workspace_id: str = Form(""),
                      user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []

    for upload in files:
        name = upload.filename or "clip"
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXT:
            rejected.append({"filename": name, "reason": f"unsupported file type {ext or '(none)'}"})
            continue

        job_id = store.new_id()
        src = IN_DIR / f"{job_id}{ext}"
        size = 0
        try:
            with src.open("wb") as fh:
                while chunk := await upload.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise ValueError(f"larger than {MAX_UPLOAD_BYTES // 1048576} MB")
                    fh.write(chunk)
        except Exception as exc:  # noqa: BLE001
            src.unlink(missing_ok=True)
            rejected.append({"filename": name, "reason": str(exc)})
            continue

        # Same road as a generated clip — one place that registers a job.
        _insert_job(path=src, filename=name, workspace_id=ws, user_id=user["id"])
        accepted.append({"job_id": job_id, "filename": name, "bytes": size})

    if not accepted and rejected:
        raise HTTPException(status_code=400, detail=rejected)
    return {"accepted": accepted, "rejected": rejected, "workspace_id": ws}


# ------------------------------------------------------------------ job queries


@app.get("/api/stats")
async def stats(workspace_id: str = "", user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    counts = {r["status"]: r["n"] for r in store.db().execute(
        "SELECT status, COUNT(*) n FROM jobs WHERE workspace_id=? GROUP BY status", (ws,))}
    agg = store.db().execute(
        "SELECT COUNT(*) total, "
        "SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) done, "
        "SUM(CASE WHEN status='done' AND downloaded_at IS NULL THEN 1 ELSE 0 END) ready, "
        "SUM(CASE WHEN status='done' THEN out_bytes ELSE 0 END) out_bytes, "
        "AVG(CASE WHEN status='done' THEN render_seconds END) avg_render "
        "FROM jobs WHERE workspace_id=?", (ws,)).fetchone()
    busy = sum(counts.get(s, 0) for s in BUSY)
    usage = shutil.disk_usage(DATA_DIR)
    return {
        "workspace_id": ws, "counts": counts,
        "total": agg["total"] or 0, "done": agg["done"] or 0,
        "pending_download": agg["ready"] or 0, "busy": busy,
        "failed": counts.get("failed", 0), "out_bytes": agg["out_bytes"] or 0,
        "avg_render": agg["avg_render"],
        "queue_depth": RENDER_QUEUE.qsize(),
        "eta_seconds": round((agg["avg_render"] or 14) * busy) if busy else 0,
        "disk_free": usage.free, "disk_total": usage.total,
    }


# Whitelisted, because these go straight into an ORDER BY. Never interpolate a
# caller's string there, however harmless the parameter looks.
JOB_SORTS = {
    "new": "created_at DESC",
    "old": "created_at ASC",
    "name": "filename COLLATE NOCASE ASC",
    "big": "COALESCE(out_bytes,0) DESC",
    "small": "COALESCE(out_bytes,0) ASC",
    "slow": "COALESCE(render_seconds,0) DESC",
}


def _job_filter(status: str, q: str) -> tuple[str, list[Any]]:
    where, params = "WHERE workspace_id = ?", []
    if status == "busy":
        where += f" AND status IN ({','.join('?' * len(BUSY))})"
        params += list(BUSY)
    elif status == "ready":
        where += " AND status='done' AND downloaded_at IS NULL"
    elif status:
        where += " AND status = ?"
        params.append(status)
    if q:
        # LIKE with an escape, so a filename containing % or _ searches for
        # itself rather than turning into a wildcard.
        where += " AND filename LIKE ? ESCAPE '\\'"
        params.append("%" + q.replace("\\", "\\\\").replace("%", "\\%")
                       .replace("_", "\\_") + "%")
    return where, params


@app.get("/api/jobs")
async def list_jobs(workspace_id: str = "", limit: int = 24, offset: int = 0,
                    status: str = "", q: str = "", sort: str = "new",
                    user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    where, params = _job_filter(status, q.strip()[:120])
    params = [ws, *params]
    # created_at is a float from time.time(); a 300-clip batch lands inside the
    # same few seconds and ties reorder between pages without a stable tiebreak.
    order = f"{JOB_SORTS.get(sort, JOB_SORTS['new'])}, id"

    total = store.db().execute(f"SELECT COUNT(*) n FROM jobs {where}", params).fetchone()["n"]
    rows = store.db().execute(
        f"SELECT * FROM jobs {where} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset)).fetchall()
    names = _uploader_names()
    return {"jobs": [_job_json(r, names) for r in rows], "total": total,
            "limit": limit, "offset": offset, "workspace_id": ws,
            "sort": sort if sort in JOB_SORTS else "new", "q": q}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.job_for_user(job_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such job")
    return _job_json(row, _uploader_names())


# --------------------------------------------------------------- caption edits
#
# Whisper mishears. Before this, the only fix was to upload the clip again and
# hope — and hope is what it was, since the same audio usually mishears the same
# way. Now the words it heard are kept, and correcting one costs a render.
#
# The corrected words go back through the same n8n workflow rather than being
# turned into subtitles here. That is deliberate: `ass-generator.js` owns the
# grouping, the rhythm and every pixel of the styling, and a second copy of that
# in Python would drift from it within a month. The workflow's "Re-render?" node
# routes a request carrying words straight past Whisper, so this costs nothing
# but the ffmpeg pass — and it also means a clip re-rendered after a STYLE edit
# comes back in the new style.


def _edit_block(row: sqlite3.Row) -> str | None:
    """Why the captions cannot be edited right now, in words worth showing."""
    if row["status"] in BUSY:
        return "this clip is still working — its captions can be edited once it lands"
    if not row["words"]:
        return ("this clip was captioned before the editor existed, so the words "
                "were not kept. Anything captioned from now on can be edited")
    if not (row["src_path"] and Path(row["src_path"]).exists()):
        return (f"the original clip is gone — sources are kept for "
                f"{RETENTION_HOURS:.0f} hours and then deleted")
    return None


@app.get("/api/jobs/{job_id}/transcript")
async def get_transcript(job_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.job_for_user(job_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such job")
    blocked = _edit_block(row)
    return {
        "job_id": job_id, "filename": row["filename"], "status": row["status"],
        "language": row["language"], "duration": row["duration"],
        "edited_at": row["edited_at"],
        "words": json.loads(row["words"]) if row["words"] else [],
        "editable": blocked is None, "blocked_because": blocked,
    }


@app.post("/api/jobs/{job_id}/recaption")
async def recaption(job_id: str, payload: dict = Body(...),
                    user: sqlite3.Row = Depends(auth.current_user)):
    """Re-burn this clip from a corrected transcript, or in another caption
    style (`style`, with or without `words`). No transcription, no cost."""
    row = store.job_for_user(job_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such job")
    if row["status"] in BUSY:
        raise HTTPException(status_code=409,
                            detail="this clip is still working — wait for it to land")
    if not (row["src_path"] and Path(row["src_path"]).exists()):
        raise HTTPException(status_code=410, detail={
            "error": "the original clip is gone, so it cannot be rendered again",
            "hint": f"Sources are deleted after {RETENTION_HOURS:.0f} hours. "
                    "Upload it again to caption it fresh."})
    style = payload.get("style")
    if style is not None and style not in caption_styles.KEYS:
        raise HTTPException(status_code=400, detail="unknown caption style")
    edited = "words" in payload
    if not edited and not row["words"]:
        raise HTTPException(status_code=409, detail="this clip has no captions to restyle yet")
    try:
        words = _clean_words(payload["words"] if edited else json.loads(row["words"]))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    was = {"status": row["status"], "error": row["error"],
           "downloaded_at": row["downloaded_at"], "caption_style": row["caption_style"]}
    changes: dict[str, Any] = {"status": "queued", "error": None,
                               # The mp4 they collected is about to stop being what
                               # is on the server, so "✓ got it" would be a lie.
                               "downloaded_at": None}
    if edited:
        changes.update(words=json.dumps(words, ensure_ascii=False), edited_at=time.time())
    if style:
        changes["caption_style"] = style
    _set(job_id, **changes)

    # No audio_url: the mp3 was deleted the moment the first render succeeded,
    # and the whole point of this path is that it is never needed again.
    error = await _to_n8n({
        "job_id": job_id, "filename": row["filename"],
        "width": row["width"], "height": row["height"], "duration": row["duration"],
        "words": words,
        "style": caption_styles.clean(style or row["caption_style"]),
        "burn_url": f"{INTERNAL_BASE}/api/jobs/{job_id}/burn",
        "fail_url": f"{INTERNAL_BASE}/api/jobs/{job_id}/fail",
    })
    if error:
        # Nothing was rendered, so nothing about the clip has changed: put the
        # row back exactly as it was and let them keep the file they already
        # have. The edited words stay stored, so reopening the editor still
        # shows the corrections rather than making them type them again.
        _set(job_id, **was)
        raise HTTPException(status_code=502, detail={
            "error": error,
            "hint": "Your edits were kept. Check that the Reel Captions workflow "
                    "is active in n8n, then try again."})
    return {"job_id": job_id, "status": "queued", "word_count": len(words)}


@app.post("/api/jobs/restyle")
async def restyle(payload: dict = Body(...), user: sqlite3.Row = Depends(auth.current_user)):
    """Burn several clips again in one caption style, from their stored words.
    Free; each goes through the same path as a single re-render."""
    style = payload.get("style")
    if style not in caption_styles.KEYS:
        raise HTTPException(status_code=400, detail="unknown caption style")
    ids = payload.get("job_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 500 \
            or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail="pick between 1 and 500 clips")
    queued, skipped = [], []
    todo = list(dict.fromkeys(ids))
    for n, job_id in enumerate(todo):
        try:
            await recaption(job_id, {"style": style}, user)
            queued.append(job_id)
        except HTTPException as exc:
            d = exc.detail
            reason = d.get("error") if isinstance(d, dict) else str(d)
            skipped.append({"job_id": job_id, "reason": reason})
            if exc.status_code == 502:
                # n8n refused or is unreachable: every other clip would wait
                # out the same timeout and fail the same way. They are untouched.
                skipped += [{"job_id": j, "reason": reason} for j in todo[n + 1:]]
                break
    return {"queued": queued, "skipped": skipped}


# ------------------------------------------------- pipeline callbacks (n8n only)


@app.get("/api/jobs/{job_id}/audio", dependencies=[Depends(auth.service_caller)])
async def get_audio(job_id: str):
    row = _raw_job(job_id)
    if row is None or not row["audio_path"]:
        raise HTTPException(status_code=404, detail="no audio for this job")
    path = Path(row["audio_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="audio has been purged")
    if row["status"] == "queued":
        _set(job_id, status="transcribing")
    return FileResponse(path, media_type="audio/mpeg", filename=f"{job_id}.mp3")


@app.post("/api/jobs/{job_id}/burn", status_code=202,
          dependencies=[Depends(auth.service_caller)])
async def burn_job(job_id: str, payload: dict = Body(...)):
    """Accepts subtitles and returns immediately. The render happens on an
    internal queue, so an n8n execution never waits behind other people's clips."""
    row = _raw_job(job_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such job")
    ass_text = payload.get("ass")
    if not isinstance(ass_text, str) or "[Events]" not in ass_text:
        raise HTTPException(status_code=400,
                            detail="body needs an 'ass' string containing an [Events] section")
    # A long reel's first pass is only here for Whisper's words: the cut is
    # decided from them and made first, and the captions come on a second pass.
    if row["longreel_id"]:
        lr_row = longreel.get(row["longreel_id"])
        if lr_row is not None and lr_row["status"] == "transcribing":
            try:
                words = _clean_words(payload.get("words"))
            except ValueError as exc:
                print(f"[burn] {job_id}: long reel with no usable words ({exc})", flush=True)
                words = []
            lr_fields: dict[str, Any] = {
                "status": "editing",
                "words": json.dumps(words, ensure_ascii=False) if words else None}
            lang = payload.get("language")
            if isinstance(lang, str) and lang.strip():
                lr_fields["language"] = lang.strip()[:40]
            _set(job_id, **lr_fields)
            longreel.words_arrived(row["longreel_id"])
            return {"job_id": job_id, "status": "editing"}
        # Anything else is a reel that was stopped while Whisper was listening.
        # Its clip still points at the small uncut run; captioning that would put
        # a 360px draft into Clips as if it were the result.
        if longreel.is_proxy(row["src_path"]) or (
                lr_row is not None and lr_row["status"] == "cancelled"
                and row["status"] != "done"):
            # Stopped mid-prepare, the row can have been put back to "queued"
            # after the cancel; this callback is the last chance to say failed.
            if row["status"] != "failed":
                _set(job_id, status="failed", error="cancelled")
            raise HTTPException(status_code=409,
                                detail="this long reel was stopped; there is nothing to caption")

    if not Path(row["src_path"] or "").exists():
        raise HTTPException(status_code=410, detail="source clip has been purged")

    fields: dict[str, Any] = {"status": "queued_render",
                              "caption_count": payload.get("caption_count")}
    # Keep the words this render was built from, so they can be corrected later.
    # A malformed array is not worth failing an otherwise good render over — the
    # subtitles are already here and valid — so it costs the clip its editability
    # and nothing else.
    try:
        fields["words"] = json.dumps(_clean_words(payload.get("words")),
                                     ensure_ascii=False)
    except ValueError as exc:
        print(f"[burn] {job_id}: no usable word array ({exc})", flush=True)
    lang = payload.get("language")
    if isinstance(lang, str) and lang.strip():
        fields["language"] = lang.strip()[:40]

    (WORK_DIR / f"{job_id}.ass").write_text(ass_text, encoding="utf-8")
    _set(job_id, **fields)
    RENDER_QUEUE.put_nowait(job_id)
    return {"job_id": job_id, "status": "queued_render", "queue_depth": RENDER_QUEUE.qsize()}


@app.post("/api/jobs/{job_id}/fail", dependencies=[Depends(auth.service_caller)])
async def fail_job(job_id: str, payload: dict = Body(...)):
    if _raw_job(job_id) is None:
        raise HTTPException(status_code=404, detail="no such job")
    _set(job_id, status="failed", error=str(payload.get("error", "unknown error"))[:1000])
    return {"job_id": job_id, "status": "failed"}


# ---------------------------------------------------------------------- delivery


def _disposition(filename: str | None) -> str:
    """HTTP headers are latin-1. Real filenames here are French and carry
    typographic apostrophes (U+2019 in "quelqu’un"), which latin-1 cannot hold —
    putting one straight into a header raises and the download 500s. RFC 6266
    gives every modern browser the real UTF-8 name and leaves an ASCII fallback
    for anything that does not understand it."""
    if not filename:
        return "inline"
    ascii_name = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode()
    # Same character class the zip entries are cleaned with: a name Windows will
    # accept. The fallback is only read by clients that cannot do filename*, so
    # it is exactly the ones most likely to write it to disk verbatim.
    ascii_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", ascii_name).rstrip(" .").strip() or "clip.mp4"
    return (f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename, safe='')}")


def _ranged(path: Path, request: Request, media_type: str, filename: str | None = None):
    """Serve a file honouring Range, so <video> can seek without downloading the
    whole clip first. Chrome will not scrub a source that always 200s."""
    size = path.stat().st_size
    base = {"Accept-Ranges": "bytes", "Content-Disposition": _disposition(filename)}
    header = request.headers.get("range")
    m = re.match(r"bytes=(\d*)-(\d*)", header) if header else None
    if not m or (not m.group(1) and not m.group(2)):
        return FileResponse(path, media_type=media_type, headers=base)

    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # suffix range: last N bytes
        start, end = max(0, size - int(m.group(2))), size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def chunks() -> Iterator[bytes]:
        remaining = end - start + 1
        with path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                data = fh.read(min(1 << 18, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(chunks(), status_code=206, media_type=media_type, headers={
        **base, "Content-Range": f"bytes {start}-{end}/{size}",
        "Content-Length": str(end - start + 1)})


@app.get("/api/jobs/{job_id}/poster")
async def poster(job_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.job_for_user(job_id, user)
    if row is None or not row["poster_path"] or not Path(row["poster_path"]).exists():
        raise HTTPException(status_code=404, detail="no poster")
    return FileResponse(row["poster_path"], media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/jobs/{job_id}/preview")
async def preview(job_id: str, request: Request,
                  user: sqlite3.Row = Depends(auth.current_user)):
    """Same bytes as the download, but inline and seekable, and it does NOT mark
    the clip as downloaded — watching is not collecting."""
    row = store.job_for_user(job_id, user)
    if row is None or row["status"] != "done" or not row["out_path"]:
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(row["out_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="render has been purged")
    return _ranged(path, request, "video/mp4")


@app.get("/api/jobs/{job_id}/download")
async def download(job_id: str, request: Request,
                   user: sqlite3.Row = Depends(auth.current_user)):
    row = store.job_for_user(job_id, user)
    if row is None or row["status"] != "done" or not row["out_path"]:
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(row["out_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="render has been purged")
    _set(job_id, downloaded_at=time.time())
    return _ranged(path, request, "video/mp4",
                   filename=f"{Path(row['filename']).stem}-captioned.mp4")


def _drop_cache(path: Path, *, flush: bool = False) -> None:
    """Tell the kernel it can forget this file's pages.

    Reading 540 MB of clips and writing 540 MB of zip leaves both sitting in
    the container's page cache, which counts against `mem_limit`. It is
    reclaimable, so it is not fatal — but it parks the container at its ceiling
    and makes every later allocation go through reclaim first. Saying so
    explicitly costs nothing and keeps the headroom real.

    DONTNEED only drops *clean* pages, so anything just written has to be
    flushed first or the advice is silently a no-op — pass flush=True for that.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        if flush:
            os.fsync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):  # not Linux, or the fs will not have it
        pass
    finally:
        os.close(fd)


def _safe_arcname(filename: str, seen: dict[str, int]) -> str:
    """A name every extractor will accept.

    Windows rejects <>:"/\\|?* and names ending in a space or a dot, and Windows
    is where these actually get extracted. Accents stay — the source names are
    French and mangling them would be worse than useless.
    """
    stem = Path(filename).stem
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", stem).rstrip(" .")[:120] or "clip"
    n = seen.get(stem.lower(), 0)
    seen[stem.lower()] = n + 1
    return f"{stem}-captioned{'' if n == 0 else f'-{n + 1}'}.mp4"


def _parse_ids(ids: str) -> list[str]:
    """Comma-separated job ids from a query string, filtered to the only shape a
    job id can have. Anything else never reaches a query."""
    out, seen = [], set()
    for part in (ids or "").split(","):
        part = part.strip()
        if JOB_ID_RE.match(part) and part not in seen:
            seen.add(part)
            out.append(part)
    return out


@app.get("/api/download.zip")
async def download_zip(workspace_id: str = "", scope: str = "all", ids: str = "",
                       user: sqlite3.Row = Depends(auth.current_user)):
    """Everything in one zip.

    Built to a temp file rather than streamed. That reads like a step backwards,
    but a streamed zip has to use data descriptors — the sizes are not known
    when the local headers go out — and Windows Explorer handles those badly,
    silently extracting only the first handful of entries. Writing to a seekable
    file puts the real size and CRC in every local header, so every extractor
    reads it, and the browser gets a Content-Length and a real progress bar.

    Store-only: mp4 is already compressed and the CPU belongs to ffmpeg.
    """
    ws = _resolve_ws(user, workspace_id or None)
    chosen = _parse_ids(ids)
    only_new = not chosen and scope in ("ready", "new")
    if chosen:
        # Still scoped to the workspace, so a guessed id from somebody else's
        # library simply does not match.
        rows = store.db().execute(
            f"SELECT * FROM jobs WHERE workspace_id=? AND status='done' "
            f"AND id IN ({','.join('?' * len(chosen))}) ORDER BY created_at",
            (ws, *chosen)).fetchall()
    else:
        extra = " AND downloaded_at IS NULL" if only_new else ""
        rows = store.db().execute(
            f"SELECT * FROM jobs WHERE workspace_id=? AND status='done'{extra} "
            "ORDER BY created_at", (ws,)).fetchall()
    picked = [(r["id"], r["filename"], r["out_path"]) for r in rows
              if r["out_path"] and Path(r["out_path"]).exists()]
    if not picked:
        raise HTTPException(
            status_code=404,
            detail=("none of those are ready to download" if chosen else
                    "nothing new — everything here has been collected already"
                    if only_new else "nothing ready to download"))

    # Size the check on the files that will actually go in. Counting rows whose
    # render has been purged would refuse a zip that fits.
    need = sum(Path(p).stat().st_size for _, _, p in picked) + (256 << 20)

    def room_for_it() -> None:
        free = shutil.disk_usage(WORK_DIR).free
        if need > free:
            raise HTTPException(status_code=507, detail={
                "error": f"not enough disk to build a {need // 1048576} MB zip "
                         f"({free // 1048576} MB free)",
                "hint": "Download in smaller batches, or clear out finished clips first."})

    room_for_it()          # fail fast, before queueing behind anyone else
    tmp = WORK_DIR / f"zip-{store.new_id()}.zip"

    def build() -> None:
        seen: dict[str, int] = {}
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            for _job_id, filename, out_path in picked:
                zf.write(out_path, _safe_arcname(filename, seen))
                # The clip is in the zip now; its pages are dead weight.
                _drop_cache(Path(out_path))

    # Serialised: see ZIP_LOCK. Waiting costs a few seconds; building four of
    # these at once costs four times the disk and pins the memory cap.
    async with ZIP_LOCK:
        room_for_it()      # again: the queue ahead of us may have taken the disk
        try:
            await asyncio.to_thread(build)
        except Exception as exc:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"could not build the zip: {exc}")
        # Written, so it has to reach disk before the kernel will let go of it.
        await asyncio.to_thread(_drop_cache, tmp, flush=True)

    # One transaction, once the file definitely exists, so the page greys them
    # out as soon as the download starts instead of trickling as bytes go out.
    now = time.time()
    store.db().executemany(
        "UPDATE jobs SET downloaded_at=?, updated_at=? WHERE id=?",
        [(now, now, job_id) for job_id, _, _ in picked])
    store.db().commit()

    # Seconds, not just minutes. Two downloads inside the same minute used to
    # produce the same filename, and the browser quietly saves the second as
    # "… (1).zip" — which is an excellent way to open yesterday's archive and
    # conclude the app is broken.
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    size = tmp.stat().st_size
    # What went in, on the record. "The zip only had four clips" is otherwise
    # unanswerable after the fact — you cannot tell a short archive from an
    # interrupted download without knowing what was put in it.
    print(f"[zip] {user['email']} {ws}: {len(picked)} clip(s), "
          f"{size // 1048576} MB, scope={scope}{' ids' if chosen else ''}", flush=True)
    return FileResponse(
        tmp, media_type="application/zip",
        background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)),
        headers={"Content-Disposition":
                     f'attachment; filename="captions-{stamp}-{len(picked)}clips.zip"',
                 "X-Clip-Count": str(len(picked)),
                 "X-Clip-Bytes": str(size)})


# ----------------------------------------------------------------------- removal


@app.delete("/api/jobs")
async def delete_many(workspace_id: str = "", scope: str = "done", ids: str = "",
                      user: sqlite3.Row = Depends(auth.current_user)):
    """scope: all | done | downloaded | failed — or `ids` to name them exactly."""
    ws = _resolve_ws(user, workspace_id or None)
    chosen = _parse_ids(ids)
    if chosen:
        clause, extra = f"id IN ({','.join('?' * len(chosen))})", chosen
        scope = "selected"
    else:
        clauses = {"all": "1=1", "done": "status='done'",
                   "downloaded": "downloaded_at IS NOT NULL", "failed": "status='failed'"}
        if scope not in clauses:
            raise HTTPException(status_code=400,
                                detail=f"scope must be one of {sorted(clauses)}")
        clause, extra = clauses[scope], []

    rows = store.db().execute(
        f"SELECT * FROM jobs WHERE workspace_id=? AND {clause}", (ws, *extra)).fetchall()
    for row in rows:
        _drop_files(row)
    store.db().execute(f"DELETE FROM jobs WHERE workspace_id=? AND {clause}", (ws, *extra))
    store.db().commit()
    return {"deleted": len(rows), "scope": scope}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.job_for_user(job_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such job")
    _drop_files(row)
    store.db().execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    store.db().commit()
    return JSONResponse({"job_id": job_id, "deleted": True})


# --------------------------------------------------------------- google cloud
#
# Every call below acts on the *caller's* linked account. There is no shared
# credential and no way to reach anybody else's — the row is keyed by user_id and
# the key is sealed against that same id.


def _google_row(user_id: str):
    return store.db().execute(
        "SELECT * FROM google_accounts WHERE user_id = ?", (user_id,)).fetchone()


def _google_json(row) -> dict[str, Any]:
    if row is None:
        return {"linked": False}
    keys = row.keys()
    return {
        "linked": True, "project_id": row["project_id"], "location": row["location"],
        "bucket": row["bucket"], "client_email": row["client_email"],
        "auth_kind": row["auth_kind"] if "auth_kind" in keys else "service_account",
        "status": row["status"], "last_checked_at": row["last_checked_at"],
        "last_error": row["last_error"],
        # The credential itself is never returned, in any form.
    }


@app.get("/api/google")
async def google_status(user: sqlite3.Row = Depends(auth.current_user)):
    return {**_google_json(_google_row(user["id"])),
            "encryption_ready": secretbox.available()}


@app.post("/api/google")
async def google_link(payload: dict = Body(...),
                      user: sqlite3.Row = Depends(auth.current_user)):
    if not secretbox.available():
        raise HTTPException(status_code=503,
                            detail="CAPTIONS_SECRET_KEY is not configured on the server, "
                                   "so credentials cannot be stored safely")
    try:
        key = gcloud.parse_key(payload.get("key_json", ""))
    except gcloud.GoogleError as exc:
        raise HTTPException(status_code=400, detail=exc.as_dict())

    # Optional. Without one, every model hands its output back in the response
    # instead — which removes the bucket, the storage role and two pages of
    # setup from getting started.
    bucket = str(payload.get("bucket", "")).strip().lstrip("gs://").strip("/")

    raw = json.dumps(key)
    # A service account key names its own project; an ADC login does not belong
    # to one, so either the form says which project to bill or gcloud already
    # wrote a quota project into the file. Without one, Vertex refuses the call.
    project = str(payload.get("project_id") or key.get("project_id")
                  or key.get("quota_project_id") or "").strip()
    if not project:
        raise HTTPException(status_code=400, detail={
            "error": "name the Google Cloud project to generate in",
            "hint": "A Google login is not tied to a project, so Vertex needs to be "
                    "told which one to bill. Either fill the Project field, or run "
                    "`gcloud auth application-default set-quota-project YOUR_PROJECT` "
                    "and upload the file again."})
    location = str(payload.get("location") or "us-central1").strip()

    # Ask Google who this is before storing it: it proves the credential works,
    # and for an ADC login it is the only way to know whose account it is.
    gcloud.forget_token(raw)
    try:
        label, kind = await gcloud.identify(raw)
    except gcloud.GoogleError as exc:
        raise HTTPException(status_code=400, detail=exc.as_dict())

    ct, nonce = secretbox.seal(raw, aad=user["id"])
    now = time.time()
    store.db().execute(
        """
        INSERT INTO google_accounts (user_id, project_id, location, bucket,
            client_email, auth_kind, key_ciphertext, key_nonce, status,
            created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?, 'unchecked', ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            project_id=excluded.project_id, location=excluded.location,
            bucket=excluded.bucket, client_email=excluded.client_email,
            auth_kind=excluded.auth_kind,
            key_ciphertext=excluded.key_ciphertext, key_nonce=excluded.key_nonce,
            status='unchecked', last_error=NULL, updated_at=excluded.updated_at
        """,
        (user["id"], project, location, bucket, label, kind, ct, nonce, now, now))
    store.db().commit()
    return await google_check(user)


@app.post("/api/google/check")
async def google_check(user: sqlite3.Row = Depends(auth.current_user)):
    row = _google_row(user["id"])
    if row is None:
        raise HTTPException(status_code=404, detail="no Google account is linked")
    cred = generate.credentials_for(user["id"])
    try:
        report = await gcloud.check(cred)
    except Exception as exc:  # noqa: BLE001
        report = {"ok": False, "steps": [
            {"step": "Connect", "ok": False, "detail": str(exc)[:300], "hint": ""}]}

    failed = next((s for s in report["steps"] if not s["ok"]), None)
    store.db().execute(
        "UPDATE google_accounts SET status=?, last_checked_at=?, last_error=? "
        "WHERE user_id=?",
        ("ok" if report["ok"] else "invalid", time.time(),
         (failed or {}).get("detail"), user["id"]))
    store.db().commit()
    return {**report, **_google_json(_google_row(user["id"]))}


@app.post("/api/google/enable-api")
async def google_enable_api(user: sqlite3.Row = Depends(auth.current_user)):
    """Convenience only — most keys will not be permitted, and that is fine."""
    if _google_row(user["id"]) is None:
        raise HTTPException(status_code=404, detail="no Google account is linked")
    try:
        await gcloud.enable_vertex(generate.credentials_for(user["id"]))
    except gcloud.GoogleError as exc:
        raise HTTPException(status_code=400, detail=exc.as_dict())
    return await google_check(user)


@app.delete("/api/google")
async def google_unlink(user: sqlite3.Row = Depends(auth.current_user)):
    # The cached access token is left to expire on its own. It cannot be reached
    # any more — credentials_for() reads the row we are about to delete — and
    # decrypting the credential purely to compute a cache key to drop would be
    # more handling of it, not less.
    store.db().execute("DELETE FROM google_accounts WHERE user_id=?", (user["id"],))
    store.db().commit()
    return {"ok": True}


# ------------------------------------------------------------------- catalogue


@app.get("/api/models")
async def list_models(user: sqlite3.Row = Depends(auth.current_user)):
    return {"models": store.models()}


# --------------------------------------------------------------------- library


def _library_page(kind_name: str, key: str, ws: str, *, status: str, q: str,
                  sort: str, limit: int, offset: int) -> dict[str, Any]:
    """One page of either library, in the one shape the browser handles.

    `counts` rides along on every response so the filter bar and its numbers can
    never disagree with the rows underneath them — they came from the same call.
    """
    k = library.kind(kind_name)
    try:
        result = library.page(k, ws, status=status, q=q, sort=sort,
                              limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {key: [library.row_json(k, r) for r in result["rows"]],
            "total": result["total"], "limit": result["limit"],
            "offset": result["offset"], "counts": result["counts"],
            "workspace_id": ws}


@app.get("/api/library/photos")
async def list_photos(workspace_id: str = "", limit: int = 60, offset: int = 0,
                      status: str = "", q: str = "", sort: str = "old",
                      user: sqlite3.Row = Depends(auth.current_user)):
    """Paged and filtered in SQL. A workspace with four thousand images has to
    open as fast as one with twelve, so nothing here loads the whole library."""
    ws = _resolve_ws(user, workspace_id or None)
    return _library_page("images", "photos", ws, status=status, q=q, sort=sort,
                         limit=limit, offset=offset)


@app.post("/api/library/photos")
async def upload_photos(files: list[UploadFile] = File(...), workspace_id: str = Form(""),
                        user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    accepted, rejected = [], []
    for upload in files:
        name = upload.filename or "photo"
        ext = Path(name).suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
            rejected.append({"filename": name, "reason": f"unsupported image type {ext or '(none)'}"})
            continue
        asset_id = store.new_id()
        dest = LIBRARY_DIR / f"{asset_id}{ext}"
        size = 0
        try:
            with dest.open("wb") as fh:
                while chunk := await upload.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_IMAGE_BYTES:
                        raise ValueError(f"larger than {MAX_IMAGE_BYTES // 1048576} MB")
                    fh.write(chunk)
            width, height, mime = _image_info(dest)
        except Exception as exc:  # noqa: BLE001
            dest.unlink(missing_ok=True)
            rejected.append({"filename": name, "reason": str(exc)})
            continue

        store.db().execute(
            "INSERT INTO library_assets (id, workspace_id, user_id, filename, path, "
            "mime, width, height, bytes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (asset_id, ws, user["id"], name, str(dest), mime, width, height, size,
             time.time()))
        store.db().commit()
        accepted.append({"id": asset_id, "filename": name, "bytes": size})

    if not accepted and rejected:
        raise HTTPException(status_code=400, detail=rejected)
    return {"accepted": accepted, "rejected": rejected, "workspace_id": ws}


@app.get("/api/library/photos/{asset_id}/file")
async def photo_file(asset_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("library_assets", asset_id, user)
    if row is None or not Path(row["path"]).exists():
        raise HTTPException(status_code=404, detail="no such photo")
    return FileResponse(row["path"], media_type=row["mime"] or "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.delete("/api/library/photos/{asset_id}")
async def delete_photo(asset_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("library_assets", asset_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such photo")
    Path(row["path"]).unlink(missing_ok=True)
    store.db().execute("DELETE FROM library_assets WHERE id=?", (asset_id,))
    store.db().commit()
    return {"ok": True}


@app.delete("/api/library/photos")
async def delete_photos(workspace_id: str = "", ids: str = "", scope: str = "",
                        user: sqlite3.Row = Depends(auth.current_user)):
    """Bulk remove: `ids=a,b,c` for a ticked selection, or `scope=used|failed|unused`
    to clear out a whole state once a batch has been collected."""
    ws = _resolve_ws(user, workspace_id or None)
    k = library.kind("images")
    if ids:
        chosen = library.owned_ids(k, ws, ids.split(","))
    elif scope in library.STATUSES:
        chosen = [r["id"] for r in store.db().execute(
            "SELECT id FROM library_assets WHERE workspace_id=? AND status=?",
            (ws, scope))]
    else:
        raise HTTPException(status_code=400, detail={
            "error": "say which photos to remove",
            "hint": f"Pass ids=…, or scope= one of {', '.join(library.STATUSES)}."})
    if not chosen:
        return {"deleted": 0}

    rows = store.db().execute(
        f"SELECT path FROM library_assets WHERE id IN ({','.join('?' * len(chosen))})",
        chosen).fetchall()
    for r in rows:
        if r["path"]:
            Path(r["path"]).unlink(missing_ok=True)
    store.db().execute(
        f"DELETE FROM library_assets WHERE id IN ({','.join('?' * len(chosen))})",
        chosen)
    store.db().commit()
    print(f"[library] removed {len(chosen)} photo(s) from {ws}", flush=True)
    return {"deleted": len(chosen)}


@app.get("/api/library/{kind_name}/ids")
async def library_ids(kind_name: str, workspace_id: str = "", status: str = "",
                      q: str = "", user: sqlite3.Row = Depends(auth.current_user)):
    """Every id matching the filter — what a real "select all" needs.

    Ids only, never rows: two thousand of these is 40 KB, whereas two thousand
    full rows is megabytes and none of it would be looked at.
    """
    alias = {"photos": "images", "images": "images",
             "voiceovers": "voiceovers", "texts": "voiceovers"}.get(kind_name)
    if alias is None:
        raise HTTPException(status_code=404, detail="no such library")
    ws = _resolve_ws(user, workspace_id or None)
    try:
        ids = library.all_ids(library.kind(alias), ws, status=status,
                              q=q.strip()[:120])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ids": ids, "count": len(ids), "workspace_id": ws}


@app.post("/api/library/{kind_name}/reset")
async def reset_library_status(kind_name: str, payload: dict = Body(...),
                               user: sqlite3.Row = Depends(auth.current_user)):
    """Put rows back to `unused` so a batch can pick them up again.

    The way out of a failed run, and the only status change anybody makes by
    hand — everything else is written by the pipeline.
    """
    alias = {"photos": "images", "images": "images",
             "voiceovers": "voiceovers", "texts": "voiceovers"}.get(kind_name)
    if alias is None:
        raise HTTPException(status_code=404, detail="no such library")
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    ids = payload.get("ids")
    if ids == "failed" or payload.get("scope") == "failed":
        table = library.kind(alias).table
        ids = [r["id"] for r in store.db().execute(
            f"SELECT id FROM {table} WHERE workspace_id=? AND status='failed'", (ws,))]
    if not isinstance(ids, list):
        raise HTTPException(status_code=400,
                            detail="send ids as a list, or scope='failed'")
    n = library.reset(alias, ws, ids)
    return {"reset": n}


# ----------------------------------------------------------- voice-overs
#
# What used to be the prompt library. An entry is now just the spoken line plus
# its status — the rest of the prompt lives in the template (see prompts.py), so
# a voice-over no longer carries a title or any styling of its own.
#
# Still stored in `library_texts`: renaming a live table would buy a tidier name
# and risk everybody's data. The routes below are the product's vocabulary, and
# the `/texts` ones underneath them are kept working for anything already
# calling them.

MAX_VOICEOVER = 8000


def _voiceover_body(payload: dict) -> str:
    body = str(payload.get("body") or payload.get("text") or "").strip()
    if not body:
        raise HTTPException(status_code=400, detail="the voice-over has no text")
    if len(body) > MAX_VOICEOVER:
        raise HTTPException(status_code=400, detail={
            "error": f"that is {len(body)} characters; the limit is {MAX_VOICEOVER}",
            "hint": "A voice-over is one spoken line, not a script."})
    return body


@app.get("/api/library/voiceovers")
async def list_voiceovers(workspace_id: str = "", limit: int = 60, offset: int = 0,
                          status: str = "", q: str = "", sort: str = "old",
                          user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    return _library_page("voiceovers", "voiceovers", ws, status=status, q=q,
                         sort=sort, limit=limit, offset=offset)


@app.post("/api/library/voiceovers")
async def create_voiceover(payload: dict = Body(...),
                           user: sqlite3.Row = Depends(auth.current_user)):
    """One line, or many at once.

    `lines: [...]` — or a `body` holding blank-line-separated blocks — adds them
    in one go, because the realistic way to fill this library is pasting forty
    of them out of a script rather than typing one and clicking Add.
    """
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    lines = payload.get("lines")
    if isinstance(lines, list):
        bodies = [str(x).strip() for x in lines if str(x).strip()]
    elif payload.get("split"):
        bodies = [b.strip() for b in re.split(r"\n\s*\n", str(payload.get("body", "")))
                  if b.strip()]
    else:
        bodies = [_voiceover_body(payload)]

    if not bodies:
        raise HTTPException(status_code=400, detail="nothing to add")
    if len(bodies) > 500:
        raise HTTPException(status_code=400,
                            detail=f"{len(bodies)} at once is too many; 500 is the limit")
    too_long = next((b for b in bodies if len(b) > MAX_VOICEOVER), None)
    if too_long:
        raise HTTPException(status_code=400, detail={
            "error": f"one line is {len(too_long)} characters; the limit is {MAX_VOICEOVER}",
            "hint": "A voice-over is one spoken line, not a script."})

    now = time.time()
    rows = [(store.new_id(), ws, user["id"], "", b, library.UNUSED, now, now)
            for b in bodies]
    conn = store.db()
    with conn:
        conn.executemany(
            "INSERT INTO library_texts (id, workspace_id, user_id, title, body, "
            "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)", rows)
    return {"added": len(rows), "ids": [r[0] for r in rows], "id": rows[0][0]}


@app.delete("/api/library/voiceovers")
async def delete_voiceovers(workspace_id: str = "", ids: str = "", scope: str = "",
                            user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    k = library.kind("voiceovers")
    if ids:
        chosen = library.owned_ids(k, ws, ids.split(","))
    elif scope in library.STATUSES:
        chosen = [r["id"] for r in store.db().execute(
            "SELECT id FROM library_texts WHERE workspace_id=? AND status=?",
            (ws, scope))]
    else:
        raise HTTPException(status_code=400, detail={
            "error": "say which voice-overs to remove",
            "hint": f"Pass ids=…, or scope= one of {', '.join(library.STATUSES)}."})
    if not chosen:
        return {"deleted": 0}
    store.db().execute(
        f"DELETE FROM library_texts WHERE id IN ({','.join('?' * len(chosen))})",
        chosen)
    store.db().commit()
    return {"deleted": len(chosen)}


# ---- the older /texts names, kept so nothing already calling them breaks ----


@app.get("/api/library/texts")
async def list_texts(workspace_id: str = "", limit: int = 200, offset: int = 0,
                     status: str = "", q: str = "", sort: str = "old",
                     user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    page = _library_page("voiceovers", "voiceovers", ws, status=status, q=q,
                         sort=sort, limit=limit, offset=offset)
    # Same rows under the key the old callers read.
    return {**page, "texts": page["voiceovers"]}


@app.post("/api/library/texts")
async def create_text(payload: dict = Body(...),
                      user: sqlite3.Row = Depends(auth.current_user)):
    return await create_voiceover(payload, user)


@app.patch("/api/library/voiceovers/{vo_id}")
async def update_voiceover(vo_id: str, payload: dict = Body(...),
                           user: sqlite3.Row = Depends(auth.current_user)):
    if store.row_for_user("library_texts", vo_id, user) is None:
        raise HTTPException(status_code=404, detail="no such voice-over")
    fields: dict[str, Any] = {}
    if "body" in payload or "text" in payload:
        fields["body"] = _voiceover_body(payload)
    if "status" in payload:
        status = str(payload["status"])
        if status not in library.STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"status must be one of {', '.join(library.STATUSES)}")
        fields["status"] = status
        # Setting it back by hand clears the failure with it — otherwise the row
        # reads as unused while still showing why it broke last time.
        if status == library.UNUSED:
            fields["last_error"] = None
            fields["used_at"] = None
            fields["used_by"] = None
    if not fields:
        return {"ok": True}
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    store.db().execute(f"UPDATE library_texts SET {cols} WHERE id=?",
                       (*fields.values(), vo_id))
    store.db().commit()
    return {"ok": True}


@app.delete("/api/library/voiceovers/{vo_id}")
async def delete_voiceover(vo_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    if store.row_for_user("library_texts", vo_id, user) is None:
        raise HTTPException(status_code=404, detail="no such voice-over")
    store.db().execute("DELETE FROM library_texts WHERE id=?", (vo_id,))
    store.db().commit()
    return {"ok": True}


@app.patch("/api/library/texts/{text_id}")
async def update_text(text_id: str, payload: dict = Body(...),
                      user: sqlite3.Row = Depends(auth.current_user)):
    return await update_voiceover(text_id, payload, user)


@app.delete("/api/library/texts/{text_id}")
async def delete_text(text_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    return await delete_voiceover(text_id, user)


# ----------------------------------------------------------------- generations


def _generation_json(row) -> dict[str, Any]:
    d = dict(row)
    d["generate_audio"] = bool(row["generate_audio"])
    d["auto_caption"] = bool(row["auto_caption"])
    # The job behind a generation is purged after RETENTION_HOURS, so a job_id
    # alone does not mean there is a thumbnail to fetch. The list used to ask
    # regardless: 5,297 poster 404s in the 72h before 2026-09-30.
    job = row["job_id"] and store.db().execute(
        "SELECT poster_path FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
    d["has_poster"] = bool(job and job["poster_path"])
    return d


def _require_google(user: sqlite3.Row) -> None:
    if _google_row(user["id"]) is None:
        raise HTTPException(status_code=400, detail={
            "error": "link your Google Cloud account first",
            "hint": "Settings → Google Cloud. Generation bills to your own project."})


def _pick_model(payload: dict) -> dict[str, Any]:
    m = store.model(str(payload.get("model_id", "")))
    if m is None or not m["enabled"]:
        raise HTTPException(status_code=400, detail="pick a model from the list")
    return m


def _generation_options(payload: dict, m: dict[str, Any]) -> dict[str, Any]:
    """Validate everything a generation needs besides its prompt.

    Shared by the single composer and by batch generation, so a batch can never
    accept a combination the single path rejects — the two used to be one block
    of code and would have drifted the first time a model gained a resolution.
    """
    # An empty list means the model chooses for itself — Omni Flash takes no
    # length, shape or resolution at all, so there is nothing to validate and
    # nothing to send. `max_seconds` is only used to price it.
    fixed = not m["durations"]
    try:
        duration = int(payload.get("duration_seconds")
                       or (m["max_seconds"] if fixed else m["durations"][-1]))
    except (TypeError, ValueError):
        # A non-numeric duration is a bad request, not a server fault. Left
        # uncaught this was the one field in the composer that could 500.
        raise HTTPException(status_code=400, detail="length must be a number of seconds")
    if m["durations"] and duration not in m["durations"]:
        raise HTTPException(status_code=400, detail={
            "error": f"{m['label']} does not do {duration}s clips",
            "hint": f"It supports {', '.join(str(d) for d in m['durations'])} seconds."})

    aspect = str(payload.get("aspect_ratio") or "9:16")
    if m["aspect_ratios"] and aspect not in m["aspect_ratios"]:
        raise HTTPException(status_code=400, detail=f"{m['label']} cannot do {aspect}")
    resolution = str(payload.get("resolution")
                     or (m["resolutions"][0] if m["resolutions"] else ""))
    if m["resolutions"] and resolution not in m["resolutions"]:
        raise HTTPException(status_code=400, detail=f"{m['label']} cannot do {resolution}")

    audio = bool(payload.get("generate_audio", m["audio"]))
    if audio and not m["audio"]:
        raise HTTPException(status_code=400, detail={
            "error": f"{m['label']} does not generate audio",
            "hint": "Without speech there is nothing for the captions step to "
                    "transcribe. Choose a model with audio, or turn captions off."})

    return {
        "duration": duration, "aspect": aspect, "resolution": resolution,
        "audio": audio,
        "person_generation": str(payload.get("person_generation") or "allow_adult"),
        "auto_caption": bool(payload.get("auto_caption", True)),
        "negative_prompt": str(payload.get("negative_prompt", ""))[:1000] or None,
        "seed": payload.get("seed"),
    }


@app.post("/api/generations")
async def create_generation(payload: dict = Body(...),
                            user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    _require_google(user)
    m = _pick_model(payload)

    prompt = str(payload.get("prompt", "")).strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="describe the reel you want")
    opts = _generation_options(payload, m)
    duration, aspect, resolution = opts["duration"], opts["aspect"], opts["resolution"]
    audio = opts["audio"]

    asset_id = payload.get("asset_id") or None
    if asset_id:
        if store.row_for_user("library_assets", asset_id, user) is None:
            raise HTTPException(status_code=404, detail="no such photo")
        if not m["supports_image"]:
            raise HTTPException(status_code=400,
                                detail=f"{m['label']} cannot take a reference photo")
    text_id = payload.get("text_id") or None
    if text_id and store.row_for_user("library_texts", text_id, user) is None:
        raise HTTPException(status_code=404, detail="no such text")

    gen_id = store.new_id()
    now = time.time()
    store.db().execute(
        """
        INSERT INTO generations (id, workspace_id, user_id, model_id, prompt_text,
            negative_prompt, text_id, asset_id, aspect_ratio, duration_seconds,
            resolution, generate_audio, person_generation, seed, auto_caption,
            status, est_cost_usd, created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'queued', ?, ?, ?)
        """,
        (gen_id, ws, user["id"], m["id"], prompt[:4000],
         str(payload.get("negative_prompt", ""))[:1000] or None, text_id, asset_id,
         aspect, duration, resolution, 1 if audio else 0,
         str(payload.get("person_generation") or "allow_adult"),
         payload.get("seed"), 1 if payload.get("auto_caption", True) else 0,
         store.estimate_cost(m, duration, audio), now, now))
    store.db().commit()
    generate.enqueue(gen_id)
    return {"id": gen_id, "est_cost_usd": store.estimate_cost(m, duration, audio)}


@app.get("/api/generations")
async def list_generations(workspace_id: str = "", limit: int = 24, offset: int = 0,
                           user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    total = store.db().execute(
        "SELECT COUNT(*) n FROM generations WHERE workspace_id=?", (ws,)).fetchone()["n"]
    rows = store.db().execute(
        "SELECT * FROM generations WHERE workspace_id=? "
        "ORDER BY created_at DESC LIMIT ? OFFSET ?", (ws, limit, offset)).fetchall()
    spend = store.db().execute(
        "SELECT COALESCE(SUM(est_cost_usd),0) s FROM generations "
        "WHERE workspace_id=? AND status NOT IN ('failed','cancelled')",
        (ws,)).fetchone()["s"]
    return {"generations": [_generation_json(r) for r in rows], "total": total,
            "limit": limit, "offset": offset, "spend_usd": round(spend, 2),
            "workspace_id": ws}


@app.get("/api/generations/{gen_id}")
async def get_generation(gen_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("generations", gen_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such generation")
    return _generation_json(row)


@app.post("/api/generations/{gen_id}/retry")
async def retry_generation(gen_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("generations", gen_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such generation")
    if row["status"] not in ("failed", "cancelled"):
        raise HTTPException(status_code=400, detail="that one has not failed")
    store.db().execute(
        "UPDATE generations SET status='queued', error=NULL, error_hint=NULL, "
        "operation_name=NULL, gcs_uri=NULL, updated_at=? WHERE id=?",
        (time.time(), gen_id))
    store.db().commit()
    generate.enqueue(gen_id)
    return {"ok": True}


@app.delete("/api/generations/{gen_id}")
async def delete_generation(gen_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("generations", gen_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such generation")
    store.db().execute("DELETE FROM generations WHERE id=?", (gen_id,))
    store.db().commit()
    return {"ok": True}


# ------------------------------------------------------------ prompt template


@app.get("/api/template")
async def get_template(user: sqlite3.Row = Depends(auth.current_user)):
    body = prompts.get(user["id"])
    return {"body": body, "is_custom": prompts.is_custom(user["id"]),
            "placeholder": prompts.PLACEHOLDER_TEXT,
            "default": prompts.DEFAULT_TEMPLATE,
            "max_length": prompts.MAX_TEMPLATE}


@app.put("/api/template")
async def put_template(payload: dict = Body(...),
                       user: sqlite3.Row = Depends(auth.current_user)):
    try:
        body = prompts.save(user["id"], str(payload.get("body", "")))
    except prompts.TemplateError as exc:
        raise HTTPException(status_code=400, detail={
            "error": str(exc),
            "hint": f"The template is the whole prompt; {prompts.PLACEHOLDER_TEXT} "
                    "marks the one spot each voice-over is written into."})
    return {"body": body, "is_custom": True}


@app.delete("/api/template")
async def reset_template(user: sqlite3.Row = Depends(auth.current_user)):
    return {"body": prompts.reset(user["id"]), "is_custom": False}


# ---- per-workspace templates ----
#
# A workspace is usually a client or a campaign, so most inherit one house style
# while the odd one differs. Resolution order is workspace → account → built-in;
# `prompts.resolve` owns it and reports which one won.


@app.get("/api/workspaces/{ws_id}/template")
async def get_workspace_template(ws_id: str,
                                 user: sqlite3.Row = Depends(auth.current_user)):
    if store.owned_workspace(user, ws_id) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    body, source = prompts.resolve(user["id"], ws_id)
    return {"body": body, "source": source,
            "own": source == prompts.WORKSPACE,
            "account_body": prompts.get(user["id"]),
            "placeholder": prompts.PLACEHOLDER_TEXT,
            "max_length": prompts.MAX_TEMPLATE}


@app.put("/api/workspaces/{ws_id}/template")
async def put_workspace_template(ws_id: str, payload: dict = Body(...),
                                 user: sqlite3.Row = Depends(auth.current_user)):
    if store.owned_workspace(user, ws_id) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    try:
        body = prompts.save_for_workspace(ws_id, str(payload.get("body", "")))
    except prompts.TemplateError as exc:
        raise HTTPException(status_code=400, detail={
            "error": str(exc),
            "hint": f"The template is the whole prompt; {prompts.PLACEHOLDER_TEXT} "
                    "marks the one spot each voice-over is written into."})
    return {"body": body, "source": prompts.WORKSPACE, "own": True}


@app.delete("/api/workspaces/{ws_id}/template")
async def clear_workspace_template(ws_id: str,
                                   user: sqlite3.Row = Depends(auth.current_user)):
    """Stop overriding — inherit the account template again."""
    if store.owned_workspace(user, ws_id) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    prompts.clear_for_workspace(ws_id)
    body, source = prompts.resolve(user["id"], ws_id)
    return {"body": body, "source": source, "own": False}


@app.post("/api/template/preview")
async def preview_template(payload: dict = Body(...),
                           user: sqlite3.Row = Depends(auth.current_user)):
    """Exactly what Veo would be sent, for one voice-over. The composer shows
    this so the substitution is visible before anything is paid for."""
    body = payload.get("body")
    ws = payload.get("workspace_id") or None
    if ws and store.owned_workspace(user, ws) is None:
        raise HTTPException(status_code=404, detail="no such workspace")
    template = str(body) if isinstance(body, str) and body.strip() \
        else prompts.get(user["id"], ws)
    spoken = str(payload.get("voiceover", "")).strip()
    if not spoken:
        vo_id = payload.get("voiceover_id")
        row = store.row_for_user("library_texts", vo_id, user) if vo_id else None
        spoken = (row["body"] if row else "") or "…the voice-over goes here…"
    try:
        return {"prompt": prompts.render(template, spoken)}
    except prompts.TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --------------------------------------------------------- batch generation
#
# A batch is a `batch_id` on ordinary generation rows, so everything the single
# path already does — the queue, the per-user cap, resume-on-boot, retry, the
# cost estimate — applies to four hundred of them for free. See batches.py.


def _batch_inputs(payload: dict) -> tuple[list[str] | None, list[str] | None]:
    """Explicit selections, or None for "take the unused ones in order"."""
    def ids(key: str) -> list[str] | None:
        raw = payload.get(key)
        if raw is None:
            return None
        if isinstance(raw, str):
            raw = [p for p in raw.split(",") if p.strip()]
        if not isinstance(raw, list):
            raise HTTPException(status_code=400, detail=f"{key} must be a list of ids")
        return [str(x).strip() for x in raw if str(x).strip()]

    return ids("image_ids"), ids("voice_ids")


@app.post("/api/batches/plan")
async def plan_batch(payload: dict = Body(...),
                     user: sqlite3.Row = Depends(auth.current_user)):
    """What a batch would do, costed, without queueing anything."""
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    image_ids, voice_ids = _batch_inputs(payload)
    planned = batches.plan(ws, image_ids=image_ids, voice_ids=voice_ids)
    n = len(planned["pairs"])
    out = {"count": n, "summary": batches.describe(planned),
           "images_available": planned["images_available"],
           "voices_available": planned["voices_available"],
           "leftover_images": planned["leftover_images"],
           "leftover_voices": planned["leftover_voices"],
           "capped": planned["capped"], "max_pairs": batches.MAX_PAIRS}
    m = store.model(str(payload.get("model_id", "")))
    if m:
        opts = _generation_options(payload, m)
        each = store.estimate_cost(m, opts["duration"], opts["audio"])
        out["est_cost_each"] = each
        out["est_cost_usd"] = round(each * n, 2)
    return out


@app.post("/api/batches")
async def start_batch(payload: dict = Body(...),
                      user: sqlite3.Row = Depends(auth.current_user)):
    """Queue every pair at once. The background workers take it from here — the
    browser can be closed and the run carries on."""
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    _require_google(user)
    m = _pick_model(payload)
    if not m["supports_image"]:
        raise HTTPException(status_code=400, detail={
            "error": f"{m['label']} cannot take a reference image",
            "hint": "Batches pair an image with a voice-over, so pick a model "
                    "that accepts one."})
    opts = _generation_options(payload, m)
    image_ids, voice_ids = _batch_inputs(payload)

    try:
        result = batches.create(user_id=user["id"], workspace_id=ws, model=m,
                                options=opts, image_ids=image_ids, voice_ids=voice_ids)
    except batches.BatchError as exc:
        raise HTTPException(status_code=400, detail=exc.as_dict())

    for gen_id in result["generation_ids"]:
        generate.enqueue(gen_id)
    print(f"[batch] {result['batch_id']} queued {result['count']} pair(s) "
          f"in {ws} for {user['email']}", flush=True)
    return {"batch_id": result["batch_id"], "count": result["count"],
            "est_cost_usd": result["est_cost_usd"],
            "summary": batches.describe(result["plan"])}


@app.get("/api/batches")
async def list_batches(workspace_id: str = "", limit: int = 5, offset: int = 0,
                       user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    return {**batches.progress(ws, limit, offset), "workspace_id": ws}


@app.post("/api/batches/{batch_id}/cancel")
async def cancel_batch(batch_id: str, workspace_id: str = "",
                       user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    n = batches.cancel(ws, batch_id)
    print(f"[batch] {batch_id} cancelled {n} queued pair(s)", flush=True)
    return {"cancelled": n,
            "note": "Anything already sent to Vertex is left to finish — it is "
                    "billed either way."}


@app.post("/api/batches/{batch_id}/retry")
async def retry_batch(batch_id: str, workspace_id: str = "",
                      user: sqlite3.Row = Depends(auth.current_user)):
    """Re-queue everything in this batch that failed or was cancelled."""
    ws = _resolve_ws(user, workspace_id or None)
    rows = store.db().execute(
        "SELECT id, asset_id, text_id FROM generations WHERE workspace_id=? "
        "AND batch_id=? AND status IN ('failed','cancelled')", (ws, batch_id)).fetchall()
    if not rows:
        raise HTTPException(status_code=400, detail="nothing in that batch to retry")

    conn = store.db()
    with conn:
        conn.executemany(
            "UPDATE generations SET status='queued', error=NULL, error_hint=NULL, "
            "operation_name=NULL, gcs_uri=NULL, updated_at=? WHERE id=?",
            [(time.time(), r["id"]) for r in rows])
    # Put the pair back to unused too, so the library does not go on showing a
    # failure for something that is queued again right now.
    library.reset("images", ws, [r["asset_id"] for r in rows if r["asset_id"]])
    library.reset("voiceovers", ws, [r["text_id"] for r in rows if r["text_id"]])
    for r in rows:
        generate.enqueue(r["id"])
    print(f"[batch] {batch_id} retrying {len(rows)} pair(s)", flush=True)
    return {"retrying": len(rows)}


# ------------------------------------------------------------------ long reels
#
# Several clips cut and joined into one — see longreel.py for how. Two ways in:
# generate the clips from one photo and a script (mode "generate"), or combine
# clips that already exist (mode "combine"). Either way the result is one
# ordinary clip in the list.


def _longreel_for_user(lr_id: str, user: sqlite3.Row) -> sqlite3.Row:
    row = store.row_for_user("longreels", lr_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such long reel")
    return row


def _longreel_editor(payload: dict, user: sqlite3.Row) -> str:
    editor = str(payload.get("editor") or "rules")
    if editor not in longreel.EDITORS:
        raise HTTPException(status_code=400, detail="editor must be rules or gemini")
    if editor == "gemini":
        # Gemini runs in the user's own Google project, like every other model.
        _require_google(user)
    return editor


def _ai_estimate(editor: str) -> float:
    if editor != "gemini":
        return 0.0
    import editor_ai
    return editor_ai.EST_COST_USD


def _combinable(user: sqlite3.Row, ws: str, ids: list[str]) -> list[dict[str, Any]]:
    """The clips, in order, or the first reason one of them cannot be used."""
    if not (longreel.MIN_PARTS <= len(ids) <= longreel.MAX_PARTS):
        raise HTTPException(status_code=400, detail=(
            f"pick between {longreel.MIN_PARTS} and {longreel.MAX_PARTS} clips"))
    parts, total = [], 0.0
    for i, jid in enumerate(ids):
        row = store.job_for_user(jid, user) if JOB_ID_RE.match(str(jid)) else None
        if row is None or row["workspace_id"] != ws:
            raise HTTPException(status_code=404, detail=f"clip {i + 1} is not in this workspace")
        if row["status"] != "done":
            raise HTTPException(status_code=400, detail={
                "error": f"clip {i + 1} ({row['filename']}) is not finished",
                "hint": "Only finished clips can go into a long reel."})
        if not (row["src_path"] and Path(row["src_path"]).exists()):
            raise HTTPException(status_code=410, detail={
                "error": f"clip {i + 1}'s original file is gone",
                "hint": f"Sources are kept for {RETENTION_HOURS:.0f} hours."})
        total += float(row["duration"] or 0)
        parts.append({"id": jid, "text": longreel.spoken_line(jid)})
    if total > longreel.MAX_TOTAL_SECONDS + 1:
        raise HTTPException(status_code=400, detail={
            "error": f"these clips add up to {total:.0f}s",
            "hint": f"A long reel can be at most {longreel.MAX_TOTAL_SECONDS:.0f}s."})
    return parts


@app.post("/api/longreels/split")
async def split_longreel_script(payload: dict = Body(...),
                                user: sqlite3.Row = Depends(auth.current_user)):
    try:
        max_chars = int(payload.get("max_chars") or 130)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="max_chars must be a number")
    segments = longreel.split_script(str(payload.get("text") or "")[:20000], max_chars)
    return {"segments": segments,
            "max_chars": max(40, min(max_chars, longreel.MAX_SEGMENT_CHARS))}


@app.get("/api/longreels")
async def list_longreels(workspace_id: str = "", limit: int = 10, offset: int = 0,
                         user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    return {**longreel.list_for(ws, limit, offset), "workspace_id": ws,
            "ai_est_usd": _ai_estimate("gemini"),
            "limits": {"min_parts": longreel.MIN_PARTS, "max_parts": longreel.MAX_PARTS,
                       "max_seconds": longreel.MAX_TOTAL_SECONDS,
                       "max_chars": longreel.MAX_SEGMENT_CHARS}}


@app.get("/api/longreels/clips")
async def longreel_clips(ids: str = "", user: sqlite3.Row = Depends(auth.current_user)):
    """What the combine dialog shows for each picked clip, spoken line included."""
    out = []
    for jid in _parse_ids(ids)[:longreel.MAX_PARTS * 2]:
        row = store.job_for_user(jid, user)
        if row is None:
            continue
        out.append({"id": jid, "filename": row["filename"], "status": row["status"],
                    "created_at": row["created_at"],
                    "duration": row["duration"], "has_poster": bool(row["poster_path"]),
                    "has_source": bool(row["src_path"] and Path(row["src_path"]).exists()),
                    "line": longreel.spoken_line(jid)})
    return {"clips": out}


@app.post("/api/longreels")
async def create_longreel(payload: dict = Body(...),
                          user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    mode = str(payload.get("mode") or "")
    editor = _longreel_editor(payload, user)
    options = longreel.clean_options(payload.get("options"))

    if mode == "combine":
        raw_ids = payload.get("job_ids")
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="job_ids must be a list")
        parts = _combinable(user, ws, [str(x) for x in raw_ids])
        title = (str(payload.get("title") or "").strip()
                 or longreel._title(parts[0]["text"], f"{len(parts)} clips"))
        lr_id = longreel.create(user_id=user["id"], workspace_id=ws, kind="combine",
                                parts=parts, editor=editor, options=options, title=title,
                                status="queued", est_cost_usd=_ai_estimate(editor))
        longreel.enqueue(lr_id)
        print(f"[longreel] {lr_id}: combine {len(parts)} clip(s) in {ws} "
              f"({editor}) for {user['email']}", flush=True)
        return {"id": lr_id, "status": "queued"}

    if mode != "generate":
        raise HTTPException(status_code=400, detail="mode must be generate or combine")

    _require_google(user)
    m = _pick_model(payload)
    if not m["supports_image"]:
        raise HTTPException(status_code=400, detail={
            "error": f"{m['label']} cannot take a reference photo",
            "hint": "A long reel keeps one person in every clip, so it needs a model "
                    "that starts from a photo."})
    # The clips are never captioned one by one: only the finished reel is. The
    # reel is cut at 720x1280, so the clips are made to match: a 16:9 clip would
    # be letterboxed and 1080p would be paid for and thrown away. Speech is the
    # whole point of the format, so audio is not optional.
    opts = _generation_options({
        **payload, "auto_caption": False, "aspect_ratio": "9:16", "generate_audio": True,
        "resolution": "720p" if "720p" in m["resolutions"] else payload.get("resolution"),
    }, m)

    photo_id = str(payload.get("photo_id") or "")
    if not photo_id or store.row_for_user("library_assets", photo_id, user) is None:
        raise HTTPException(status_code=404, detail="choose the photo of the person speaking")

    raw_segments = payload.get("segments")
    if not isinstance(raw_segments, list):
        raise HTTPException(status_code=400, detail="segments must be a list of lines")
    segments = [" ".join(str(x).split()) for x in raw_segments]
    segments = [x for x in segments if x]
    if not (longreel.MIN_PARTS <= len(segments) <= longreel.MAX_PARTS):
        raise HTTPException(status_code=400, detail=(
            f"a long reel needs between {longreel.MIN_PARTS} and {longreel.MAX_PARTS} lines"))
    too_long = [i + 1 for i, x in enumerate(segments) if len(x) > longreel.MAX_SEGMENT_CHARS]
    if too_long:
        raise HTTPException(status_code=400, detail={
            "error": f"line {too_long[0]} is too long for one clip",
            "hint": "Split it, or lower the characters-per-clip and split again."})
    if len(segments) * opts["duration"] > longreel.MAX_TOTAL_SECONDS:
        raise HTTPException(status_code=400, detail={
            "error": f"{len(segments)} clips of {opts['duration']}s is too long",
            "hint": f"A long reel can be at most {longreel.MAX_TOTAL_SECONDS:.0f}s."})

    template, source = prompts.resolve(user["id"], ws)
    try:
        prompts.validate(template)
    except prompts.TemplateError as exc:
        raise HTTPException(status_code=400, detail={
            "error": str(exc),
            "hint": ("This workspace has its own template — fix it in Create → Batch."
                     if source == prompts.WORKSPACE else "Settings → Prompt template.")})

    lr_id = store.new_id()
    now = time.time()
    cost = store.estimate_cost(m, opts["duration"], opts["audio"])
    rows, parts = [], []
    for text in segments:
        gen_id = store.new_id()
        parts.append({"id": gen_id, "text": text})
        rows.append((gen_id, lr_id, ws, user["id"], m["id"], prompts.render(template, text),
                     opts["negative_prompt"], None, photo_id, opts["aspect"],
                     opts["duration"], opts["resolution"], 1 if opts["audio"] else 0,
                     opts["person_generation"], 0, cost, now, now))
    title = (str(payload.get("title") or "").strip()
             or longreel._title(segments[0], f"{len(segments)} clips"))
    # No await between these two writes, so nothing can observe one without the other.
    longreel.create(lr_id=lr_id, user_id=user["id"], workspace_id=ws, kind="generate",
                    parts=parts, editor=editor, options=options, title=title,
                    status="waiting",
                    est_cost_usd=round(cost * len(rows) + _ai_estimate(editor), 2))
    conn = store.db()
    with conn:
        conn.executemany(
            """
            INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id,
                prompt_text, negative_prompt, text_id, asset_id, aspect_ratio,
                duration_seconds, resolution, generate_audio, person_generation,
                auto_caption, status, est_cost_usd, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'queued', ?,?,?)
            """, rows)
    for r in rows:
        generate.enqueue(r[0])
    print(f"[longreel] {lr_id}: generating {len(rows)} clip(s) in {ws} ({editor}) "
          f"for {user['email']}", flush=True)
    return {"id": lr_id, "status": "waiting", "count": len(rows),
            "est_cost_usd": round(cost * len(rows) + _ai_estimate(editor), 2)}


@app.get("/api/longreels/{lr_id}")
async def get_longreel(lr_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    return longreel.as_json(_longreel_for_user(lr_id, user))


@app.post("/api/longreels/{lr_id}/retry")
async def retry_longreel(lr_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = _longreel_for_user(lr_id, user)
    try:
        result = longreel.retry(row)
    except longreel.LongReelError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    for gen_id in result["retrying_clips"]:
        generate.enqueue(gen_id)
    return {"ok": True, **result}


@app.post("/api/longreels/{lr_id}/parts/{gen_id}")
async def rewrite_longreel_part(lr_id: str, gen_id: str, payload: dict = Body(...),
                                user: sqlite3.Row = Depends(auth.current_user)):
    """Rewrite the line of one failed clip and make only that clip again."""
    row = _longreel_for_user(lr_id, user)
    try:
        longreel.rewrite_part(
            row, gen_id, payload.get("text"),
            lambda t: prompts.render(prompts.resolve(user["id"], row["workspace_id"])[0], t))
    except (longreel.LongReelError, prompts.TemplateError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    generate.enqueue(gen_id)
    return {"ok": True}


@app.post("/api/longreels/{lr_id}/reassemble")
async def reassemble_longreel(lr_id: str, payload: dict = Body(default={}),
                              user: sqlite3.Row = Depends(auth.current_user)):
    """Cut the same clips again — another editor, other options — as a new clip.
    The first one stays, so the two can be compared side by side."""
    row = _longreel_for_user(lr_id, user)
    editor = _longreel_editor({"editor": payload.get("editor") or row["editor"]}, user)
    options = longreel.clean_options(payload.get("options") or json.loads(row["options"] or "{}"))
    parts = json.loads(row["parts"] or "[]")
    checked = _combinable(user, row["workspace_id"], [p["id"] for p in parts])
    for p, c in zip(parts, checked):
        c["text"] = p.get("text") or c["text"]
    label = "Gemini" if editor == "gemini" else "free cut"
    new_id = longreel.create(user_id=user["id"], workspace_id=row["workspace_id"],
                             kind="combine", parts=checked, editor=editor, options=options,
                             title=f"{row['title'][:90]} ({label})", status="queued",
                             est_cost_usd=_ai_estimate(editor), source_id=row["id"])
    longreel.enqueue(new_id)
    return {"id": new_id, "status": "queued"}


@app.post("/api/longreels/{lr_id}/cancel")
async def cancel_longreel(lr_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = _longreel_for_user(lr_id, user)
    return {"cancelled_clips": longreel.cancel(row)}


@app.delete("/api/longreels/{lr_id}")
async def delete_longreel(lr_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    """The reel's record goes. Its finished clip, if there is one, is an ordinary
    clip and stays until it is removed from Clips."""
    row = _longreel_for_user(lr_id, user)
    if row["status"] in longreel.ACTIVE or row["status"] == "needs_attention":
        longreel.cancel(row)
    store.db().execute("DELETE FROM longreels WHERE id = ?", (lr_id,))
    store.db().commit()
    return {"ok": True}


# ------------------------------------------------------------------------- admin


@app.get("/api/admin/users", dependencies=[Depends(auth.current_admin)])
async def admin_users():
    rows = store.db().execute(
        "SELECT id, email, name, is_admin, active, must_change, created_at, last_seen_at "
        "FROM users ORDER BY LOWER(email)").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["is_admin"] = bool(r["is_admin"])
        d["active"] = bool(r["active"])
        d["must_change"] = bool(r["must_change"])
        # Counts only. An admin manages accounts, not other people's libraries,
        # so nothing here reveals what is inside a workspace.
        stat = store.db().execute(
            "SELECT COUNT(*) n, "
            "(SELECT COUNT(*) FROM jobs j JOIN workspaces w2 ON w2.id=j.workspace_id "
            " WHERE w2.owner_id=?) clips "
            "FROM workspaces WHERE owner_id=?", (r["id"], r["id"])).fetchone()
        d["workspace_count"] = stat["n"]
        d["clip_count"] = stat["clips"]
        out.append(d)
    return {"users": out}


@app.post("/api/admin/users", dependencies=[Depends(auth.current_admin)])
async def admin_create_user(payload: dict = Body(...)):
    try:
        uid = auth.create_user(
            payload.get("email", ""), payload.get("password", ""),
            payload.get("name", ""), bool(payload.get("is_admin")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"id": uid}


@app.patch("/api/admin/users/{user_id}")
async def admin_update_user(user_id: str, payload: dict = Body(...),
                            admin: sqlite3.Row = Depends(auth.current_admin)):
    row = store.db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such user")

    if "password" in payload:
        try:
            auth.set_password(user_id, payload["password"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        store.db().execute("UPDATE users SET must_change=1 WHERE id=?", (user_id,))
        auth.end_all_sessions(user_id)

    if "active" in payload:
        if user_id == admin["id"] and not payload["active"]:
            raise HTTPException(status_code=400, detail="you cannot deactivate yourself")
        store.db().execute("UPDATE users SET active=? WHERE id=?",
                           (1 if payload["active"] else 0, user_id))
        if not payload["active"]:
            auth.end_all_sessions(user_id)

    if "is_admin" in payload:
        if user_id == admin["id"] and not payload["is_admin"]:
            others = store.db().execute(
                "SELECT COUNT(*) n FROM users WHERE is_admin=1 AND active=1 AND id != ?",
                (user_id,)).fetchone()["n"]
            if not others:
                raise HTTPException(status_code=400,
                                    detail="you are the only admin — promote someone first")
        store.db().execute("UPDATE users SET is_admin=? WHERE id=?",
                           (1 if payload["is_admin"] else 0, user_id))

    if "name" in payload:
        store.db().execute("UPDATE users SET name=? WHERE id=?",
                           (str(payload["name"]).strip()[:80], user_id))
    store.db().commit()
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: str, admin: sqlite3.Row = Depends(auth.current_admin)):
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="you cannot delete yourself")
    row = store.db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such user")

    # Every workspace they own goes with them — there is nobody else it could
    # belong to now that workspaces are not shared.
    removed = 0
    for ws in store.db().execute("SELECT id FROM workspaces WHERE owner_id=?",
                                 (user_id,)).fetchall():
        for job in store.db().execute("SELECT * FROM jobs WHERE workspace_id=?",
                                      (ws["id"],)).fetchall():
            _drop_files(job)
            removed += 1
        store.db().execute("DELETE FROM jobs WHERE workspace_id=?", (ws["id"],))
    store.db().execute("DELETE FROM workspaces WHERE owner_id=?", (user_id,))

    auth.end_all_sessions(user_id)
    store.db().execute("DELETE FROM users WHERE id=?", (user_id,))
    store.db().commit()
    return {"ok": True, "clips_removed": removed}


# --------------------------------------------------------- image generation
#
# A generated image is an ordinary Library asset. That is the whole point: edit
# forty photos with one instruction and they land beside the originals, ready to
# pair with voice-overs exactly as an uploaded picture would be.


def _insert_asset(*, data: bytes, mime: str, workspace_id: str, user_id: str,
                  name: str) -> str:
    """Register bytes from a model as a Library asset. Called by images.py."""
    asset_id = store.new_id()
    ext = {"image/png": ".png", "image/webp": ".webp"}.get(mime, ".jpg")
    dest = LIBRARY_DIR / f"{asset_id}{ext}"
    dest.write_bytes(data)
    try:
        width, height, real_mime = _image_info(dest)
    except Exception:  # noqa: BLE001 — a model that returns something odd should
        dest.unlink(missing_ok=True)   # not leave a half-registered row behind
        raise
    store.db().execute(
        "INSERT INTO library_assets (id, workspace_id, user_id, filename, path, "
        "mime, width, height, bytes, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (asset_id, workspace_id, user_id, name, str(dest), real_mime, width, height,
         len(data), library.UNUSED, time.time()))
    store.db().commit()
    return asset_id


def _image_model(payload: dict) -> dict[str, Any]:
    m = store.model(str(payload.get("model_id", "")))
    if m is None or not m["enabled"] or m.get("kind") != "image":
        raise HTTPException(status_code=400, detail="pick an image model from the list")
    return m


@app.post("/api/images")
async def create_images(payload: dict = Body(...),
                        user: sqlite3.Row = Depends(auth.current_user)):
    """Queue one image, or one instruction applied to many pictures at once.

    `source_ids` turns this into an edit per picture — which is the common case,
    and the reason it takes a list rather than making you click forty times.
    """
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    _require_google(user)
    m = _image_model(payload)

    prompt = str(payload.get("prompt", "")).strip()
    if not prompt:
        raise HTTPException(status_code=400,
                            detail="say what to make, or what to change")

    aspect = str(payload.get("aspect_ratio") or "9:16")
    size = str(payload.get("image_size") or "1K")
    if aspect not in gcloud.IMAGE_ASPECTS:
        raise HTTPException(status_code=400, detail=f"{m['label']} cannot do {aspect}")
    if size not in gcloud.IMAGE_SIZES:
        raise HTTPException(status_code=400, detail=f"{m['label']} cannot do {size}")
    thinking = str(payload.get("thinking_level") or "MINIMAL").upper()
    if thinking not in gcloud.THINKING_LEVELS:
        raise HTTPException(
            status_code=400,
            detail=f"thinking must be one of {', '.join(gcloud.THINKING_LEVELS)}")

    raw = payload.get("source_ids")
    if raw is None:
        sources: list[str | None] = [None]              # text to image
    else:
        if isinstance(raw, str):
            raw = [p for p in raw.split(",") if p.strip()]
        chosen = library.owned_ids(library.kind("images"), ws, raw or [])
        if not chosen:
            raise HTTPException(status_code=400, detail={
                "error": "none of those pictures are in this workspace",
                "hint": "Tick the ones to edit under Library → Images."})
        if len(chosen) > images.MAX_BATCH:
            raise HTTPException(
                status_code=400,
                detail=f"{len(chosen)} at once is too many; {images.MAX_BATCH} is the limit")
        sources = list(chosen)

    each = round(m.get("usd_per_image") or 0, 4)
    batch_id = store.new_id() if len(sources) > 1 else None
    now = time.time()
    rows = [(store.new_id(), batch_id, ws, user["id"], m["id"], prompt[:4000], src,
             aspect, size, "image/jpeg", thinking, each, now, now) for src in sources]
    conn = store.db()
    with conn:
        conn.executemany(
            "INSERT INTO image_gens (id, batch_id, workspace_id, user_id, model_id, "
            "prompt_text, source_asset_id, aspect_ratio, image_size, mime_type, "
            "thinking_level, status, est_cost_usd, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'queued', ?,?,?)", rows)
    for r in rows:
        images.enqueue(r[0])
    print(f"[image] {user['email']} queued {len(rows)} in {ws} "
          f"({'edit' if sources[0] else 'from text'})", flush=True)
    return {"queued": len(rows), "batch_id": batch_id,
            "est_cost_usd": round(each * len(rows), 2),
            "ids": [r[0] for r in rows]}


@app.get("/api/images")
async def list_images(workspace_id: str = "", limit: int = 24, offset: int = 0,
                      user: sqlite3.Row = Depends(auth.current_user)):
    ws = _resolve_ws(user, workspace_id or None)
    return {**images.progress(ws, limit, offset), "workspace_id": ws}


@app.post("/api/images/{gen_id}/retry")
async def retry_image(gen_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    row = store.row_for_user("image_gens", gen_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such image")
    if row["status"] not in ("failed",):
        raise HTTPException(status_code=400, detail="that one has not failed")
    store.db().execute(
        "UPDATE image_gens SET status='queued', error=NULL, error_hint=NULL, "
        "updated_at=? WHERE id=?", (time.time(), gen_id))
    store.db().commit()
    images.enqueue(gen_id)
    return {"ok": True}


@app.post("/api/images/retry-failed")
async def retry_failed_images(payload: dict = Body(...),
                              user: sqlite3.Row = Depends(auth.current_user)):
    """Put every failed picture in this workspace back on the queue.

    Rate limiting takes out whole batches at once, so recovering them one row at
    a time is not a real option.
    """
    ws = _resolve_ws(user, payload.get("workspace_id") or None)
    rows = store.db().execute(
        "SELECT id FROM image_gens WHERE workspace_id=? AND status='failed'",
        (ws,)).fetchall()
    if not rows:
        raise HTTPException(status_code=400, detail="nothing failed to retry")
    conn = store.db()
    with conn:
        conn.executemany(
            "UPDATE image_gens SET status='queued', error=NULL, error_hint=NULL, "
            "attempts=0, updated_at=? WHERE id=?",
            [(time.time(), r["id"]) for r in rows])
    for r in rows:
        images.enqueue(r["id"])
    print(f"[image] retrying {len(rows)} failed in {ws}", flush=True)
    return {"retrying": len(rows)}


@app.delete("/api/images/{gen_id}")
async def delete_image_gen(gen_id: str, user: sqlite3.Row = Depends(auth.current_user)):
    """Removes the record. The picture it produced stays in the Library — it is
    an asset in its own right by then, and may already have been used."""
    row = store.row_for_user("image_gens", gen_id, user)
    if row is None:
        raise HTTPException(status_code=404, detail="no such image")
    store.db().execute("DELETE FROM image_gens WHERE id=?", (gen_id,))
    store.db().commit()
    return {"ok": True}
