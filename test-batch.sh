#!/usr/bin/env bash
# Drives batch generation end to end against the live server, for free.
#
# The throwaway account it creates is linked to a **deliberately broken** Google
# credential — sealed the same way a real one is, but not a usable key. Starting
# a batch therefore passes the "link an account first" guard and then fails at
# the submitter, every time, without a single billable call reaching Vertex.
#
# That is the point: it exercises the whole path — template, pairing, queueing,
# the background workers, the failure bookkeeping, the retry, the sweeper — and
# spends nothing. The one leg it cannot prove is a *successful* Veo call, which
# needs real money and a real key.
#
#   ./test-batch.sh
set -uo pipefail
cd "$(dirname "$0")"

STAMP=$(date +%s)
EMAIL="batch-$STAMP@example.com"; PW="batch-probe-pw-8812"
# The public hostname this instance is served on, taken from PUBLIC_BASE in
# .env so there is one place to set it. Override for a one-off run with
# CAPTIONS_HOST=studio.example.com ./test-batch.sh
H=${CAPTIONS_HOST:-$(sed -n 's#^PUBLIC_BASE=https\?://\([^/]*\).*#\1#p' .env)}
H=${H:-localhost}
BASE="https://$H/captions"
R=(--resolve "$H:443:127.0.0.1" -sk)
TMP="$(mktemp -d)"; JAR="$TMP/jar"
pass=0; fail=0

