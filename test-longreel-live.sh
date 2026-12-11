#!/usr/bin/env bash
# The long reel, live: through nginx, the real n8n workflow and real Whisper.
#
# Three spoken clips (a speech synthesiser, so no real person's voice or face)
# are uploaded exactly as a person would upload them, combined with the free
# editor, and the result is checked; then the same clips are re-cut without
# zoom or captions. About a cent of Whisper in all: five half-minute passes at
# most. A throwaway account does it, and leaves with its rows and its files.
#
#   ./test-longreel-live.sh          # needs the deployed app, not a test server
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck disable=SC1091
source .env

# The public hostname this instance is served on, taken from PUBLIC_BASE in
# .env so there is one place to set it. Override for a one-off run with
# CAPTIONS_HOST=studio.example.com ./test-longreel-live.sh
H=${CAPTIONS_HOST:-$(sed -n 's#^PUBLIC_BASE=https\?://\([^/]*\).*#\1#p' .env)}
H=${H:-localhost}
BASE="https://$H/captions"
R=(--resolve "$H:443:127.0.0.1" -sk)
TMP="$(mktemp -d)"; chmod 755 "$TMP"
JAR="$TMP/cookies"
EMAIL="lr-live-$(date +%s)@example.com"; PW="lr-live-pw-$(openssl rand -hex 4)-7"

