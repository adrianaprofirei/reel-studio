#!/usr/bin/env bash
# Proves the access rule holds, with throwaway accounts against the live server.
#
# The rule: a workspace belongs to exactly one person. Nobody else can reach it —
# not another user, not an admin. This script tries to break that from every
# angle it can reach, then deletes the accounts it made.
#
# It needs no password of yours: it creates its own admin and its own member.
#
#   ./test-access.sh
set -uo pipefail
cd "$(dirname "$0")"

STAMP=$(date +%s)
A_EMAIL="acl-admin-$STAMP@example.com";  A_PW="test-admin-pw-8812"
B_EMAIL="acl-member-$STAMP@example.com"; B_PW="test-member-pw-8812"

# The public hostname this instance is served on, taken from PUBLIC_BASE in
# .env so there is one place to set it. Override for a one-off run with
# CAPTIONS_HOST=studio.example.com ./test-access.sh
H=${CAPTIONS_HOST:-$(sed -n 's#^PUBLIC_BASE=https\?://\([^/]*\).*#\1#p' .env)}
H=${H:-localhost}
BASE="https://$H/captions"
R=(--resolve "$H:443:127.0.0.1" -sk)
# shellcheck disable=SC1091
source .env

AJ=$(mktemp); BJ=$(mktemp)
pass=0; fail=0
cleanup() {
  docker exec -i captions-api python - "$A_EMAIL" "$B_EMAIL" >/dev/null 2>&1 <<'PY'
import os, sqlite3, sys
db = sqlite3.connect('/data/jobs.db', timeout=10)
# Everything this script seeds, in the order that keeps foreign sense: the
# per-workspace tables first, then the workspaces, then the account. Missing one
# of these leaves an orphan row behind on every single run — rows nobody owns,
# in nobody's workspace, that no purge sweep is looking for.
MINE = "workspace_id IN (SELECT id FROM workspaces WHERE owner_id=?) OR user_id=?"
for email in sys.argv[1:]:
    r = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if not r: continue
    uid = r[0]
    # Some fixtures are inserted straight into SQLite with a placeholder
    # user_id, so ownership has to be reached through the workspace as well.
    for (path,) in db.execute(f"SELECT path FROM library_assets WHERE {MINE}",
                              (uid, uid)):
        if path:
            try: os.unlink(path)
            except OSError: pass          # fixtures point at files that never existed
    for table in ("jobs", "generations", "library_assets", "library_texts", "longreels"):
        db.execute(f"DELETE FROM {table} WHERE {MINE}", (uid, uid))
    db.execute("DELETE FROM google_accounts WHERE user_id=?", (uid,))
    db.execute("DELETE FROM workspaces WHERE owner_id=?", (uid,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.execute("DELETE FROM users WHERE id=?", (uid,))
db.commit()
PY
  rm -f "$AJ" "$BJ"
}
trap cleanup EXIT

check()  { if [ "$2" = "$3" ]; then printf '  \033[32mok  \033[0m %-56s %s\n' "$1" "$3"; pass=$((pass+1))
           else printf '  \033[31mFAIL\033[0m %-56s got %s, wanted %s\n' "$1" "$3" "$2"; fail=$((fail+1)); fi }
refute() { if [ "$2" != "$3" ]; then printf '  \033[32mok  \033[0m %-56s %s\n' "$1" "$3"; pass=$((pass+1))
           else printf '  \033[31mFAIL\033[0m %-56s got %s, must not be\n' "$1" "$3"; fail=$((fail+1)); fi }
code()   { curl "${R[@]}" -o /dev/null -w '%{http_code}' "$@"; }
login()  { curl "${R[@]}" -c "$2" -o /dev/null -X POST "$BASE/api/login" \
             --data-urlencode "email=$1" --data-urlencode "password=$3"; }

echo "── setting up two throwaway accounts ──────────────────────────────────"
./manage.sh create-admin "$A_EMAIL" "$A_PW" "ACL Admin" >/dev/null 2>&1
./manage.sh create-user  "$B_EMAIL" "$B_PW" "ACL Member" >/dev/null 2>&1
login "$A_EMAIL" "$AJ" "$A_PW"; login "$B_EMAIL" "$BJ" "$B_PW"
grep -q captions_session "$AJ" && grep -q captions_session "$BJ" || { echo "login failed"; exit 1; }

# Accounts start with no workspace at all now, so make one for each.
mkws() { curl "${R[@]}" -b "$1" -X POST -H 'Content-Type: application/json' \
           -d "{\"name\":\"$2\"}" "$BASE/api/workspaces" \
         | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])"; }
A_WS=$(mkws "$AJ" "Admin space")
B_WS=$(mkws "$BJ" "Member space")
echo "  admin  workspace: $A_WS"
echo "  member workspace: $B_WS"

# Give the admin a clip to guard, by hand — no need to burn a Whisper call.
CLIP=$(docker exec -i captions-api python - "$A_WS" <<'PY'
import sqlite3, secrets, sys, time
db = sqlite3.connect('/data/jobs.db', timeout=10)
jid = secrets.token_hex(8); now = time.time()
db.execute("INSERT INTO jobs (id, filename, workspace_id, status, out_path, created_at, updated_at)"
           " VALUES (?,?,?, 'done', '/data/out/none.mp4', ?, ?)", (jid, "guarded.mp4", sys.argv[1], now, now))
db.commit(); print(jid)
PY
)
echo "  admin clip:       $CLIP"

# The mirror image, carrying a transcript, so the admin checks further down have
# something of the member's to fail to reach. out_path deliberately points at a
# file that does not exist: a fixture sharing a real clip's path would delete
# that clip when this script cleans up after itself.
B_CLIP=$(docker exec -i captions-api python - "$B_WS" <<'PY'
import json, sqlite3, secrets, sys, time
db = sqlite3.connect('/data/jobs.db', timeout=10)
jid = secrets.token_hex(8); now = time.time()
db.execute("INSERT INTO jobs (id, filename, workspace_id, status, out_path, src_path,"
           " words, language, created_at, updated_at)"
           " VALUES (?,?,?, 'done', '/data/out/none.mp4', '/data/in/none.mp4', ?, 'french', ?, ?)",
           (jid, "member-secret.mp4", sys.argv[1],
            json.dumps([{"text": "confidential", "start": 0.1, "end": 0.6}]), now, now))
db.commit(); print(jid)
PY
)
echo "  member clip:      $B_CLIP"

# A photo, a text and a generation belonging to the admin, to guard as well.
A_PHOTO=$(docker exec -i captions-api python - "$A_WS" <<'GUARD'
import sqlite3, secrets, sys, time
db = sqlite3.connect('/data/jobs.db', timeout=10)
aid = secrets.token_hex(8)
db.execute("INSERT INTO library_assets (id, workspace_id, user_id, filename, path, mime,"
           " width, height, bytes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
           (aid, sys.argv[1], "x", "guarded.jpg", "/data/library/none.jpg",
            "image/jpeg", 10, 10, 1, time.time()))
db.commit(); print(aid)
GUARD
)
A_TEXT=$(curl "${R[@]}" -b "$AJ" -X POST -H 'Content-Type: application/json' \
  -d "{\"workspace_id\":\"$A_WS\",\"title\":\"secret\",\"body\":\"guarded text\"}" \
  "$BASE/api/library/texts" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
A_GEN=$(docker exec -i captions-api python - "$A_WS" <<'GUARD'
import sqlite3, secrets, sys, time
db = sqlite3.connect('/data/jobs.db', timeout=10)
gid = secrets.token_hex(8); now = time.time()
db.execute("INSERT INTO generations (id, workspace_id, user_id, model_id, prompt_text,"
           " status, created_at, updated_at) VALUES (?,?,?,?,?, 'queued', ?,?)",
           (gid, sys.argv[1], "x", "veo-3.1-lite-generate-preview", "guarded prompt", now, now))
db.commit(); print(gid)
GUARD
)
echo "  admin photo/text/gen: $A_PHOTO / $A_TEXT / $A_GEN"

# A finished long reel of the admin's, made of the guarded clip, to guard too.
A_LR=$(docker exec -i captions-api python - "$A_WS" "$CLIP" <<'GUARD'
import json, sqlite3, secrets, sys, time
db = sqlite3.connect('/data/jobs.db', timeout=10)
lid = secrets.token_hex(8); now = time.time()
db.execute("INSERT INTO longreels (id, workspace_id, user_id, title, kind, parts, status,"
           " job_id, notes, created_at, updated_at)"
           " VALUES (?,?,?,?, 'combine', ?, 'done', ?, ?, ?, ?)",
           (lid, sys.argv[1], "x", "guarded reel",
            json.dumps([{"id": sys.argv[2], "text": "guarded line"}] * 2), sys.argv[2],
            json.dumps(["guarded note"]), now, now))
db.commit(); print(lid)
GUARD
)
echo "  admin long reel:  $A_LR"

echo
echo "── a member must not reach a workspace they do not own ────────────────"
check "read the clip by id"          404 "$(code -b "$BJ" "$BASE/api/jobs/$CLIP")"
check "download it"                  404 "$(code -b "$BJ" "$BASE/api/jobs/$CLIP/download")"
check "preview it"                   404 "$(code -b "$BJ" "$BASE/api/jobs/$CLIP/preview")"
check "fetch its thumbnail"          404 "$(code -b "$BJ" "$BASE/api/jobs/$CLIP/poster")"
check "delete it"                    404 "$(code -X DELETE -b "$BJ" "$BASE/api/jobs/$CLIP")"
check "list that workspace"          404 "$(code -b "$BJ" "$BASE/api/jobs?workspace_id=$A_WS")"
check "read its stats"               404 "$(code -b "$BJ" "$BASE/api/stats?workspace_id=$A_WS")"
check "zip it"                       404 "$(code -b "$BJ" "$BASE/api/download.zip?workspace_id=$A_WS")"
check "bulk-delete it"               404 "$(code -X DELETE -b "$BJ" "$BASE/api/jobs?workspace_id=$A_WS&scope=all")"
check "upload into it"               404 "$(code -X POST -b "$BJ" -F 'files=@README.md' -F "workspace_id=$A_WS" "$BASE/api/jobs")"
check "rename it"                    404 "$(code -X PATCH -b "$BJ" -H 'Content-Type: application/json' -d '{"name":"mine now"}' "$BASE/api/workspaces/$A_WS")"
check "delete the workspace"         404 "$(code -X DELETE -b "$BJ" "$BASE/api/workspaces/$A_WS")"
check "list its photos"              404 "$(code -b "$BJ" "$BASE/api/library/photos?workspace_id=$A_WS")"
check "open a photo by id"           404 "$(code -b "$BJ" "$BASE/api/library/photos/$A_PHOTO/file")"
check "delete a photo"               404 "$(code -X DELETE -b "$BJ" "$BASE/api/library/photos/$A_PHOTO")"
check "list its texts"               404 "$(code -b "$BJ" "$BASE/api/library/texts?workspace_id=$A_WS")"
check "edit a text"                  404 "$(code -X PATCH -b "$BJ" -H 'Content-Type: application/json' -d '{"body":"mine"}' "$BASE/api/library/texts/$A_TEXT")"
check "delete a text"                404 "$(code -X DELETE -b "$BJ" "$BASE/api/library/texts/$A_TEXT")"
check "list its voice-overs"         404 "$(code -b "$BJ" "$BASE/api/library/voiceovers?workspace_id=$A_WS")"
check "list its images"              404 "$(code -b "$BJ" "$BASE/api/library/photos?workspace_id=$A_WS")"
check "edit its voice-over"          404 "$(code -X PATCH -b "$BJ" -H 'Content-Type: application/json' -d '{"body":"mine now"}' "$BASE/api/library/voiceovers/$A_TEXT")"
check "delete its voice-over"        404 "$(code -X DELETE -b "$BJ" "$BASE/api/library/voiceovers/$A_TEXT")"
check "bulk-delete its images"       404 "$(code -X DELETE -b "$BJ" "$BASE/api/library/photos?workspace_id=$A_WS&scope=unused")"
check "reset its statuses"           404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$A_WS\",\"scope\":\"failed\"}" "$BASE/api/library/photos/reset")"
check "plan a batch in it"           404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$A_WS\"}" "$BASE/api/batches/plan")"
check "start a batch in it"          404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$A_WS\",\"model_id\":\"veo-3.1-lite-generate-001\"}" "$BASE/api/batches")"
check "list its batches"             404 "$(code -b "$BJ" "$BASE/api/batches?workspace_id=$A_WS")"
check "list its image jobs"          404 "$(code -b "$BJ" "$BASE/api/images?workspace_id=$A_WS")"
# select-all returns every id in a library, so it is worth its own check.
check "select-all its images"        404 "$(code -b "$BJ" "$BASE/api/library/photos/ids?workspace_id=$A_WS")"
check "select-all its voice-overs"   404 "$(code -b "$BJ" "$BASE/api/library/voiceovers/ids?workspace_id=$A_WS")"
check "queue an image in it"         404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$A_WS\",\"model_id\":\"gemini-3.1-flash-image\",\"prompt\":\"x\"}" "$BASE/api/images")"
# A prompt template is somebody's working method written out in full.
check "read its prompt template"     404 "$(code -b "$BJ" "$BASE/api/workspaces/$A_WS/template")"
check "rewrite its prompt template"  404 "$(code -X PUT -b "$BJ" -H 'Content-Type: application/json' -d '{"body":"mine {{Voice-over}}"}' "$BASE/api/workspaces/$A_WS/template")"
check "clear its prompt template"    404 "$(code -X DELETE -b "$BJ" "$BASE/api/workspaces/$A_WS/template")"
check "read its transcript"          404 "$(code -b "$BJ" "$BASE/api/jobs/$CLIP/transcript")"
check "rewrite its captions"         404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d '{"words":[{"text":"pwned","start":0,"end":1}]}' "$BASE/api/jobs/$CLIP/recaption")"
check "read a generation"            404 "$(code -b "$BJ" "$BASE/api/generations/$A_GEN")"
check "list its generations"         404 "$(code -b "$BJ" "$BASE/api/generations?workspace_id=$A_WS")"
check "retry a generation"           404 "$(code -X POST -b "$BJ" "$BASE/api/generations/$A_GEN/retry")"
check "delete a generation"          404 "$(code -X DELETE -b "$BJ" "$BASE/api/generations/$A_GEN")"
check "read its long reel"           404 "$(code -b "$BJ" "$BASE/api/longreels/$A_LR")"
check "list its long reels"          404 "$(code -b "$BJ" "$BASE/api/longreels?workspace_id=$A_WS")"
check "retry its long reel"          404 "$(code -X POST -b "$BJ" "$BASE/api/longreels/$A_LR/retry")"
check "re-cut its long reel"         404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d '{}' "$BASE/api/longreels/$A_LR/reassemble")"
check "cancel its long reel"         404 "$(code -X POST -b "$BJ" "$BASE/api/longreels/$A_LR/cancel")"
check "delete its long reel"         404 "$(code -X DELETE -b "$BJ" "$BASE/api/longreels/$A_LR")"
check "make a long reel in it"       404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$A_WS\",\"mode\":\"combine\",\"job_ids\":[\"$CLIP\",\"$CLIP\"]}" "$BASE/api/longreels")"
check "combine its clips into mine"  404 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d "{\"workspace_id\":\"$B_WS\",\"mode\":\"combine\",\"job_ids\":[\"$CLIP\",\"$CLIP\"]}" "$BASE/api/longreels")"
check "describe its clips"           "hidden" "$(curl "${R[@]}" -b "$BJ" "$BASE/api/longreels/clips?ids=$CLIP" | grep -q "$CLIP" && echo LEAKED || echo hidden)"