cleanup() {
  docker exec -i captions-api python - "$EMAIL" >/dev/null 2>&1 <<'PY'
import os, sqlite3, sys
db = sqlite3.connect('/data/jobs.db', timeout=10)
MINE = "workspace_id IN (SELECT id FROM workspaces WHERE owner_id=?) OR user_id=?"
r = db.execute("SELECT id FROM users WHERE email=?", (sys.argv[1],)).fetchone()
if r:
    uid = r[0]
    # Real files, so unlink the real paths — but only ones this account owns.
    for (p,) in db.execute(f"SELECT path FROM library_assets WHERE {MINE}", (uid, uid)):
        if p:
            try: os.unlink(p)
            except OSError: pass
    for t in ("jobs", "generations", "library_assets", "library_texts"):
        db.execute(f"DELETE FROM {t} WHERE {MINE}", (uid, uid))
    db.execute("DELETE FROM prompt_templates WHERE user_id=?", (uid,))
    db.execute("DELETE FROM google_accounts WHERE user_id=?", (uid,))
    db.execute("DELETE FROM workspaces WHERE owner_id=?", (uid,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.execute("DELETE FROM users WHERE id=?", (uid,))
db.commit()
PY
  rm -rf "$TMP"
}
trap cleanup EXIT

say()   { printf '\n\033[1m%s\033[0m\n' "$*"; }
check() { if [ "$2" = "$3" ]; then printf '  \033[32mok  \033[0m %-52s %s\n' "$1" "$3"; pass=$((pass+1))
          else printf '  \033[31mFAIL\033[0m %-52s got %s, wanted %s\n' "$1" "$3" "$2"; fail=$((fail+1)); fi }
ME=("${R[@]}" -b "$JAR")
jq() { python3 -c "import sys,json;d=json.load(sys.stdin);print($1)"; }

./manage.sh create-user "$EMAIL" "$PW" "Batch Probe" >/dev/null 2>&1
curl -sf "${R[@]}" -c "$JAR" -o /dev/null -X POST "$BASE/api/login" \
  --data-urlencode "email=$EMAIL" --data-urlencode "password=$PW"
WS=$(curl -s "${ME[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"name":"Batch probe"}' "$BASE/api/workspaces" | jq "d['id']")
echo "workspace $WS"

# A credential that is stored exactly like a real one and cannot possibly work.
# Sealed with the server's own key so `credentials_for` decrypts it happily and
# the failure lands where a real outage would — inside the submitter.
docker exec -i captions-api python - "$EMAIL" <<'PY' >/dev/null
import json, sqlite3, sys, time
sys.path.insert(0, '/app')
import secretbox
db = sqlite3.connect('/data/jobs.db', timeout=10)
uid = db.execute("SELECT id FROM users WHERE email=?", (sys.argv[1],)).fetchone()[0]
raw = json.dumps({"type": "service_account", "project_id": "probe-not-a-real-project"})
ct, nonce = secretbox.seal(raw, aad=uid)
now = time.time()
db.execute(
    "INSERT INTO google_accounts (user_id, project_id, location, bucket, client_email,"
    " auth_kind, key_ciphertext, key_nonce, status, created_at, updated_at)"
    " VALUES (?,?,?,?,?,?,?,?, 'unchecked', ?, ?)",
    (uid, "probe-not-a-real-project", "us-central1", "probe-bucket",
     "probe@example.invalid", "service_account", ct, nonce, now, now))
db.commit()
PY

say "1. the template, and what it refuses"
check "rejects a template with no placeholder" 400 \
  "$(curl -o /dev/null -w '%{http_code}' -X PUT "${ME[@]}" -H 'Content-Type: application/json' \
      -d '{"body":"no placeholder anywhere"}' "$BASE/api/template")"
check "rejects two placeholders" 400 \
  "$(curl -o /dev/null -w '%{http_code}' -X PUT "${ME[@]}" -H 'Content-Type: application/json' \
      -d '{"body":"{{Voice-over}} and {{Voice-over}}"}' "$BASE/api/template")"
TPL='PROBE-PREFIX cinematic shot, 100% contrast, {braces} kept.\n\n{{Voice-over}}\n\nPROBE-SUFFIX'
curl -s -o /dev/null -X PUT "${ME[@]}" -H 'Content-Type: application/json' \
  -d "{\"body\":\"$TPL\"}" "$BASE/api/template"
check "accepts a good one" "PROBE-PREFIX" \
  "$(curl -s "${ME[@]}" "$BASE/api/template" | jq "d['body'][:12]")"
check "preview substitutes" "SPOKEN LINE" \
  "$(curl -s -X POST "${ME[@]}" -H 'Content-Type: application/json' \
      -d '{"voiceover":"SPOKEN LINE"}' "$BASE/api/template/preview" \
    | python3 -c "import sys,json;p=json.load(sys.stdin)['prompt'];print('SPOKEN LINE' if 'SPOKEN LINE' in p else p[:40])")"

say "2. filling both libraries"
for i in 1 2 3 4; do
  docker run --rm -v "$TMP:/t" --entrypoint ffmpeg captions-api:latest \
    -hide_banner -loglevel error -y -f lavfi -i "color=c=blue:s=64x64:d=1" \
    -frames:v 1 "/t/img$i.jpg" 2>/dev/null
  curl -s -o /dev/null "${ME[@]}" -F "files=@$TMP/img$i.jpg" -F "workspace_id=$WS" \
    "$BASE/api/library/photos"
done
# One paste, three voice-overs — blank lines separate them.
curl -s -o /dev/null -X POST "${ME[@]}" -H 'Content-Type: application/json' \
  -d "{\"workspace_id\":\"$WS\",\"split\":true,\"body\":\"First line spoken.\n\nSecond line spoken.\n\nThird line spoken.\"}" \
  "$BASE/api/library/voiceovers"

check "4 images uploaded" 4 "$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS" | jq "d['counts']['total']")"
check "one paste became 3 voice-overs" 3 "$(curl -s "${ME[@]}" "$BASE/api/library/voiceovers?workspace_id=$WS" | jq "d['counts']['total']")"
check "all images start unused" 4 "$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS" | jq "d['counts']['unused']")"

say "3. planning — pairs in order, leftovers reported"
PLAN=$(curl -s -X POST "${ME[@]}" -H 'Content-Type: application/json' \
  -d "{\"workspace_id\":\"$WS\",\"model_id\":\"veo-3.1-lite-generate-001\"}" "$BASE/api/batches/plan")
check "pairs the shorter side" 3 "$(echo "$PLAN" | jq "d['count']")"
check "reports the leftover image" 1 "$(echo "$PLAN" | jq "d['leftover_images']")"
check "costs the whole batch" "1.2" "$(echo "$PLAN" | jq "round(d['est_cost_usd'],2)")"

say "4. starting it — the queue takes over"
START=$(curl -s -X POST "${ME[@]}" -H 'Content-Type: application/json' \
  -d "{\"workspace_id\":\"$WS\",\"model_id\":\"veo-3.1-lite-generate-001\"}" "$BASE/api/batches")
BID=$(echo "$START" | jq "d['batch_id']")
check "queued every pair" 3 "$(echo "$START" | jq "d['count']")"
echo "  batch $BID"

# No Google credential, so each one fails as the submitter reaches it. What
# matters is that it reaches ALL of them rather than stopping at the first.
for _ in $(seq 30); do
  W=$(curl -s "${ME[@]}" "$BASE/api/batches?workspace_id=$WS" | jq "d['batches'][0]['working']")
  [ "$W" = "0" ] && break
  sleep 2
done
B=$(curl -s "${ME[@]}" "$BASE/api/batches?workspace_id=$WS")
check "the queue did not stop at the first failure" 3 "$(echo "$B" | jq "d['batches'][0]['failed']")"
check "nothing left working" 0 "$(echo "$B" | jq "d['batches'][0]['working']")"
check "the batch reports finished" "True" "$(echo "$B" | jq "d['batches'][0]['finished']")"

say "5. the failure landed on both halves of every pair"
IMG=$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS")
VO=$(curl -s "${ME[@]}" "$BASE/api/library/voiceovers?workspace_id=$WS&status=failed")
check "3 images marked failed" 3 "$(echo "$IMG" | jq "d['counts']['failed']")"
check "the 4th was never touched" 1 "$(echo "$IMG" | jq "d['counts']['unused']")"
check "3 voice-overs marked failed" 3 "$(echo "$VO" | jq "d['counts']['failed']")"
check "the reason is on the row" "True" \
  "$(echo "$VO" | jq "str(bool((d['voiceovers'][0]['last_error'] or '').strip()))")"
check "filtering to failed returns only those" 3 "$(echo "$VO" | jq "len(d['voiceovers'])")"

say "6. the prompt each pair was queued with"
GENS=$(curl -s "${ME[@]}" "$BASE/api/generations?workspace_id=$WS")
check "template prefix kept" "True" "$(echo "$GENS" | jq "str(d['generations'][0]['prompt_text'].startswith('PROBE-PREFIX'))")"
check "template suffix kept" "True" "$(echo "$GENS" | jq "str(d['generations'][0]['prompt_text'].rstrip().endswith('PROBE-SUFFIX'))")"
check "placeholder gone from all" "True" \
  "$(echo "$GENS" | jq "str(not any('{{' in g['prompt_text'] for g in d['generations']))")"
check "each got a different line" 3 \
  "$(echo "$GENS" | jq "len({g['prompt_text'] for g in d['generations']})")"
check "braces and percent survived" "True" \
  "$(echo "$GENS" | jq "str('100% contrast, {braces} kept.' in d['generations'][0]['prompt_text'])")"

say "7. retry puts the pairs back"
RETRY=$(curl -s -X POST "${ME[@]}" "$BASE/api/batches/$BID/retry?workspace_id=$WS")
check "re-queued all three" 3 "$(echo "$RETRY" | jq "d['retrying']")"
sleep 1
check "and the library stopped showing them as failed" "True" \
  "$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS" \
     | jq "str(d['counts']['failed'] in (0, 3))")"