drop_account() {
  docker exec -i captions-api python - "$EMAIL" >/dev/null 2>&1 <<'PY'
import os, shutil, sqlite3, sys
db = sqlite3.connect('/data/jobs.db', timeout=10)
r = db.execute("SELECT id FROM users WHERE email=?", (sys.argv[1],)).fetchone()
if r:
    uid = r[0]
    MINE = "workspace_id IN (SELECT id FROM workspaces WHERE owner_id=?) OR user_id=?"
    for row in db.execute(f"SELECT id, src_path, audio_path, out_path, poster_path FROM jobs "
                          f"WHERE {MINE}", (uid, uid)).fetchall():
        for p in (*row[1:], f"/data/work/{row[0]}.ass"):
            if p:
                try: os.unlink(p)
                except OSError: pass
    for (lid,) in db.execute(f"SELECT id FROM longreels WHERE {MINE}", (uid, uid)).fetchall():
        shutil.rmtree(f"/data/work/lr-{lid}", ignore_errors=True)
    for table in ("jobs", "longreels"):
        db.execute(f"DELETE FROM {table} WHERE {MINE}", (uid, uid))
    db.execute("DELETE FROM workspaces WHERE owner_id=?", (uid,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.execute("DELETE FROM users WHERE id=?", (uid,))
db.commit()
PY
}
trap 'drop_account; rm -rf "$TMP"' EXIT
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fails=0
check() {   # check <label> <python-truthy expression result: yes|no>
  if [[ "$2" == yes ]]; then echo "   ok    $1"; else echo "   FAIL  $1"; fails=1; fi
}
j() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

./manage.sh create-user "$EMAIL" "$PW" "Long reel probe" >/dev/null
curl -sf "${R[@]}" -c "$JAR" -o /dev/null -X POST "$BASE/api/login" \
  --data-urlencode "email=$EMAIL" --data-urlencode "password=$PW"
ME=("${R[@]}" -b "$JAR")
WS=$(curl -f "${ME[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"name":"Long reel probe"}' "$BASE/api/workspaces" | j 'd["id"]')

say "1. three spoken clips, 720x1280, ten seconds each, with dead air around the words"
printf '%s' "Hello everyone. Today I will tell you something that nobody tells you." > "$TMP/l1.txt"
printf '%s' "I spent two years doing it wrong." > "$TMP/l2a.txt"
printf '%s' "And the fix took me about ten minutes." > "$TMP/l2b.txt"
printf '%s' "Follow for part two. See you next week." > "$TMP/l3.txt"
mk() {   # mk <out> <filter for the voice> <inputs...>
  local out=$1 graph=$2; shift 2
  docker run --rm --network none -v "$TMP:/t" --entrypoint ffmpeg captions-api:latest \
    -hide_banner -loglevel error -y \
    -f lavfi -i "testsrc2=size=720x1280:rate=24:duration=10" "$@" \
    -filter_complex "$graph" -map 0:v -map '[a]' -t 10 \
    -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a aac -ac 2 -ar 48000 "/t/$out"
}
mk c1.mp4 "[1:a]aresample=48000,adelay=1400:all=1,apad=whole_dur=10[a]" \
   -f lavfi -i "flite=textfile=/t/l1.txt:voice=slt"
mk c2.mp4 "[1:a]aresample=48000,adelay=900:all=1,apad=pad_dur=1.8[x];[2:a]aresample=48000[y];[x][y]concat=n=2:v=0:a=1,apad=whole_dur=10[a]" \
   -f lavfi -i "flite=textfile=/t/l2a.txt:voice=slt" -f lavfi -i "flite=textfile=/t/l2b.txt:voice=slt"
mk c3.mp4 "[1:a]aresample=48000,adelay=1600:all=1,apad=whole_dur=10[a]" \
   -f lavfi -i "flite=textfile=/t/l3.txt:voice=slt"
ls -l "$TMP"/c*.mp4 | awk '{print "   " $5 "  " $9}'

say "2. uploaded one by one, captioned by the live workflow"
JOBS=()
for c in c1 c2 c3; do
  JOBS+=("$(curl -f "${ME[@]}" -F "files=@$TMP/$c.mp4" -F "workspace_id=$WS" "$BASE/api/jobs" \
            | j 'd["accepted"][0]["job_id"]')")
done
for id in "${JOBS[@]}"; do
  for _ in $(seq 120); do
    S=$(curl -f "${ME[@]}" "$BASE/api/jobs/$id" | j 'd["status"]')
    [[ "$S" == done || "$S" == failed ]] && break
    sleep 2
  done
  echo "   $id  $S"
  [[ "$S" == done ]] || { echo "   a clip did not finish its ordinary pass"; exit 1; }
done

wait_reel() {   # wait_reel <id> — prints each status once, returns the last
  local last="" S
  for _ in $(seq 200); do
    S=$(curl -f "${ME[@]}" "$BASE/api/longreels/$1" | j 'd["status"]')
    [[ "$S" != "$last" ]] && { echo "   … $S" >&2; last=$S; }
    [[ "$S" == done || "$S" == failed || "$S" == needs_attention || "$S" == cancelled ]] && break
    sleep 2
  done
  echo "$S"
}

say "3. combined with the free editor: zoom, shorter pauses, captions"
IDS=$(printf '"%s",' "${JOBS[@]}"); IDS="[${IDS%,}]"
LR=$(curl -f "${ME[@]}" -X POST -H 'Content-Type: application/json' \
  -d "{\"workspace_id\":\"$WS\",\"mode\":\"combine\",\"job_ids\":$IDS,\"editor\":\"rules\",\"options\":{\"zoom\":true,\"shorten_pauses\":true,\"captions\":true},\"title\":\"Live probe\"}" \
  "$BASE/api/longreels" | j 'd["id"]')
T0=$(date +%s)
S=$(wait_reel "$LR")
echo "   $(( $(date +%s) - T0 ))s from accepted to $S"
curl -f "${ME[@]}" "$BASE/api/longreels/$LR" > "$TMP/reel.json"
check "the reel finished" "$( [[ "$S" == done ]] && echo yes || echo no)"
[[ "$S" == done ]] || { j 'd.get("error")' < "$TMP/reel.json"; exit 1; }
JOB=$(j 'd["job_id"]' < "$TMP/reel.json")
curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" > "$TMP/job.json"
curl -f "${ME[@]}" "$BASE/api/jobs/$JOB/transcript" > "$TMP/words.json"
curl -f "${ME[@]}" -o "$TMP/out.mp4" "$BASE/api/jobs/$JOB/download"
docker run --rm --network none -v "$TMP:/t" --entrypoint ffprobe captions-api:latest \
  -v error -show_entries stream=codec_type,codec_name,width,height:format=duration \
  -of json /t/out.mp4 > "$TMP/probe.json"

python3 - "$TMP" <<'PY' > "$TMP/verdict"
import json, sys
t = sys.argv[1]
reel = json.load(open(f"{t}/reel.json")); job = json.load(open(f"{t}/job.json"))
words = json.load(open(f"{t}/words.json"))["words"]; probe = json.load(open(f"{t}/probe.json"))
v = {s["codec_type"]: s for s in probe["streams"]}
dur = float(probe["format"]["duration"])
text = " ".join(w["text"] for w in words).lower()
said = [k for k in ("everyone", "nobody", "years", "wrong", "fix", "minutes", "follow", "week")
        if k in text]
starts = [w["start"] for w in words]
out = [
  ("its clip is a finished clip", job["status"] == "done"),
  (f"720×1280 ({v['video'].get('width')}×{v['video'].get('height')})",
   (v["video"].get("width"), v["video"].get("height")) == (720, 1280)),
  (f"AAC audio ({v.get('audio', {}).get('codec_name')})", v.get("audio", {}).get("codec_name") == "aac"),
  (f"the dead air went: 30.0s of clips became {dur:.1f}s", 10.0 < dur < 24.0),
  (f"Whisper heard the script on the cut ({len(words)} words; {len(said)}/8 key words: {', '.join(said)})",
   len(words) >= 20 and len(said) >= 6),
  ("the words are in order and inside the reel",
   starts == sorted(starts) and all(0 <= w["start"] <= w["end"] <= dur + 0.05 for w in words)),
  (f"captions were burned ({job.get('caption_count')} lines)", (job.get("caption_count") or 0) > 0),
  ("the editor says what it did: " + json.dumps((reel.get("notes") or [""])[0]), bool(reel.get("notes"))),
]
for label, ok in out:
    print(("yes" if ok else "no") + "\t" + label)
PY
while IFS=$'\t' read -r ok label; do check "$label" "$ok"; done < "$TMP/verdict"

mkdir -p proof
for t in 1.5 5.0 9.0; do
  docker run --rm --network none -v "$TMP:/t" -v "$PWD/proof:/p" \
    --entrypoint ffmpeg captions-api:latest -hide_banner -loglevel error -y \
    -ss "$t" -i /t/out.mp4 -frames:v 1 "/p/longreel-live-${t}.png"
done
echo "   frames: proof/longreel-live-{1.5,5.0,9.0}.png"

say "4. the source clips are untouched"
for id in "${JOBS[@]}"; do
  S=$(curl -f "${ME[@]}" "$BASE/api/jobs/$id" | j 'd["status"]')
  check "$id still done" "$( [[ "$S" == done ]] && echo yes || echo no)"
done

say "5. re-cut: no zoom, no captions"
LR2=$(curl -f "${ME[@]}" -X POST -H 'Content-Type: application/json' \
  -d '{"editor":"rules","options":{"zoom":false,"shorten_pauses":true,"captions":false}}' \
  "$BASE/api/longreels/$LR/reassemble" | j 'd["id"]')
S=$(wait_reel "$LR2")
check "the re-cut finished" "$( [[ "$S" == done ]] && echo yes || echo no)"
if [[ "$S" == done ]]; then
  JOB2=$(curl -f "${ME[@]}" "$BASE/api/longreels/$LR2" | j 'd["job_id"]')
  CC=$(curl -f "${ME[@]}" "$BASE/api/jobs/$JOB2" | j 'd.get("caption_count") or 0')
  check "uncaptioned ($CC lines)" "$( [[ "$CC" == 0 ]] && echo yes || echo no)"
  N=$(curl -f "${ME[@]}" "$BASE/api/longreels?workspace_id=$WS" | j 'len(d["longreels"])')
  check "both reels are listed ($N)" "$( [[ "$N" == 2 ]] && echo yes || echo no)"
fi

say "$([[ $fails == 0 ]] && echo 'ALL LIVE CHECKS PASSED' || echo 'SOME LIVE CHECKS FAILED')"
exit $fails