echo
echo "── an ADMIN must not reach it either ──────────────────────────────────"
check "admin lists a member's ws"    404 "$(code -b "$AJ" "$BASE/api/jobs?workspace_id=$B_WS")"
check "admin reads its stats"        404 "$(code -b "$AJ" "$BASE/api/stats?workspace_id=$B_WS")"
check "admin zips it"                404 "$(code -b "$AJ" "$BASE/api/download.zip?workspace_id=$B_WS")"
check "admin renames it"             404 "$(code -X PATCH -b "$AJ" -H 'Content-Type: application/json' -d '{"name":"x"}' "$BASE/api/workspaces/$B_WS")"
check "admin deletes it"             404 "$(code -X DELETE -b "$AJ" "$BASE/api/workspaces/$B_WS")"
# A transcript is the spoken content of somebody's clip in plain text — the one
# thing here that reads as harmless and is not.
check "admin reads a member's words" 404 "$(code -b "$AJ" "$BASE/api/jobs/$B_CLIP/transcript")"
check "admin lists their long reels" 404 "$(code -b "$AJ" "$BASE/api/longreels?workspace_id=$B_WS")"
check "admin rewrites their captions" 404 "$(code -X POST -b "$AJ" -H 'Content-Type: application/json' -d '{"words":[{"text":"x","start":0,"end":1}]}' "$BASE/api/jobs/$B_CLIP/recaption")"

