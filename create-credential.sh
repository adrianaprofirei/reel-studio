#!/usr/bin/env bash
# Creates the one n8n credential this pipeline needs: an HTTP Header Auth entry
# holding CAPTIONS_TOKEN, so the workflow can call captions-api.
#
# Additive and reversible — it inserts a single credential row and restarts
# nothing. Existing workflows are untouched. Delete it from the n8n UI to undo.
#
#   ./create-credential.sh
set -euo pipefail

cd "$(dirname "$0")"

if [[ ! -f .env ]]; then
  echo "no .env here — copy .env.example and set CAPTIONS_TOKEN" >&2
  exit 1
fi

# shellcheck disable=SC1091
source .env

: "${CAPTIONS_TOKEN:?CAPTIONS_TOKEN is empty in .env}"

CRED_ID="captionsTok0001A"   # must match workflow/build-workflow.py
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cat > "$TMP/cred.json" <<EOF
[
  {
    "id": "${CRED_ID}",
    "name": "captions-api token",
    "type": "httpHeaderAuth",
    "data": {
      "name": "X-Captions-Token",
      "value": "${CAPTIONS_TOKEN}"
    }
  }
]
EOF

echo "→ importing credential '${CRED_ID}' into the n8n container..."
docker cp "$TMP/cred.json" n8n:/tmp/captions-cred.json
docker exec n8n n8n import:credentials --input=/tmp/captions-cred.json
docker exec n8n rm -f /tmp/captions-cred.json

echo
echo "done. The credential is encrypted with the instance key like any other."
echo "Next: import workflow/reel-captions.json from the n8n UI, then activate it."
