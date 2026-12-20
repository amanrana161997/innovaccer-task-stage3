#!/bin/sh
# Usage: BASE_URL=http://localhost:8000 TOKEN=... sh scripts/load_sample.sh
set -e
cd "$(dirname "$0")/../data/harborview"
send() {
  curl -sS --fail-with-body -X POST -H "Authorization: Bearer $TOKEN" \
    --data-binary "@$2" "$BASE_URL/v1/imports/$1?file_name=$2"
  echo
}
for page in members_page_1.json members_page_2.json members_page_3.json; do
  send members "$page"
done
send members members_v2_delta.json
send claims recent_claims.json