echo
echo "── a linked Google account is nobody else's business ──────────────────"
check "member reads only their own"  200 "$(code -b "$BJ" "$BASE/api/google")"
check "and it shows nothing linked"  "notlinked" "$(curl "${R[@]}" -b "$BJ" "$BASE/api/google" | grep -q '"linked":true' && echo LEAKED || echo notlinked)"
check "signed out cannot read it"    401 "$(code "$BASE/api/google")"
check "service token cannot read it" 401 "$(code -H "X-Captions-Token: ${CAPTIONS_TOKEN}" "$BASE/api/google")"
check "service token cannot generate" 401 "$(code -X POST -H "X-Captions-Token: ${CAPTIONS_TOKEN}" -H 'Content-Type: application/json' -d '{"prompt":"x"}' "$BASE/api/generations")"
check "service token cannot see models" 401 "$(code -H "X-Captions-Token: ${CAPTIONS_TOKEN}" "$BASE/api/models")"

echo
echo "── a member must not reach admin functions ────────────────────────────"
check "list users"                   403 "$(code -b "$BJ" "$BASE/api/admin/users")"
check "create a user"                403 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d '{"email":"a@b.co","password":"0123456789"}' "$BASE/api/admin/users")"
check "open the people page"         403 "$(code -b "$BJ" "$BASE/admin")"

