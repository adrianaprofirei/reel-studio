#!/usr/bin/env bash
# Drives the full media path without n8n: upload → probe → audio extract →
# burn → download, using the real ASS generator against a fixed transcript.
#
# What this proves: the sidecar, ffmpeg, libass, the font, and the geometry.
# What it cannot prove: the Whisper call (needs the OpenAI key that lives
# encrypted inside n8n) — that leg is exercised the first time you drop a real
# clip on the upload page.
set -euo pipefail
cd "$(dirname "$0")"

# shellcheck disable=SC1091
source .env

# Through nginx, not straight at 127.0.0.1:8088: the session cookie is Secure
# and scoped to /captions, so curl will only hand it back over the real URL.
# --resolve keeps the request on this box instead of going out to Cloudflare.
# The public hostname this instance is served on, taken from PUBLIC_BASE in
# .env so there is one place to set it. Override for a one-off run with
# CAPTIONS_HOST=studio.example.com ./test-e2e.sh
H=${CAPTIONS_HOST:-$(sed -n 's#^PUBLIC_BASE=https\?://\([^/]*\).*#\1#p' .env)}
H=${H:-localhost}
BASE="https://$H/captions"
R=(--resolve "$H:443:127.0.0.1" -sk)

# Two different callers, and they are not interchangeable any more. The service
# token drives the three n8n callbacks and nothing else; everything a browser
# does needs a signed-in session. So this script signs in as its own throwaway
# account, exactly as a person would, and deletes it on the way out.
SVC=("${R[@]}" -H "X-Captions-Token: ${CAPTIONS_TOKEN}")
TMP="$(mktemp -d)"
JAR="$TMP/cookies"
E2E_EMAIL="e2e-$(date +%s)@example.com"; E2E_PW="e2e-probe-pw-8812"

drop_account() {
  docker exec -i captions-api python - "$E2E_EMAIL" >/dev/null 2>&1 <<'PY'
import sqlite3, sys
db = sqlite3.connect('/data/jobs.db', timeout=10)
r = db.execute("SELECT id FROM users WHERE email=?", (sys.argv[1],)).fetchone()
if r:
    db.execute("DELETE FROM jobs WHERE workspace_id IN "
               "(SELECT id FROM workspaces WHERE owner_id=?)", (r[0],))
    db.execute("DELETE FROM workspaces WHERE owner_id=?", (r[0],))
    db.execute("DELETE FROM sessions WHERE user_id=?", (r[0],))
    db.execute("DELETE FROM users WHERE id=?", (r[0],))
db.commit()
PY
}
trap 'drop_account; rm -rf "$TMP"' EXIT
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

./manage.sh create-user "$E2E_EMAIL" "$E2E_PW" "E2E Probe" >/dev/null
curl -sf "${R[@]}" -c "$JAR" -o /dev/null -X POST "$BASE/api/login" \
  --data-urlencode "email=$E2E_EMAIL" --data-urlencode "password=$E2E_PW"
