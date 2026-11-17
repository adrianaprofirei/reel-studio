#!/usr/bin/env bash
# Daily backup of what cannot be rebuilt: the database and the key that seals it.
#
# Nothing else backs this service up. Losing data/jobs.db takes every account,
# workspace, prompt template, library index and generation record with it — and
# losing .env takes CAPTIONS_SECRET_KEY, without which every linked Google
# credential is unreadable and everyone re-uploads.
#
# What goes in each archive:
#   jobs.db   a consistent snapshot, taken inside the container with
#             `VACUUM INTO` — safe while the app is writing (WAL), and compact
#   .env      CAPTIONS_SECRET_KEY and CAPTIONS_TOKEN. This is why the directory
#             is 700 and every archive 600
#
# What does NOT: data/library (gigabytes of images) and the clips. They are the
# bulk of the disk, and a copy on the same disk would not survive the one
# failure that matters. Those need an off-box copy if they need one at all.
#
# Restore:
#   docker compose stop captions-api
#   tar xzf backups/captions-<ts>.tar.gz -C /tmp/r
#   cp /tmp/r/jobs.db data/jobs.db && rm -f data/jobs.db-wal data/jobs.db-shm
#   cp /tmp/r/.env .env        # only if .env itself was lost
#   docker compose up -d captions-api
#
# Cron, daily:
#   40 3 * * * /path/to/reel-studio/backup.sh >> /path/to/reel-studio/backups/backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"

BACKUP_DIR="$PWD/backups"
KEEP=14
TS=$(date +%Y%m%d-%H%M%S)
OUT="$BACKUP_DIR/captions-$TS.tar.gz"
SNAP="data/work/backup-$TS.db"          # data/ is /data inside the container

log() { echo "[$(date -Is)] $*"; }
fail() { log "ERROR: $*"; rm -f "$SNAP"; exit 1; }

umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

docker ps --format '{{.Names}}' | grep -qx captions-api \
  || fail "captions-api is not running — backup skipped"
[[ -f .env ]] || fail ".env is missing"

docker exec captions-api python -c "
import sqlite3, sys
src = sqlite3.connect('/data/jobs.db', timeout=30)
src.execute('VACUUM INTO ?', ('/data/work/backup-$TS.db',))
chk = sqlite3.connect('/data/work/backup-$TS.db')
ok = chk.execute('PRAGMA integrity_check').fetchone()[0]
users = chk.execute('SELECT count(*) FROM users').fetchone()[0]
gens = chk.execute('SELECT count(*) FROM generations').fetchone()[0]
print(f'{ok} users={users} generations={gens}')
sys.exit(0 if ok == 'ok' else 1)
" > "$BACKUP_DIR/.last-check" 2>&1 || fail "snapshot failed: $(cat "$BACKUP_DIR/.last-check")"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"; rm -f "$SNAP"' EXIT
cp "$SNAP" "$WORK/jobs.db"
cp .env "$WORK/.env"
tar czf "$OUT" -C "$WORK" jobs.db .env
chmod 600 "$OUT"

ls -1t "$BACKUP_DIR"/captions-*.tar.gz 2>/dev/null | tail -n "+$((KEEP + 1))" | xargs -r rm -f

log "backup ok: $(basename "$OUT") ($(du -h "$OUT" | cut -f1)) — $(cat "$BACKUP_DIR/.last-check") — $(ls -1 "$BACKUP_DIR"/captions-*.tar.gz | wc -l) archives kept"
