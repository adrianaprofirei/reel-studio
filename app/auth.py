"""Passwords, sessions, and the two separate kinds of caller.

There are exactly two ways in, and they never overlap:

  * the **service token** (CAPTIONS_TOKEN) — n8n only, for the three callbacks
    it makes. It grants no access to anybody's clips.
  * a **user session** — everything a browser touches, scoped to workspaces that
    user owns.

Keeping them apart means the token sitting in an n8n credential cannot be used
to browse the library, and a stolen session cannot drive the pipeline.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from db import db, new_id

SERVICE_TOKEN = os.environ.get("CAPTIONS_TOKEN", "")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
COOKIE_PATH = urlparse(PUBLIC_BASE).path or "/"
COOKIE_NAME = "captions_session"
SESSION_DAYS = 14

EMAIL_RE = re.compile(r"\A[^@\s]+@[^@\s]+\.[^@\s]+\Z")
MIN_PASSWORD = 10

# scrypt at n=2^14 costs ~16 MB and ~60 ms per attempt on this box: slow enough
# to make offline cracking expensive, cheap enough for a 900 MB container.
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32, "maxmem": 64 * 1024 * 1024}


# -------------------------------------------------------------------- passwords


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    return digest.hex(), salt


def verify_password(password: str, pw_hash: str, salt: str) -> bool:
    try:
        candidate, _ = hash_password(password, salt)
    except ValueError:
        return False
    return hmac.compare_digest(candidate, pw_hash)


def password_problem(password: str) -> str | None:
    if len(password or "") < MIN_PASSWORD:
        return f"password must be at least {MIN_PASSWORD} characters"
    if password.strip() != password:
        return "password cannot start or end with a space"
    return None


# --------------------------------------------------------------------- accounts


def create_user(email: str, password: str, name: str = "", is_admin: bool = False,
                must_change: bool = True) -> str:
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("that does not look like an email address")
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    if db().execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise ValueError("an account with that email already exists")

    pw_hash, salt = hash_password(password)
    user_id = new_id()
    db().execute(
        "INSERT INTO users (id, email, name, pw_hash, pw_salt, is_admin, must_change, "
        "active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (user_id, email, name.strip() or email.split("@")[0], pw_hash, salt,
         1 if is_admin else 0, 1 if must_change else 0, time.time()),
    )
    db().commit()
    # No workspace is created for them. They name their own on first sign-in.
    return user_id


def set_password(user_id: str, password: str) -> None:
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    pw_hash, salt = hash_password(password)
    db().execute(
        "UPDATE users SET pw_hash=?, pw_salt=?, must_change=0 WHERE id=?",
        (pw_hash, salt, user_id))
    db().commit()


# --------------------------------------------------------------------- sessions


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db().execute(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
        (_hash_token(token), user_id, now, now + SESSION_DAYS * 86400))
    db().execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
    db().commit()
    return token


def end_session(token: str) -> None:
    db().execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))
    db().commit()


def end_all_sessions(user_id: str) -> None:
    db().execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    db().commit()


def user_for_request(request: Request) -> sqlite3.Row | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    row = db().execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.expires_at > ? AND u.active = 1",
        (_hash_token(token), time.time())).fetchone()
    return row


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax",
        secure=PUBLIC_BASE.startswith("https://"),
        max_age=SESSION_DAYS * 86400, path=COOKIE_PATH)


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)


# ------------------------------------------------------------- request guards


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _same_origin(request: Request) -> bool:
    """SameSite=Lax already blocks cross-site POSTs, but browsers differ and it
    costs nothing to check the origin ourselves."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True  # curl and the like; the session cookie is still required
    host = urlparse(origin).netloc.lower()
    expected = urlparse(PUBLIC_BASE).netloc.lower() if PUBLIC_BASE else ""
    return host in {expected, request.headers.get("host", "").lower(), "127.0.0.1:8088"}


LAST_SEEN_EVERY = 60.0


async def current_user(request: Request) -> sqlite3.Row:
    user = user_for_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to continue")
    if request.method not in SAFE_METHODS and not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin request refused")

    # Throttled, and committed. Writing on every request would mean a write
    # every 1.8s per open tab, and an uncommitted one leaves a transaction open
    # that blocks every other writer on the database.
    now = time.time()
    if now - (user["last_seen_at"] or 0) > LAST_SEEN_EVERY:
        db().execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (now, user["id"]))
        db().commit()
    return user


async def current_admin(request: Request) -> sqlite3.Row:
    user = await current_user(request)
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="admins only")
    return user


async def service_caller(request: Request) -> None:
    """The n8n callbacks. Deliberately cannot read anybody's library."""
    header = request.headers.get("x-captions-token")
    if not SERVICE_TOKEN or not header or not secrets.compare_digest(header, SERVICE_TOKEN):
        raise HTTPException(status_code=401, detail="unauthorized")


# ------------------------------------------------------------- login throttling

_FAILS: dict[str, list[float]] = {}
MAX_FAILS = 8
WINDOW = 900.0


def note_failure(key: str) -> None:
    now = time.time()
    hits = [t for t in _FAILS.get(key, []) if now - t < WINDOW]
    hits.append(now)
    _FAILS[key] = hits


def too_many_failures(key: str) -> bool:
    now = time.time()
    hits = [t for t in _FAILS.get(key, []) if now - t < WINDOW]
    _FAILS[key] = hits
    return len(hits) >= MAX_FAILS


def clear_failures(key: str) -> None:
    _FAILS.pop(key, None)