ME=("${R[@]}" -b "$JAR")
WS=$(curl -f "${ME[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"name":"E2E"}' "$BASE/api/workspaces" \
     | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')

say "1. building a 1080x1920 test clip"
docker run --rm -v "$TMP:/t" --entrypoint ffmpeg captions-api:latest \
  -hide_banner -loglevel error -y \
  -f lavfi -i "testsrc2=size=1080x1920:rate=30:duration=10" \
  -f lavfi -i "sine=frequency=220:duration=10" \
  -c:v libx264 -preset ultrafast -pix_fmt yuv420p -c:a aac -shortest /t/reel.mp4
ls -lh "$TMP/reel.mp4" | awk '{print "   " $5 "  " $9}'

say "2. uploading"
JOB=$(curl -f "${ME[@]}" -F "files=@$TMP/reel.mp4" -F "workspace_id=$WS" "$BASE/api/jobs" \
      | python3 -c 'import sys,json; print(json.load(sys.stdin)["accepted"][0]["job_id"])')
echo "   job_id=$JOB"

say "3. waiting for probe + audio extraction"
for _ in $(seq 30); do
  sleep 1
  STATUS=$(curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -c 'import sys,json; print(json.load(sys.stdin)["status"])')
  [[ "$STATUS" != "uploading" && "$STATUS" != "preparing" ]] && break
done
curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -m json.tool | sed 's/^/   /'

say "4. fetching the extracted audio (this is all n8n ever downloads)"
curl -f "${SVC[@]}" -o "$TMP/audio.mp3" "$BASE/api/jobs/$JOB/audio"
ls -lh "$TMP/audio.mp3" | awk '{print "   " $5 "  mp3"}'
docker run --rm -v "$TMP:/t" --entrypoint ffprobe captions-api:latest \
  -hide_banner -v error -show_entries stream=codec_name,sample_rate,channels \
  -of default=nw=1 /t/audio.mp3 | sed 's/^/   /'

say "5. generating ASS from the real Code-node source"
docker run --rm -v /home/ubuntu/captions:/w -v "$TMP:/t" -w /w \
  --entrypoint node docker.n8n.io/n8nio/n8n:2.31.7 -e '
const fs = require("fs");
const SPEECH = [["So",0.20,0.38],["here",0.38,0.62],["is",0.62,0.76],["the",0.76,0.90],
 ["thing",0.90,1.28],["nobody",1.40,1.92],["tells",1.92,2.24],["you.",2.24,2.58],
 ["I",3.10,3.24],["spent",3.24,3.58],["two",3.58,3.80],["years",3.80,4.22],
 ["doing",4.22,4.56],["it",4.56,4.68],["wrong.",4.68,5.12],["And",5.60,5.82],
 ["the",5.82,5.94],["fix",5.94,6.30],["took",6.30,6.60],["me",6.60,6.74],
 ["about",6.74,7.10],["ten",7.10,7.36],["minutes.",7.36,8.00],["Watch",8.40,8.78],
 ["this.",8.78,9.20]];
const src = fs.readFileSync("workflow/ass-generator.js","utf8");
const job = {job_id:"x",filename:"reel.mp4",width:1080,height:1920,burn_url:"",fail_url:""};
const out = new Function("$","$input",src)(
  () => ({first:()=>({json:{body:job}})}),
  {first:()=>({json:{language:"english",words:SPEECH.map(([word,start,end])=>({word,start,end}))}})}
)[0].json;
fs.writeFileSync("/t/subs.ass", out.ass);
// The same array the real Burn Subtitles node hands over, so the job ends up
// editable exactly as it would after a live pass.
fs.writeFileSync("/t/words.json", JSON.stringify(out.words));
console.log("   " + out.caption_count + " dialogue lines from " + out.word_count + " words");
'

say "6. letting the live workflow finish its own pass first"
# Uploading through /api/jobs always pokes n8n — the sidecar cannot know this
# is a test. So the real workflow is transcribing a sine tone in parallel, and
# its render writes to the same out_path as ours. Whoever finishes last wins.
# Wait for it to settle, then burn our known transcript over the top, so the
# frames in proof/ are the ones this script actually generated.
for _ in $(seq 90); do
  STATUS=$(curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -c 'import sys,json; print(json.load(sys.stdin)["status"])')
  [[ "$STATUS" == "done" || "$STATUS" == "failed" ]] && break
  sleep 2
done
echo "   workflow settled at: $STATUS"

say "7. burning"
python3 - "$TMP/subs.ass" "$TMP/words.json" > "$TMP/burn.json" <<'PY'
import json, sys
ass = open(sys.argv[1], encoding="utf-8").read()
print(json.dumps({"ass": ass, "caption_count": ass.count("Dialogue:"),
                  "language": "english",
                  "words": json.load(open(sys.argv[2], encoding="utf-8"))}))
PY
time curl -f "${SVC[@]}" -H 'Content-Type: application/json' \
  --data-binary "@$TMP/burn.json" "$BASE/api/jobs/$JOB/burn" | python3 -m json.tool | sed 's/^/   /'

say "8. waiting for the render, then downloading"
# /burn answers 202 the moment it has the subtitles — the encode happens on the
# internal queue behind however many clips are already waiting. Asking for the
# file straight away is asking for a 404.
for _ in $(seq 120); do
  STATUS=$(curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -c 'import sys,json; print(json.load(sys.stdin)["status"])')
  [[ "$STATUS" == "done" || "$STATUS" == "failed" ]] && break
  sleep 2
done
echo "   status=$STATUS"
[[ "$STATUS" == "done" ]] || { echo "   render did not finish"; exit 1; }
curl -f "${ME[@]}" -o "$TMP/out.mp4" "$BASE/api/jobs/$JOB/download"
ls -lh "$TMP/out.mp4" | awk '{print "   " $5 "  " $9}'
docker run --rm -v "$TMP:/t" --entrypoint ffprobe captions-api:latest \
  -hide_banner -v error -select_streams v:0 \
  -show_entries stream=width,height,codec_name,nb_frames -of default=nw=1 /t/out.mp4 \
  | sed 's/^/   /'

say "9. grabbing frames to eyeball"
mkdir -p proof
for t in 1.00 4.40 8.60; do
  docker run --rm -v "$TMP:/t" -v /home/ubuntu/captions/proof:/p \
    --entrypoint ffmpeg captions-api:latest -hide_banner -loglevel error -y \
    -ss "$t" -i /t/out.mp4 -frames:v 1 "/p/frame-${t}.png"
done
ls -lh proof/ | tail -n +2 | awk '{print "   " $5 "  " $9}'
cp "$TMP/out.mp4" proof/captioned-sample.mp4

say "10. correcting a word and re-rendering"
# This leg needs no OpenAI key: the words are already stored, so the workflow's
# "Re-render?" node routes straight past Fetch Audio and Transcribe. It is
# therefore the one part of the n8n round trip this script can prove on its own.
curl -f "${ME[@]}" "$BASE/api/jobs/$JOB/transcript" -o "$TMP/before.json"
python3 - "$TMP/before.json" "$TMP/edit.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["editable"], d["blocked_because"]
assert len(d["words"]) == 25, f'expected 25 words, got {len(d["words"])}'
# One correction and one deletion — the two things the editor can do that the
# ASS has to come back different for.
out = [{**w, "text": "somebody"} if w["text"] == "nobody" else w
       for w in d["words"] if w["text"] != "this."]
json.dump({"words": out}, open(sys.argv[2], "w"))
print(f'   {len(d["words"])} words in, {len(out)} out — "nobody"→"somebody", "this." dropped')
PY
curl -f "${ME[@]}" -X POST -H 'Content-Type: application/json' \
  --data-binary "@$TMP/edit.json" "$BASE/api/jobs/$JOB/recaption" \
  | python3 -m json.tool | sed 's/^/   /'

for _ in $(seq 60); do
  STATUS=$(curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -c 'import sys,json;print(json.load(sys.stdin)["status"])')
  [[ "$STATUS" == "done" || "$STATUS" == "failed" ]] && break
  sleep 2
done
echo "   status=$STATUS"
[[ "$STATUS" == "done" ]] || { echo "   re-render did not finish"; exit 1; }

say "11. checking what actually got burned in"
ASS=$(docker exec captions-api cat "/data/work/$JOB.ass")
fails=0
want() {   # want <label> <pattern>  — must be in the burned subtitles
  if grep -q "$2" <<<"$ASS"; then echo "   ok    $1"; else echo "   FAIL  $1"; fails=1; fi
}
gone() {   # gone <label> <pattern>  — must not be
  if grep -q "$2" <<<"$ASS"; then echo "   FAIL  $1"; fails=1; else echo "   ok    $1"; fi
}
want "the correction reached the subtitles" 'SOMEBODY'
gone "the word it replaced is gone"         'NOBODY'
gone "the deleted word is gone"             'THIS\.'

if ! curl -f "${ME[@]}" "$BASE/api/jobs/$JOB" | python3 -c '
import sys, json
j = json.load(sys.stdin)
bad = 0
if not j["edited_at"]:  print("   FAIL  edited_at was never stamped"); bad = 1
# The mp4 they collected is not the mp4 on the server any more, so the row has
# to stop claiming they already have it.
if j["downloaded_at"]:  print("   FAIL  still marked as downloaded"); bad = 1
if not j["has_words"]:  print("   FAIL  the edited words were not kept"); bad = 1
print("   ok    %s captions, edited, ready to collect again" % j["caption_count"])
sys.exit(bad)
'; then fails=1; fi
[[ "$fails" -eq 0 ]] || { echo "   re-render checks failed"; exit 1; }

curl -f "${ME[@]}" -o "$TMP/out2.mp4" "$BASE/api/jobs/$JOB/download"
docker run --rm -v "$TMP:/t" -v /home/ubuntu/captions/proof:/p \
  --entrypoint ffmpeg captions-api:latest -hide_banner -loglevel error -y \
  -ss 1.60 -i /t/out2.mp4 -frames:v 1 /p/frame-edited.png
echo "   proof/frame-edited.png written"

say "PASS — frames written to captions/proof/"
