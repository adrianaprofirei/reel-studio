"""The two halves of a pair: images and voice-overs.

Both live the same life — **unused → used**, or **failed** — so both are driven
from here rather than from two near-identical piles of SQL. `KINDS` is the only
place that knows which table is which, and every query below is parameterised by
it, so adding a third kind of pairable thing later is a dict entry.

The status is what makes batch generation repeatable: a batch consumes the
oldest unused rows, marks them used when the clip lands, and marks them failed
with the reason when it does not. Nothing is ever deleted by the pipeline, so a
failure is always recoverable by hand.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Iterable

import db as store

UNUSED, USED, FAILED = "unused", "used", "failed"
STATUSES = (UNUSED, USED, FAILED)


class Kind:
    """Everything that differs between an image and a voice-over."""

    def __init__(self, name: str, table: str, label: str, order_by: str):
        self.name = name
        self.table = table
        self.label = label
        self.order_by = order_by


KINDS: dict[str, Kind] = {
    # Pairing is "in order", and for both kinds that means the order they were
    # added — upload order for images, creation order for voice-overs.
    "images": Kind("images", "library_assets", "image", "created_at"),
    "voiceovers": Kind("voiceovers", "library_texts", "voice-over", "created_at"),
}

# Sort options offered to the browser. Whitelisted because they go straight into
# an ORDER BY, which is never a place to interpolate a caller's string.
SORTS: dict[str, str] = {
    "old": "created_at ASC",
    "new": "created_at DESC",
    "name": "filename COLLATE NOCASE ASC",
    "status": "status ASC, created_at ASC",
}


def kind(name: str) -> Kind:
    k = KINDS.get(name)
    if k is None:
        raise ValueError(f"unknown library kind {name!r}")
    return k


# ------------------------------------------------------------------- reading


def _where(k: Kind, workspace_id: str, status: str, q: str) -> tuple[str, list[Any]]:
    where, params = "WHERE workspace_id = ?", [workspace_id]
    if status:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        where += " AND status = ?"
        params.append(status)
    if q:
        # LIKE with an escape, so a search for a literal % or _ finds itself
        # instead of turning into a wildcard.
        column = "filename" if k.name == "images" else "body"
        where += f" AND {column} LIKE ? ESCAPE '\\'"
        params.append("%" + q.replace("\\", "\\\\").replace("%", "\\%")
                      .replace("_", "\\_") + "%")
    return where, params


def counts(k: Kind, workspace_id: str) -> dict[str, int]:
    """One grouped query, not one query per status — this is read on every poll."""
    rows = store.db().execute(
        f"SELECT status, COUNT(*) n FROM {k.table} WHERE workspace_id = ? GROUP BY status",
        (workspace_id,)).fetchall()
    out = {s: 0 for s in STATUSES}
    for r in rows:
        # A row whose status is somehow unrecognised still has to be counted
        # somewhere, or the totals stop adding up and nobody can tell why.
        out[r["status"] if r["status"] in out else UNUSED] += r["n"]
    out["total"] = sum(out[s] for s in STATUSES)
    return out


def page(k: Kind, workspace_id: str, *, status: str = "", q: str = "",
         sort: str = "old", limit: int = 60, offset: int = 0) -> dict[str, Any]:
    """One page of a library, plus the totals the filter bar needs.

    Paged at the database rather than in the browser: a workspace holding a few
    thousand images must cost the same to open as one holding twelve.
    """
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, params = _where(k, workspace_id, status, q)
    order = SORTS.get(sort) or SORTS["old"]
    if k.name != "images" and order.startswith("filename"):
        order = SORTS["old"]        # voice-overs have no filename to sort on

    total = store.db().execute(
        f"SELECT COUNT(*) n FROM {k.table} {where}", params).fetchone()["n"]
    rows = store.db().execute(
        f"SELECT * FROM {k.table} {where} ORDER BY {order}, id LIMIT ? OFFSET ?",
        (*params, limit, offset)).fetchall()
    return {"rows": rows, "total": total, "limit": limit, "offset": offset,
            "counts": counts(k, workspace_id)}


def unused_ids(k: Kind, workspace_id: str, limit: int) -> list[str]:
    """The oldest unused rows, which is what "in order" means for pairing."""
    if limit <= 0:
        return []
    return [r["id"] for r in store.db().execute(
        f"SELECT id FROM {k.table} WHERE workspace_id = ? AND status = ? "
        f"ORDER BY {k.order_by}, id LIMIT ?",
        (workspace_id, UNUSED, limit))]


def all_ids(k: Kind, workspace_id: str, *, status: str = "", q: str = "",
            cap: int = 5000) -> list[str]:
    """Every id the current filter matches, not just the page on screen.

    What "select all" has to mean. Ticking a page at a time is fine for twelve
    pictures and useless for two hundred, which is the size these libraries
    actually reach.
    """
    where, params = _where(k, workspace_id, status, q)
    return [r["id"] for r in store.db().execute(
        f"SELECT id FROM {k.table} {where} ORDER BY {k.order_by}, id LIMIT ?",
        (*params, max(1, int(cap))))]


def owned_ids(k: Kind, workspace_id: str, ids: Iterable[str]) -> list[str]:
    """Filter caller-supplied ids down to the ones really in this workspace,
    keeping the caller's order — which is the order they will be paired in."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    rows = store.db().execute(
        f"SELECT id FROM {k.table} WHERE workspace_id = ? "
        f"AND id IN ({','.join('?' * len(wanted))})",
        (workspace_id, *wanted)).fetchall()
    live = {r["id"] for r in rows}
    return [i for i in wanted if i in live]


# ------------------------------------------------------------------- writing


def _set(k: Kind, row_id: str, **fields: Any) -> None:
    cols = ", ".join(f"{c} = ?" for c in fields)
    store.db().execute(f"UPDATE {k.table} SET {cols} WHERE id = ?",
                       (*fields.values(), row_id))


def mark_used(kind_name: str, row_id: str | None, generation_id: str) -> None:
    if not row_id:
        return
    _set(kind(kind_name), row_id, status=USED, used_at=time.time(),
         used_by=generation_id, last_error=None)
    store.db().commit()


def mark_failed(kind_name: str, row_id: str | None, generation_id: str,
                error: str) -> None:
    """A failure is recorded on the row itself so the library shows *why*.

    It stays selectable: retrying is the normal response to a Veo failure, and a
    row you cannot see or reuse would make the whole batch unrecoverable.
    """
    if not row_id:
        return
    _set(kind(kind_name), row_id, status=FAILED, used_by=generation_id,
         last_error=(error or "generation failed")[:600])
    store.db().commit()


def reset(kind_name: str, workspace_id: str, ids: Iterable[str]) -> int:
    """Put rows back to unused so they can be paired again. The way out of a bad
    batch, and the only status change a person makes by hand."""
    k = kind(kind_name)
    live = owned_ids(k, workspace_id, ids)
    if not live:
        return 0
    store.db().execute(
        f"UPDATE {k.table} SET status = ?, used_at = NULL, used_by = NULL, "
        f"last_error = NULL WHERE id IN ({','.join('?' * len(live))})",
        (UNUSED, *live))
    store.db().commit()
    return len(live)


def row_json(k: Kind, row: sqlite3.Row) -> dict[str, Any]:
    """The shape the browser gets. Never the path — that is the server's alone."""
    d = {c: row[c] for c in row.keys() if c not in ("path", "thumb_path")}
    d.setdefault("status", UNUSED)
    return d
