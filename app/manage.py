"""Command-line administration, for the things you cannot do from the web UI —
notably creating the very first admin, before anyone can sign in.

Run through ../manage.sh, which execs it inside the container.
"""

from __future__ import annotations

import sys
import time

import auth
import db as store


def _usage() -> int:
    print(__doc__)
    print("""commands:
  create-admin <email> <password> [name]   first account, or another admin
  create-user  <email> <password> [name]   ordinary account
  reset-password <email> <password>        set a new starting password
  make-workspace <email> <name>            another workspace for that person
  adopt-orphans <email> [name]             rehome clips that lost their workspace
  list                                     users and their workspaces

Workspaces are private to one person. There is no sharing and no way to grant
somebody access to another account's clips — not from here, not from the UI.
""")
    return 1


def _user(email: str):
    row = store.db().execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
    if row is None:
        raise SystemExit(f"no account for {email}")
    return row


def _workspace(owner_id: str, ref: str):
    row = store.db().execute(
        "SELECT * FROM workspaces WHERE owner_id=? AND (id=? OR LOWER(name)=LOWER(?))",
        (owner_id, ref, ref)).fetchone()
    if row is None:
        raise SystemExit(f"no workspace called {ref!r} for that account")
    return row


def main(argv: list[str]) -> int:
    if not argv:
        return _usage()
    store.init()
    cmd, args = argv[0], argv[1:]

    if cmd in ("create-admin", "create-user"):
        if len(args) < 2:
            return _usage()
        email, password = args[0], args[1]
        name = args[2] if len(args) > 2 else ""
        uid = auth.create_user(email, password, name, is_admin=(cmd == "create-admin"))
        print(f"created {email} ({'admin' if cmd == 'create-admin' else 'member'})")
        print(f"  id: {uid}")
        print("\nThey will be asked to choose their own password on first sign-in,")
        print("then name their first workspace themselves. Nothing is created for them.")

    elif cmd == "reset-password":
        if len(args) < 2:
            return _usage()
        row = _user(args[0])
        auth.set_password(row["id"], args[1])
        store.db().execute("UPDATE users SET must_change=1 WHERE id=?", (row["id"],))
        store.db().commit()
        auth.end_all_sessions(row["id"])
        print(f"password reset for {row['email']}; open sessions ended")

    elif cmd == "make-workspace":
        if len(args) < 2:
            return _usage()
        user = _user(args[0])
        ws_id = store.create_workspace(user["id"], args[1])
        print(f"created {args[1]!r} ({ws_id}) for {user['email']}")

    elif cmd == "adopt-orphans":
        if not args:
            return _usage()
        user = _user(args[0])
        name = args[1] if len(args) > 1 else "Recovered"
        row = store.db().execute(
            "SELECT * FROM workspaces WHERE owner_id=? AND LOWER(name)=LOWER(?)",
            (user["id"], name)).fetchone()
        ws_id = row["id"] if row else store.create_workspace(user["id"], name)
        n = store.db().execute(
            "SELECT COUNT(*) n FROM jobs WHERE workspace_id IS NULL "
            "OR workspace_id NOT IN (SELECT id FROM workspaces)").fetchone()["n"]
        store.db().execute(
            "UPDATE jobs SET workspace_id=? WHERE workspace_id IS NULL "
            "OR workspace_id NOT IN (SELECT id FROM workspaces)", (ws_id,))
        store.db().commit()
        print(f"moved {n} clip(s) into {name!r} for {user['email']}")

    elif cmd == "list":
        for r in store.db().execute("SELECT * FROM users ORDER BY LOWER(email)"):
            flags = ",".join(f for f, on in
                             (("admin", r["is_admin"]), ("disabled", not r["active"]),
                              ("new", r["must_change"])) if on)
            print(f"{r['email']}  {r['name'] or ''}  {'[' + flags + ']' if flags else ''}")
            for w in store.db().execute(
                    "SELECT w.*, (SELECT COUNT(*) FROM jobs j WHERE j.workspace_id=w.id) c "
                    "FROM workspaces w WHERE w.owner_id=? "
                    "ORDER BY LOWER(w.name)", (r["id"],)):
                print(f"     {w['name']:<26} {w['c']:>4} clips")
            if not store.db().execute(
                    "SELECT 1 FROM workspaces WHERE owner_id=?", (r["id"],)).fetchone():
                print("     (no workspaces yet — they make their own)")
            print()
        orphans = store.db().execute(
            "SELECT COUNT(*) n FROM jobs WHERE workspace_id IS NULL "
            "OR workspace_id NOT IN (SELECT id FROM workspaces)").fetchone()["n"]
        if orphans:
            print(f"!! {orphans} clip(s) belong to no workspace — see adopt-orphans")

    else:
        return _usage()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