echo
echo "── signed out means nothing ───────────────────────────────────────────"
check "list jobs"                    401 "$(code "$BASE/api/jobs")"
check "read the clip"                401 "$(code "$BASE/api/jobs/$CLIP")"
check "list workspaces"              401 "$(code "$BASE/api/workspaces")"
check "create a workspace"           401 "$(code -X POST -H 'Content-Type: application/json' -d '{"name":"x"}' "$BASE/api/workspaces")"
check "who am i"                     401 "$(code "$BASE/api/me")"
check "app page redirects to login"  303 "$(code "$BASE/")"

echo
echo "── the n8n token drives the pipeline, and nothing else ────────────────"
SVC=(-H "X-Captions-Token: ${CAPTIONS_TOKEN}")
check "cannot list jobs"             401 "$(code "${SVC[@]}" "$BASE/api/jobs")"
check "cannot read a job"            401 "$(code "${SVC[@]}" "$BASE/api/jobs/$CLIP")"
check "cannot download"              401 "$(code "${SVC[@]}" "$BASE/api/jobs/$CLIP/download")"
check "cannot list workspaces"       401 "$(code "${SVC[@]}" "$BASE/api/workspaces")"
check "cannot reach admin"           401 "$(code "${SVC[@]}" "$BASE/api/admin/users")"
check "cannot read a transcript"     401 "$(code "${SVC[@]}" "$BASE/api/jobs/$CLIP/transcript")"
check "cannot read the template"     401 "$(code "${SVC[@]}" "$BASE/api/template")"
check "cannot rewrite the template"  401 "$(code -X PUT "${SVC[@]}" -H 'Content-Type: application/json' -d '{"body":"{{Voice-over}}"}' "$BASE/api/template")"
check "cannot start a batch"         401 "$(code -X POST "${SVC[@]}" -H 'Content-Type: application/json' -d '{}' "$BASE/api/batches")"
check "cannot list voice-overs"      401 "$(code "${SVC[@]}" "$BASE/api/library/voiceovers")"
check "cannot queue images"          401 "$(code -X POST "${SVC[@]}" -H 'Content-Type: application/json' -d '{}' "$BASE/api/images")"
check "cannot make a long reel"      401 "$(code -X POST "${SVC[@]}" -H 'Content-Type: application/json' -d '{}' "$BASE/api/longreels")"
check "cannot list long reels"       401 "$(code "${SVC[@]}" "$BASE/api/longreels")"
check "cannot rewrite captions"      401 "$(code -X POST "${SVC[@]}" -H 'Content-Type: application/json' -d '{"words":[{"text":"x","start":0,"end":1}]}' "$BASE/api/jobs/$CLIP/recaption")"
refute "IS accepted on the callbacks" 401 "$(code "${SVC[@]}" "$BASE/api/jobs/$CLIP/audio")"
check "a session cannot drive burn"  401 "$(code -X POST -b "$AJ" -H 'Content-Type: application/json' -d '{"ass":"[Events]"}' "$BASE/api/jobs/$CLIP/burn")"

