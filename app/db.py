"""Schema, migration and the workspace access rule.

There is one rule and it lives in `visible_workspace_ids`: **a workspace belongs
to exactly one person.** Nobody else can open it — not another member, because
there is no such thing, and not an admin, because "private that an admin can
read" is not private. Every query that touches jobs goes through it, so a job id
on its own is never enough to reach somebody else's clip.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "jobs.db"

_db: sqlite3.Connection | None = None


def new_id() -> str:
    return secrets.token_hex(8)


def db() -> sqlite3.Connection:
    assert _db is not None, "database not initialised"
    return _db


# ------------------------------------------------------------------- job table

JOB_COLUMNS = {
    "id": "TEXT PRIMARY KEY",
    "filename": "TEXT NOT NULL",
    "workspace_id": "TEXT",
    "user_id": "TEXT",
    "src_path": "TEXT",
    "audio_path": "TEXT",
    "out_path": "TEXT",
    "poster_path": "TEXT",
    "status": "TEXT NOT NULL",
    "error": "TEXT",
    "width": "INTEGER",
    "height": "INTEGER",
    "duration": "REAL",
    "acodec": "TEXT",
    "caption_count": "INTEGER",
    # The word array the last render was built from, as JSON: [{text,start,end}].
    # Whisper's own output for a first pass, the hand-corrected version after an
    # edit. About 1 KB for a 10s clip, and it is the whole reason a misheard word
    # can be fixed without paying to transcribe the clip again.
    "words": "TEXT",
    "language": "TEXT",
    # Set the first time somebody edits the captions by hand. Only the list uses
    # it, to mark a clip as no longer being purely what Whisper heard.
    "edited_at": "REAL",
    "render_seconds": "REAL",
    "out_bytes": "INTEGER",
    "downloaded_at": "REAL",
    # Set on the one clip a long reel produces (see longreel.py). The clip is an
    # ordinary job in every other respect.
    "longreel_id": "TEXT",
    # The look its captions are burned in (caption_styles.py). NULL = classic,
    # which is what every clip made before styles existed has.
    "caption_style": "TEXT",
    "created_at": "REAL NOT NULL",
    "updated_at": "REAL NOT NULL",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT,
    pw_hash       TEXT NOT NULL,
    pw_salt       TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    must_change   INTEGER NOT NULL DEFAULT 1,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    REAL NOT NULL,
    last_seen_at  REAL
);

-- Tokens are stored hashed. A dump of this table hands over no live session.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

CREATE TABLE IF NOT EXISTS workspaces (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'custom',    -- vestigial; every workspace is equal now
    owner_id    TEXT NOT NULL,
    caption_style TEXT,                             -- new clips' style; NULL = classic
    created_at  REAL NOT NULL,
    created_by  TEXT
);
CREATE INDEX IF NOT EXISTS ws_owner ON workspaces (owner_id);

-- One linked Google Cloud account per user. The key is sealed by secretbox and
-- bound to the user id, so a row lifted onto another account will not open.
CREATE TABLE IF NOT EXISTS google_accounts (
    user_id         TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL,
    location        TEXT NOT NULL DEFAULT 'us-central1',
    bucket          TEXT NOT NULL,
    -- Who the credential is: a robot's address for a service account key, the
    -- person's own address for an ADC login. Display only.
    client_email    TEXT NOT NULL,
    -- 'service_account' | 'authorized_user'. Decides whether calls carry the
    -- x-goog-user-project header, so it has to survive a restart.
    auth_kind       TEXT NOT NULL DEFAULT 'service_account',
    key_ciphertext  BLOB NOT NULL,
    key_nonce       BLOB NOT NULL,
    status          TEXT NOT NULL DEFAULT 'unchecked',
    last_checked_at REAL,
    last_error      TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);

-- Images. `status` is the batch-pipeline lifecycle: unused → used, or failed.
CREATE TABLE IF NOT EXISTS library_assets (
    id           TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    filename     TEXT NOT NULL,
    path         TEXT NOT NULL,
    thumb_path   TEXT,
    mime         TEXT,
    width        INTEGER,
    height       INTEGER,
    bytes        INTEGER,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS assets_ws ON library_assets (workspace_id, created_at DESC);

-- Voice-overs. Still called `library_texts` because renaming a live table buys
-- nothing and risks everything; the product calls these voice-overs and so do
-- the routes. `body` is the spoken text and is the only content field — `title`
-- is vestigial, kept so older rows migrate in place rather than being dropped.
CREATE TABLE IF NOT EXISTS library_texts (
    id           TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    title        TEXT NOT NULL,
    body         TEXT NOT NULL,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS texts_ws ON library_texts (workspace_id, updated_at DESC);

-- One template per person, holding the whole Veo prompt with a {{Voice-over}}
-- placeholder in it. Per user rather than per workspace: it is edited in
-- Settings, which is a per-user page, and "global" is what it is meant to feel
-- like. See prompts.py.
CREATE TABLE IF NOT EXISTS prompt_templates (
    user_id     TEXT PRIMARY KEY,
    body        TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

-- Seeded from models.json on boot. Prices move; this is data so correcting
-- Google's price list is an edit, not a deploy.
-- The picker and the cost estimate both read this. `api` decides which of the
-- two Google surfaces a model is driven through — they are not alike:
--
--   veo     publishers/google/models/{id}:predictLongRunning, an operation to
--           poll, output written to the user's own GCS bucket
--   gemini  publishers/google/models/{id}:generateContent, one call, video
--           returned in the response body
--
-- `location` overrides the credential's region for models that are not served
-- there. Gemini Omni Flash is `global`-only; Veo is regional and 404s at global.
-- An empty durations/resolutions/aspect_ratios list means "the model decides",
-- which is exactly what Omni Flash does — its video_config takes only a task.
CREATE TABLE IF NOT EXISTS veo_models (
    id              TEXT PRIMARY KEY,
    label           TEXT NOT NULL,
    family          TEXT,
    api             TEXT NOT NULL DEFAULT 'veo',
    location        TEXT,
    usd_per_second  REAL NOT NULL,
    audio           INTEGER NOT NULL DEFAULT 0,
    audio_surcharge REAL NOT NULL DEFAULT 0,
    max_seconds     INTEGER NOT NULL DEFAULT 8,
    durations       TEXT,
    resolutions     TEXT,
    aspect_ratios   TEXT,
    supports_image  INTEGER NOT NULL DEFAULT 1,
    blurb           TEXT,
    sort            INTEGER NOT NULL DEFAULT 0,
    enabled         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS generations (
    id                TEXT PRIMARY KEY,
    workspace_id      TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    model_id          TEXT NOT NULL,
    prompt_text       TEXT NOT NULL,      -- denormalised: history must not shift
    negative_prompt   TEXT,
    text_id           TEXT,
    asset_id          TEXT,
    aspect_ratio      TEXT NOT NULL DEFAULT '9:16',
    duration_seconds  INTEGER NOT NULL DEFAULT 8,
    resolution        TEXT NOT NULL DEFAULT '720p',
    generate_audio    INTEGER NOT NULL DEFAULT 1,
    person_generation TEXT NOT NULL DEFAULT 'allow_adult',
    seed              INTEGER,
    auto_caption      INTEGER NOT NULL DEFAULT 1,
    status            TEXT NOT NULL,
    operation_name    TEXT,
    gcs_uri           TEXT,
    job_id            TEXT,
    est_cost_usd      REAL,
    error             TEXT,
    error_hint        TEXT,
    submitted_at      REAL,
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS gens_ws ON generations (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS gens_status ON generations (status);
"""

