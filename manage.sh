#!/usr/bin/env bash
# Administration from the shell. Everything here can also be done from the web
# admin panel, except creating the very first account — nobody can sign in yet.
#
#   ./manage.sh create-admin you@company.com 'a-good-password' 'Your Name'
#   ./manage.sh list
#
# Run with no arguments to see every command.
set -euo pipefail
cd "$(dirname "$0")"

if ! docker ps --format '{{.Names}}' | grep -qx captions-api; then
  echo "captions-api is not running — start it with: docker compose up -d" >&2
  exit 1
fi

exec docker exec -i captions-api python manage.py "$@"
