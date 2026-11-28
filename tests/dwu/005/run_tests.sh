#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)
KEELC=${KEELC:-/Users/jihuayu/code/keel/build/keelc}
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dwu-005.XXXXXX")

cleanup() {
    rm -rf "$TMP"
}

trap cleanup EXIT HUP INT TERM

cd "$ROOT"
TMPDIR="$TMP" "$KEELC" test tests/dwu/005/deflate_test.keel "$@"