# Long reels: several clips cut and joined into one. See longreel.py. Rows are
# small (the clip list, the options, the cut list) and go with the 72h purge.
LONGREEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS longreels (
    id            TEXT PRIMARY KEY,
    workspace_id  TEXT NOT NULL,
    user_id       TEXT NOT NULL,
    title         TEXT NOT NULL,
    kind          TEXT NOT NULL,             -- generate | combine
    parts         TEXT NOT NULL,             -- JSON [{id, text}], in order
    editor        TEXT NOT NULL DEFAULT 'rules',
    options       TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL,
    job_id        TEXT,                      -- the output clip
    timeline      TEXT,                      -- JSON, what each clip measured
    edl           TEXT,                      -- JSON, the cuts that were made
    notes         TEXT,                      -- JSON list of sentences
    ai_cost_usd   REAL,
    est_cost_usd  REAL,
    error         TEXT,
    source_id     TEXT,                      -- the reel this one re-cuts
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS lr_ws ON longreels (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS lr_status ON longreels (status);
"""

# Added after those tables shipped. CREATE TABLE IF NOT EXISTS leaves an existing
# table exactly as it is, so new columns have to be asked for by name — see
# `_add_columns`. Declarations carry no NOT NULL without a DEFAULT, because
# SQLite has to be able to fill the column for every row already there.
LATER_COLUMNS: dict[str, dict[str, str]] = {
    # The batch pipeline's lifecycle, on both halves of a pair.
    "library_assets": {
        "status": "TEXT NOT NULL DEFAULT 'unused'",
        "used_at": "REAL",
        "used_by": "TEXT",          # the generation that consumed it
        "last_error": "TEXT",
    },
    "library_texts": {
        "status": "TEXT NOT NULL DEFAULT 'unused'",
        "used_at": "REAL",
        "used_by": "TEXT",
        "last_error": "TEXT",
    },
    # Which run a generation belongs to, so progress can be counted per batch
    # without a table of its own.
    "generations": {"batch_id": "TEXT"},
    # Added when Gemini Omni Flash arrived alongside the Veo models.
    "veo_models": {"api": "TEXT NOT NULL DEFAULT 'veo'", "location": "TEXT",
                   "kind": "TEXT NOT NULL DEFAULT 'video'",
                   "usd_per_image": "REAL NOT NULL DEFAULT 0"},
    # A workspace can carry its own prompt template. NULL means "use mine",
    # which is what every existing workspace means by having no value here.
    # prompt_template: see prompts.py. caption_style: the style new clips in
    # the workspace get (caption_styles.py); NULL = classic.
    "workspaces": {"prompt_template": "TEXT", "caption_style": "TEXT"},
    # How many times a 429 has bounced this one. See images.py.
    "image_gens": {"attempts": "INTEGER NOT NULL DEFAULT 0"},
}

LATER_INDEXES = [
    # Every library list and every counter filters on these two together.
    "CREATE INDEX IF NOT EXISTS assets_status ON library_assets (workspace_id, status)",
    "CREATE INDEX IF NOT EXISTS texts_status ON library_texts (workspace_id, status)",
    "CREATE INDEX IF NOT EXISTS gens_batch ON generations (batch_id)",
    # Pairing reads the oldest unused rows first; this is the index for it.
    "CREATE INDEX IF NOT EXISTS assets_pair ON library_assets (workspace_id, status, created_at)",
    "CREATE INDEX IF NOT EXISTS texts_pair ON library_texts (workspace_id, status, created_at)",
]


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """Bring an existing table up to date, column by column.

    The jobs table has always done this inline; everything else was created with
    CREATE TABLE IF NOT EXISTS and therefore silently keeps whatever shape it
    had on the day it was made. Adding a column to the CREATE statement alone
    would work on a fresh box and do nothing at all on this one.
    """
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not have:
        return                      # table does not exist yet; SCHEMA will make it
    for name, decl in columns.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            print(f"[migrate] {table}.{name} added", flush=True)


def _migrate_to_owned(conn: sqlite3.Connection) -> None:
    """Workspaces used to be shareable. Give every orphaned one an owner before
    the ownership rule starts being enforced, or its clips become unreachable."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(workspaces)")}
    if not cols:
        return

    has_members = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_members'"
    ).fetchone()

    for row in conn.execute("SELECT * FROM workspaces WHERE owner_id IS NULL OR owner_id = ''"):
        owner = row["created_by"] if "created_by" in cols else None
        if not owner and has_members:
            m = conn.execute(
                "SELECT user_id FROM workspace_members WHERE workspace_id=? ORDER BY added_at",
                (row["id"],)).fetchone()
            owner = m["user_id"] if m else None
        if not owner:
            a = conn.execute(
                "SELECT id FROM users WHERE is_admin=1 AND active=1 ORDER BY created_at"
            ).fetchone()
            owner = a["id"] if a else None
        if owner:
            conn.execute("UPDATE workspaces SET owner_id=?, kind='custom' WHERE id=?",
                         (owner, row["id"]))
            print(f"[migrate] workspace {row['name']!r} now owned by {owner}", flush=True)
        else:
            print(f"[migrate] workspace {row['name']!r} has no possible owner — left alone",
                  flush=True)

    if has_members:
        conn.execute("DROP TABLE workspace_members")
        print("[migrate] dropped workspace_members; sharing is gone", flush=True)