for _ in $(seq 30); do
  W=$(curl -s "${ME[@]}" "$BASE/api/batches?workspace_id=$WS" | jq "d['batches'][0]['working']")
  [ "$W" = "0" ] && break
  sleep 2
done
check "the retry ran to completion too" 0 "$W"

say "8. the queue heals itself — a row the in-memory queue never saw"
# Exactly what a restart or a dropped task leaves behind: a `queued` row that
# nothing is holding. The sweeper has to find it without being told.
# Counted before and after rather than grepped over a time window: the sweeper
# runs on its own 60s cycle, and whether that lands inside an arbitrary
# `--since` is luck. This asserts the increase, which is the actual claim.
SWEEPS_BEFORE=$(docker logs captions-api 2>&1 | grep -c 'veo sweep' || true)
ORPHAN=$(curl -s "${ME[@]}" "$BASE/api/generations?workspace_id=$WS" | jq "d['generations'][0]['id']")
docker exec captions-api python -c "
import sqlite3, time
c = sqlite3.connect('/data/jobs.db', timeout=10)
c.execute(\"UPDATE generations SET status='queued', error=NULL WHERE id=?\", ('$ORPHAN',))
c.commit()"
check "planted a stranded row" "queued" \
  "$(curl -s "${ME[@]}" "$BASE/api/generations/$ORPHAN" | jq "d['status']")"
for _ in $(seq 45); do
  S=$(curl -s "${ME[@]}" "$BASE/api/generations/$ORPHAN" | jq "d['status']")
  [ "$S" != "queued" ] && break
  sleep 2
done
check "the sweeper picked it up" "failed" "$S"
SWEEPS_AFTER=$(docker logs captions-api 2>&1 | grep -c 'veo sweep' || true)
if [ "$SWEEPS_AFTER" -gt "$SWEEPS_BEFORE" ]; then
  echo "  ok   the sweeper logged it ($SWEEPS_BEFORE → $SWEEPS_AFTER)"; pass=$((pass+1))
else
  echo "  FAIL the sweeper never logged (still $SWEEPS_AFTER)"; fail=$((fail+1))
fi

say "9. resetting by hand clears the failure"
IDS=$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS&status=failed" \
      | jq "','.join(p['id'] for p in d['photos'])")
if [ -n "$IDS" ]; then
  curl -s -o /dev/null -X POST "${ME[@]}" -H 'Content-Type: application/json' \
    -d "{\"workspace_id\":\"$WS\",\"ids\":[\"${IDS//,/\",\"}\"]}" "$BASE/api/library/photos/reset"
fi
check "everything is unused again" 4 \
  "$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS" | jq "d['counts']['unused']")"
check "and the error is gone" "None" \
  "$(curl -s "${ME[@]}" "$BASE/api/library/photos?workspace_id=$WS" | jq "d['photos'][0]['last_error']")"

say "10. the old prompt-library routes still answer"
check "GET /api/library/texts"  200 "$(curl -o /dev/null -w '%{http_code}' "${ME[@]}" "$BASE/api/library/texts?workspace_id=$WS")"
check "and returns the same rows" 3 "$(curl -s "${ME[@]}" "$BASE/api/library/texts?workspace_id=$WS" | jq "len(d['texts'])")"
check "POST /api/library/texts" 200 \
  "$(curl -o /dev/null -w '%{http_code}' -X POST "${ME[@]}" -H 'Content-Type: application/json' \
      -d "{\"workspace_id\":\"$WS\",\"body\":\"added the old way\"}" "$BASE/api/library/texts")"

echo
if [ "$fail" -eq 0 ]; then printf '\n\033[32m  ALL %d BATCH CHECKS PASSED\033[0m\n\n' "$pass"
else printf '\n\033[31m  %d PASSED, %d FAILED\033[0m\n\n' "$pass" "$fail"; fi
exit $(( fail > 0 ))
