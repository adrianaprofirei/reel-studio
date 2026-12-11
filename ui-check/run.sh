#!/usr/bin/env bash
# The interface, checked without touching anything real.
#
# A private copy of the app (app/ mounted read-only) runs with no network at
# all, seeded with a throwaway admin, workspaces, clips in every state, long
# reels, pictures, image edits and two first sign-ins. A headless browser in
# the same network namespace then drives and photographs every screen at 1440
# and 390 px (shoot.js), and the in-between widths 1024 and 800 (mid.js).
# It reports page errors, console errors, client-error beacons, sideways
# overflow (measured against what a phone actually shows), leftover yellow or
# dark surfaces, and controls whose keyboard focus is invisible.
#
#   ./ui-check/run.sh       screenshots and log.txt land in the folder it prints
#
# Pages are drawn in the app's real fonts, served from fonts/ (fonts.js), since
# the browser here cannot reach Google. To refresh them, fetch the css2 URL in
# app/static/index.html with a Chrome User-Agent into fonts/google.css and save
# every fonts.gstatic.com file it names under its own basename.
#
# Nothing here reaches Google, n8n or the live database. The live container is
# not touched; this one is called captions-ui-check and is removed at the end.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$(cd "$HERE/../app" && pwd)"
OUT="$(mktemp -d /tmp/captions-ui-check.XXXXXX)"
mkdir -p "$OUT/data" "$OUT/shots"; chmod 777 "$OUT/shots"
BROWSER=ghcr.io/browserless/chromium:v2.56.7

docker rm -f captions-ui-check >/dev/null 2>&1 || true
docker run -d --name captions-ui-check --network none --cpus 1 -m 700m \
  -v "$APP:/app:ro" -v "$OUT/data:/data" -v "$HERE:/seed:ro" \
  -e DATA_DIR=/data -e PUBLIC_BASE=http://127.0.0.1:8080 \
  -e CAPTIONS_TOKEN="$(openssl rand -hex 16)" -e CAPTIONS_SECRET_KEY="$(openssl rand -hex 32)" \
  -e N8N_WEBHOOK_URL=http://127.0.0.1:9/none \
  captions-api:latest >/dev/null
for _ in $(seq 1 60); do
  docker exec captions-ui-check python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')" 2>/dev/null && break
  sleep 0.5
done
SEED=$(docker exec captions-ui-check python /seed/seed.py | tail -1)
docker exec captions-ui-check python /seed/seed-extra.py >/dev/null
field() { echo "$SEED" | python3 -c "import json,sys;print(json.load(sys.stdin)['$1'])"; }
EMAIL=$(field email); PW=$(field pw); WS=$(field ws)

browse() {
  docker run --rm --network container:captions-ui-check --memory 1g --shm-size 256m \
    -v "$HERE:/work:ro" -v "$OUT/shots:/shots" -w /work --entrypoint node "$BROWSER" \
    "/work/$1" http://127.0.0.1:8080 "$EMAIL" "$PW" "$WS" /shots
}
browse shoot.js || echo "shoot.js exited $?"
echo "--- in-between widths"
browse mid.js || echo "mid.js exited $?"
echo "--- server errors"
docker logs captions-ui-check 2>&1 | grep -iE "error|traceback|exception|client-error" | grep -v "127.0.0.1:9" | tail -25 || true
docker rm -f captions-ui-check >/dev/null
echo
echo "$(grep -c '^ok ' "$OUT/shots/log.txt") ok, $(grep -c '^FAIL' "$OUT/shots/log.txt" || true) failed, $(grep -c '!!' "$OUT/shots/log.txt" || true) warnings"
echo "screenshots and log.txt: $OUT/shots"