def init() -> sqlite3.Connection:
    global _db
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        + ", ".join(f"{n} {d}" for n, d in JOB_COLUMNS.items()) + ")")
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    for name, decl in JOB_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl.replace(' NOT NULL', '')}")

    # Every statement is IF NOT EXISTS, so an existing workspaces table (which
    # predates NOT NULL on owner_id) is simply left as it is and then migrated.
    conn.executescript(SCHEMA)
    conn.executescript(IMAGE_SCHEMA)
    conn.executescript(LONGREEL_SCHEMA)
    _migrate_to_owned(conn)

    # CREATE TABLE IF NOT EXISTS leaves an older google_accounts alone, so a box
    # that linked an account before ADC support existed needs the column added.
    # The default is right for those rows: they can only be service account keys.
    google_cols = {r["name"] for r in conn.execute("PRAGMA table_info(google_accounts)")}
    if "auth_kind" not in google_cols:
        conn.execute("ALTER TABLE google_accounts ADD COLUMN auth_kind TEXT "
                     "NOT NULL DEFAULT 'service_account'")
        print("[migrate] google_accounts.auth_kind added", flush=True)

    # Same reason, for every table that has grown a column since it shipped.
    for table, columns in LATER_COLUMNS.items():
        _add_columns(conn, table, columns)
    for statement in LATER_INDEXES:
        conn.execute(statement)

    conn.execute("CREATE INDEX IF NOT EXISTS jobs_ws ON jobs (workspace_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status)")
    conn.execute("CREATE INDEX IF NOT EXISTS ws_owner ON workspaces (owner_id)")
    conn.commit()
    _db = conn
    seed_models(conn, Path(__file__).parent / "models.json")
    return conn


