#!/bin/sh
# Send every export file to a running service. Safe to run repeatedly.
# Usage: BASE_URL=http://localhost:8000 API_KEY=... scripts/load.sh
set -eu
cd "$(dirname "$0")/../data"
post() {
  curl -fsS -X POST "$BASE_URL/v1/ingest-runs?kind=$1" -H "X-API-Key: $API_KEY" \
    -H 'Content-Type: application/json' --data-binary "@$2" |
    python3 -c 'import json,sys; r=json.load(sys.stdin); print(sys.argv[1], {k: r[k] for k in ("status","received","accepted","unchanged","quarantined")})' "$2"
}
for page in members_page_*.json; do post members "$page"; done
post claims recent_claims.json
curl -fsS "$BASE_URL/v1/status" -H "X-API-Key: $API_KEY" |
  python3 -c 'import json,sys; s=json.load(sys.stdin); print("members", s["members"]["total"], "contactable", s["members"]["contactable"], "safety", s["safety"]); print("fingerprint", s["fingerprint"])'
