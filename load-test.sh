#!/usr/bin/env bash
# Pushes a batch of real speech clips through the LIVE workflow to prove the
# async render queue holds up: n8n executions must stay short while renders
# stack up behind a single ffmpeg slot.
#
#   ./load-test.sh [count]     default 12
#
# Costs about $0.001 per clip in Whisper calls.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck disable=SC1091
source .env
N=${1:-12}
B=http://127.0.0.1:8088
A=(-H "X-Captions-Token: ${CAPTIONS_TOKEN}")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

LINES=(
  "So here is the thing nobody tells you about starting over."
  "I spent two years doing it completely wrong before I noticed."
  "The fix took about ten minutes and cost me nothing at all."
  "Everybody asks me the same question, so here is the answer."
  "This one small change made the biggest difference for me."
  "Stop doing this immediately, it is costing you more than you think."
)

say "1. building $N clips with real speech"
docker run --rm -v "$T:/t" -e N="$N" --entrypoint bash captions-api:latest -c '
apt-get update -qq >/dev/null 2>&1 && apt-get install -y -qq espeak-ng >/dev/null 2>&1
LINES=("So here is the thing nobody tells you about starting over."
  "I spent two years doing it completely wrong before I noticed."
  "The fix took about ten minutes and cost me nothing at all."
  "Everybody asks me the same question, so here is the answer."
  "This one small change made the biggest difference for me."
  "Stop doing this immediately, it is costing you more than you think.")
COLOURS=(0x14213d 0x2b2d42 0x1d3557 0x3d405b 0x22223b 0x0b3954)
for i in $(seq 1 "$N"); do
  idx=$(( (i - 1) % 6 ))
  espeak-ng -v en-us -s 145 -w /t/s.wav "${LINES[$idx]}"
  ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "color=c=${COLOURS[$idx]}:size=1080x1920" -i /t/s.wav -shortest \
    -c:v libx264 -preset ultrafast -pix_fmt yuv420p -r 30 -c:a aac \
    "/t/clip-$(printf %03d "$i").mp4"
done
rm -f /t/s.wav; ls /t | wc -l' 2>&1 | tail -1 | sed 's/^/  clips: /'

say "2. uploading, three at a time (same as the browser)"
START=$(date +%s)
ls "$T"/clip-*.mp4 | xargs -P 3 -I{} curl -s "${A[@]}" -F "files=@{}" "$B/api/jobs" -o /dev/null
echo "  uploaded in $(( $(date +%s) - START ))s"

say "3. watching the queue drain"
printf '  %-6s %-6s %-8s %-8s %-7s %s\n' TIME BUSY QUEUE RENDER READY NOTE
LAST=""
for i in $(seq 1 900); do
  S=$(curl -s "${A[@]}" "$B/api/stats")
  LINE=$(echo "$S" | python3 -c '
import sys, json
d = json.load(sys.stdin)
c = d.get("counts", {})
print("{:<6} {:<8} {:<8} {:<7} eta {}s".format(
    d["busy"], d["queue_depth"], c.get("rendering", 0),
    d["pending_download"], d["eta_seconds"]))')
  [ "$LINE" != "$LAST" ] && { printf '  %-6s %s\n' "${i}s" "$LINE"; LAST=$LINE; }
  echo "$S" | grep -q '"busy": 0' && break
  sleep 2
done

say "4. result"
curl -s "${A[@]}" "$B/api/stats" | python3 -m json.tool | sed 's/^/  /'

say "5. n8n execution times (these must stay short)"
docker exec n8n-postgres psql -U n8n -d n8n -tAc "
select status,
       count(*) as n,
       round(avg(extract(epoch from (\"stoppedAt\" - \"startedAt\")))::numeric, 1) as avg_s,
       round(max(extract(epoch from (\"stoppedAt\" - \"startedAt\")))::numeric, 1) as max_s
from execution_entity
where \"workflowId\" = 'ReelCaptions001A' and \"startedAt\" > now() - interval '30 minutes'
group by status;" | sed 's/^/  /'

say "6. zip"
curl -s "${A[@]}" -o "$T/all.zip" -D "$T/h" "$B/api/download.zip?scope=ready"
grep -i 'x-clip-count' "$T/h" | tr -d '\r' | sed 's/^/  /'
ls -lh "$T/all.zip" | awk '{print "  zip size: " $5}'
python3 -c "
import zipfile, sys
z = zipfile.ZipFile('$T/all.zip')
bad = z.testzip()
print(f'  entries: {len(z.namelist())}  integrity: {\"OK\" if bad is None else bad}')
print('  first:', z.namelist()[0] if z.namelist() else '(none)')"

say "DONE"