# ------------------------------------------------------------------ workspaces


def first_workspace(user_id: str) -> sqlite3.Row | None:
    """Nothing is created automatically — a new account starts with none and
    names its own."""
    return db().execute(
        "SELECT * FROM workspaces WHERE owner_id=? ORDER BY created_at LIMIT 1",
        (user_id,)).fetchone()


def create_workspace(user_id: str, name: str, kind: str = "custom") -> str:
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("give it a name")
    ws_id = new_id()
    db().execute(
        "INSERT INTO workspaces (id, name, kind, owner_id, created_at, created_by) "
        "VALUES (?,?,?,?,?,?)", (ws_id, name, kind, user_id, time.time(), user_id))
    db().commit()
    return ws_id


def visible_workspace_ids(user: sqlite3.Row) -> list[str]:
    """The whole access rule. Ownership, and nothing else — no membership, no
    admin override."""
    return [r["id"] for r in db().execute(
        "SELECT id FROM workspaces WHERE owner_id = ?", (user["id"],))]


BUSY_STATUSES = ("uploading", "preparing", "queued", "transcribing",
                 "queued_render", "rendering", "combining", "editing")


def list_workspaces(user: sqlite3.Row) -> list[dict[str, Any]]:
    """Each workspace carries its own counts, so the picker can show what is
    happening inside without opening it."""
    busy = ",".join(f"'{s}'" for s in BUSY_STATUSES)
    rows = db().execute(
        f"""
        SELECT w.*,
          (SELECT COUNT(*) FROM jobs j WHERE j.workspace_id = w.id) clips,
          (SELECT COUNT(*) FROM jobs j WHERE j.workspace_id = w.id
             AND j.status IN ({busy})) busy,
          (SELECT COUNT(*) FROM jobs j WHERE j.workspace_id = w.id
             AND j.status = 'done' AND j.downloaded_at IS NULL) ready,
          (SELECT COUNT(*) FROM jobs j WHERE j.workspace_id = w.id
             AND j.status = 'failed') failed,
          (SELECT MAX(j.created_at) FROM jobs j WHERE j.workspace_id = w.id) last_at
        FROM workspaces w WHERE w.owner_id = ?
        ORDER BY LOWER(w.name)
        """, (user["id"],)).fetchall()
    return [{"id": r["id"], "name": r["name"], "clips": r["clips"], "busy": r["busy"],
             "ready": r["ready"], "failed": r["failed"], "last_at": r["last_at"]}
            for r in rows]