echo
echo "── owning your own works normally ─────────────────────────────────────"
check "own list"                     200 "$(code -b "$BJ" "$BASE/api/jobs?workspace_id=$B_WS")"
check "own stats"                    200 "$(code -b "$BJ" "$BASE/api/stats?workspace_id=$B_WS")"
check "own long reels"               200 "$(code -b "$BJ" "$BASE/api/longreels?workspace_id=$B_WS")"
check "admin reads own long reel"    200 "$(code -b "$AJ" "$BASE/api/longreels/$A_LR")"
check "make another workspace"       200 "$(code -X POST -b "$BJ" -H 'Content-Type: application/json' -d '{"name":"Second"}' "$BASE/api/workspaces")"
check "rename own"                   200 "$(code -X PATCH -b "$BJ" -H 'Content-Type: application/json' -d '{"name":"Renamed"}' "$BASE/api/workspaces/$B_WS")"
check "delete one of two"            200 "$(code -X DELETE -b "$BJ" "$BASE/api/workspaces/$B_WS")"
LAST=$(curl "${R[@]}" -b "$BJ" "$BASE/api/workspaces" | python3 -c "import sys,json;print(json.load(sys.stdin)['workspaces'][0]['id'])")
check "delete the last one too"      200 "$(code -X DELETE -b "$BJ" "$BASE/api/workspaces/$LAST")"
check "having none is fine"          200 "$(code -b "$BJ" "$BASE/api/workspaces")"
check "but uploading then refuses"   400 "$(code -X POST -b "$BJ" -F 'files=@README.md' "$BASE/api/jobs")"
check "admin still reads own"        200 "$(code -b "$AJ" "$BASE/api/jobs/$CLIP")"

echo
if [ "$fail" -eq 0 ]; then printf '\n\033[32m  ALL %d ACCESS CHECKS PASSED\033[0m\n\n' "$pass"
else printf '\n\033[31m  %d PASSED, %d FAILED\033[0m\n\n' "$pass" "$fail"; fi
exit $(( fail > 0 ))
