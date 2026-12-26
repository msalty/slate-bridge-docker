#!/bin/sh
# The Python tests, with the engine taken from a built image:
#   docker build -t slate-bridge . && bridge/test.sh [image]
set -eu
cd "$(dirname "$0")/.."
image=${1:-slate-bridge}
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
id=$(docker create "$image")
docker cp -q "$id:/usr/local/bin/slate-bridge-engine" "$temp/"
docker rm "$id" >/dev/null
SLATE_BRIDGE_ENGINE="$temp/slate-bridge-engine" python3 -m pytest -q bridge/tests