def owned_workspace(user: sqlite3.Row, workspace_id: str) -> sqlite3.Row | None:
    return db().execute("SELECT * FROM workspaces WHERE id=? AND owner_id=?",
                        (workspace_id, user["id"])).fetchone()


def can_use_workspace(user: sqlite3.Row, workspace_id: str) -> bool:
    return owned_workspace(user, workspace_id) is not None


def job_for_user(job_id: str, user: sqlite3.Row) -> sqlite3.Row | None:
    """Fetch a job only if it sits in a workspace this user owns."""
    return db().execute(
        "SELECT j.* FROM jobs j JOIN workspaces w ON w.id = j.workspace_id "
        "WHERE j.id = ? AND w.owner_id = ?", (job_id, user["id"])).fetchone()


def row_for_user(table: str, row_id: str, user: sqlite3.Row) -> sqlite3.Row | None:
    """The same ownership join for anything else keyed by workspace. `table` is
    never user input — it is only ever called with a literal from this module."""
    assert table in ("library_assets", "library_texts", "generations", "image_gens",
                     "longreels")
    return db().execute(
        f"SELECT t.* FROM {table} t JOIN workspaces w ON w.id = t.workspace_id "
        f"WHERE t.id = ? AND w.owner_id = ?", (row_id, user["id"])).fetchone()


# ------------------------------------------------------------- model catalogue


def seed_models(conn: sqlite3.Connection, path: Path) -> None:
    """Upsert the catalogue on boot. Prices and availability change often, so
    editing models.json and restarting is the intended way to correct them.
    `enabled` is left alone once set, so an operator can hide a model without
    the seed turning it back on.

    The file is authoritative about which models *exist*, so anything it no
    longer lists is dropped. Without that, correcting a model id — which is how
    Google's preview names turn into GA ones — would leave the old row in place
    and put two identical-looking cards in the picker, one of which 404s."""
    import json

    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    listed = [m["id"] for m in data.get("models", [])]
    if listed:
        gone = [r["id"] for r in conn.execute(
            "SELECT id FROM veo_models WHERE id NOT IN "
            f"({','.join('?' * len(listed))})", listed)]
        for model_id in gone:
            conn.execute("DELETE FROM veo_models WHERE id=?", (model_id,))
            # Past generations keep their model_id as plain text and still
            # display; only the picker and the cost estimate read this table.
            print(f"[models] dropped {model_id} — no longer in models.json", flush=True)
    for m in data.get("models", []):
        existing = conn.execute("SELECT enabled FROM veo_models WHERE id=?",
                                (m["id"],)).fetchone()
        conn.execute(
            """
            INSERT INTO veo_models (id, label, family, api, location, kind,
                usd_per_second, usd_per_image, audio, audio_surcharge, max_seconds,
                durations, resolutions, aspect_ratios, supports_image, blurb, sort,
                enabled)
            VALUES (:id, :label, :family, :api, :location, :kind, :usd_per_second,
                    :usd_per_image, :audio, :audio_surcharge, :max_seconds,
                    :durations, :resolutions, :aspect_ratios, :supports_image,
                    :blurb, :sort, :enabled)
            ON CONFLICT(id) DO UPDATE SET
                label=excluded.label, family=excluded.family, api=excluded.api,
                location=excluded.location, kind=excluded.kind,
                usd_per_second=excluded.usd_per_second,
                usd_per_image=excluded.usd_per_image, audio=excluded.audio,
                audio_surcharge=excluded.audio_surcharge,
                max_seconds=excluded.max_seconds, durations=excluded.durations,
                resolutions=excluded.resolutions, aspect_ratios=excluded.aspect_ratios,
                supports_image=excluded.supports_image, blurb=excluded.blurb,
                sort=excluded.sort
            """,
            # Defaults so an entry written before these columns existed still seeds.
            {"api": "veo", "location": None, "kind": "video",
             "usd_per_image": 0, **m,
             "enabled": existing["enabled"] if existing else m.get("enabled", 1)})
    conn.commit()


