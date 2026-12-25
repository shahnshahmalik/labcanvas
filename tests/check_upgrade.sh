#!/usr/bin/env bash
# Upgrade a dashboard from the public 0.4.0 image to the image given, the way the release notes say, and back.
# Usage: tests/check_upgrade.sh <image>
set -euo pipefail
new=$1 old=ghcr.io/shahnshahmalik/labcanvas:0.4.0 port=8083
here=$(cd "$(dirname "$0")/.." && pwd); dir=$(mktemp -d)/upgrade; mkdir "$dir"; cd "$dir"
trap 'docker compose --profile helper --profile scripts logs --tail 30; docker compose --profile helper --profile scripts down -v' EXIT

use() {  # <compose file> <image>: like replacing compose.yaml and pulling
  sed "s|image: ghcr.io/.*|image: $2|; s|\"8080:8080\"|\"$port:8080\"|; s|container_name: labcanvas|container_name: upgrade|" "$1" > compose.yaml
  docker compose "${@:3}" up -d
  for _ in $(seq 30); do curl -sf localhost:$port/ >/dev/null && break; sleep 1; done
}
api() { curl -sf -b jar -c jar -H 'X-LabCanvas: 1' "localhost:$port/api$1" "${@:2}"; }
kept() {
  test "$(curl -s -o /dev/null -w '%{http_code}' localhost:$port/api/widgets)" = 401   # still locked
  rm -f jar; api /auth/login --json '{"password": "tulip harbor ninety"}' >/dev/null
  api /widgets | jq -S 'map({id, title, x, y, w, h, config}) | sort_by(.id)' > now.json; diff before.json now.json
  test "$(api "/widgets/$note/storage/text" | jq -r .value)" = "keep me"
  api /secrets | grep -q MY_KEY
  test "$(api /theme | jq -r .id)" = paper
}

curl -sfo old.yaml https://raw.githubusercontent.com/shahnshahmalik/labcanvas/v0.4.0/compose.yaml
use old.yaml "$old"
api /auth/setup --json '{"password": "tulip harbor ninety"}' >/dev/null
note=$(api /widgets | jq -r '.[] | select(.title == "Notes").id')
api "/widgets/$note/storage/text" -X PUT --json '{"value": "keep me"}'
api /secrets/MY_KEY -X PUT --json '{"value": "secret"}'
api /theme -X PUT --json '{"id": "paper"}' >/dev/null
api /widgets | jq -S 'map({id, title, x, y, w, h, config}) | sort_by(.id)' > before.json
test "$(jq length before.json)" -ge 5
kept; echo "0.4.0 is set up"

use "$here/compose.yaml" "$new"
kept; echo "upgraded: everything is kept"
test "$(api /tasks | jq '.tasks | length')" = 0
test "$(docker compose ps -q | wc -l)" = 1   # nothing new runs by itself
api "/widgets/$note" -X DELETE
api "/history/$(api /history | jq -r '.[0].id')/undo" -X POST >/dev/null
kept; echo "undo brings a widget back with its data"
use "$here/compose.yaml" "$new" --profile helper --profile scripts
test "$(docker compose --profile helper --profile scripts ps -q --status running | wc -l)" = 3
kept; echo "the optional parts start"
docker compose --profile helper --profile scripts down

use old.yaml "$old"
kept; echo "going back to 0.4.0 works"
