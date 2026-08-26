#!/usr/bin/env bash
# Splices nginx-captions.conf into the live n8n vhost, then validates and
# reloads. Reload is graceful — in-flight requests finish on the old workers.
#
# Safety: takes a timestamped backup first, runs `nginx -t` before touching the
# running server, and restores the backup if anything fails. The existing
# `location /` that proxies n8n is never modified.
#
#   sudo ./apply-nginx.sh          apply
#   sudo ./apply-nginx.sh --revert restore the most recent backup
set -euo pipefail
cd "$(dirname "$0")"

SITE=/etc/nginx/sites-available/n8n
SNIPPET="$PWD/nginx-captions.conf"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="${SITE}.bak-${STAMP}"

[[ $EUID -eq 0 ]] || { echo "run me with sudo" >&2; exit 1; }

if [[ "${1:-}" == "--revert" ]]; then
  LATEST=$(ls -1t "${SITE}".bak-* 2>/dev/null | head -1 || true)
  [[ -n "$LATEST" ]] || { echo "no backup to revert to" >&2; exit 1; }
  cp "$LATEST" "$SITE"
  nginx -t && systemctl reload nginx
  echo "reverted from $LATEST"
  exit 0
fi

if grep -q 'location /captions/' "$SITE"; then
  echo "already applied — /captions/ is present in $SITE"
  exit 0
fi

cp -a "$SITE" "$BACKUP"
echo "→ backed up to $BACKUP"

# Insert after the first `server_name` line, which is inside the 443 block.
python3 - "$SITE" "$SNIPPET" <<'PY'
import sys, pathlib
site = pathlib.Path(sys.argv[1])
block = "\n".join(
    l for l in pathlib.Path(sys.argv[2]).read_text().splitlines()
    if not l.startswith("#")
).strip("\n")

lines = site.read_text().splitlines(keepends=True)
for i, line in enumerate(lines):
    if line.strip().startswith("server_name "):
        lines.insert(i + 1, "\n" + block + "\n")
        break
else:
    raise SystemExit("could not find a server_name line to anchor to")
site.write_text("".join(lines))
PY

echo "→ validating"
if ! nginx -t; then
  cp "$BACKUP" "$SITE"
  echo "config rejected — restored the backup, nginx untouched" >&2
  exit 1
fi

echo "→ reloading"
systemctl reload nginx

sleep 1
if ! systemctl is-active --quiet nginx; then
  cp "$BACKUP" "$SITE"
  systemctl reload nginx || systemctl restart nginx
  echo "nginx unhealthy after reload — restored the backup" >&2
  exit 1
fi

echo
echo "applied. The n8n vhost still serves / as before; /captions/ is new."
echo "Open:  ${PUBLIC_BASE:-https://your-domain/captions}/"