def models(enabled_only: bool = True) -> list[dict[str, Any]]:
    q = "SELECT * FROM veo_models"
    if enabled_only:
        q += " WHERE enabled = 1"
    q += " ORDER BY sort, label"
    out = []
    for r in db().execute(q):
        d = dict(r)
        d["audio"] = bool(r["audio"])
        d["supports_image"] = bool(r["supports_image"])
        d["enabled"] = bool(r["enabled"])
        for key in ("durations", "resolutions", "aspect_ratios"):
            d[key] = [p for p in (r[key] or "").split(",") if p]
        d["durations"] = [int(x) for x in d["durations"]]
        out.append(d)
    return out


def model(model_id: str) -> dict[str, Any] | None:
    return next((m for m in models(enabled_only=False) if m["id"] == model_id), None)


def estimate_cost(m: dict[str, Any], duration: int, generate_audio: bool) -> float:
    """What this generation will cost the user, in their own dollars.

    A model that does not let you choose a duration is billed on whatever it
    decides to make, so `max_seconds` is the honest basis for the estimate
    rather than a length nobody asked for.
    """
    seconds = duration or m.get("max_seconds") or 8
    rate = m["usd_per_second"] + (m["audio_surcharge"] if generate_audio else 0.0)
    return round(rate * seconds, 4)


# ---------------------------------------------------------- image generation

IMAGE_SCHEMA = """
-- Editing and generating stills with Gemini image models. Kept apart from
-- `generations` on purpose: that table is a video pipeline — a long-running
-- operation, a bucket, then the captions pipeline — and none of it applies
-- here. An image finishes in one call and its result is a Library asset, which
-- is what makes it useful: edit a photo, then pair it with a voice-over.
CREATE TABLE IF NOT EXISTS image_gens (
    id              TEXT PRIMARY KEY,
    batch_id        TEXT,
    workspace_id    TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    model_id        TEXT NOT NULL,
    prompt_text     TEXT NOT NULL,
    source_asset_id TEXT,              -- NULL for text-to-image
    aspect_ratio    TEXT NOT NULL DEFAULT '9:16',
    image_size      TEXT NOT NULL DEFAULT '1K',
    mime_type       TEXT NOT NULL DEFAULT 'image/jpeg',
    thinking_level  TEXT NOT NULL DEFAULT 'MINIMAL',
    status          TEXT NOT NULL,
    asset_id        TEXT,              -- the Library asset it produced
    est_cost_usd    REAL,
    error           TEXT,
    error_hint      TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS imggen_ws ON image_gens (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS imggen_status ON image_gens (status);
CREATE INDEX IF NOT EXISTS imggen_batch ON image_gens (batch_id);
"""
