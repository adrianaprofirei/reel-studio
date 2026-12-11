#!/bin/sh
# Rebuilds the caption-style previews the picker shows: app/static/styles/
# <style>.mp4 (a 4.6s loop, played on hover) and <style>.jpg (its poster).
#
# Run it after adding or changing a preset in ass-generator.js, then rebuild
# the captions-api image so the new files ship. Free: no transcription, the
# words are fixed in preview-ass.js, and the backdrop (preview-bg.jpg) is
# drawn, not filmed, so no one's footage ends up in the app.
#
#   workflow/build-previews.sh
set -eu
cd "$(dirname "$0")/.."
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p app/static/styles

docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/w:ro" -v "$TMP:/t" -w /w \
  --entrypoint node docker.n8n.io/n8nio/n8n:2.31.7 workflow/preview-ass.js /t

# fontsdir points at this folder's fonts/, so the previews use exactly the
# files the next image will install, whatever the current image has.
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/w" -v "$TMP:/t" -w /w \
  --entrypoint sh captions-api:latest -c '
set -eu
for a in /t/*.ass; do
  k=$(basename "$a" .ass)
  vf="subtitles=$a:fontsdir=fonts,scale=360:640:flags=lanczos"
  ffmpeg -v error -y -loop 1 -i workflow/preview-bg.jpg -t 4.6 -r 24 -vf "$vf" \
    -c:v libx264 -crf 27 -preset slow -pix_fmt yuv420p -an -movflags +faststart \
    "app/static/styles/$k.mp4"
  ffmpeg -v error -y -loop 1 -i workflow/preview-bg.jpg -t 4.6 -vf "$vf" \
    -ss "$(cat /t/$k.at)" -frames:v 1 -q:v 3 "app/static/styles/$k.jpg"
done'
ls -l app/static/styles
