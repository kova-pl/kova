#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)
if [ -z "${KEELC:-}" ]; then
    if [ -x "$ROOT/build/kova" ]; then
        KEELC="$ROOT/build/kova"
    else
        KEELC=kova
    fi
fi
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dwu-005.XXXXXX")

cleanup() {
    rm -rf "$TMP"
}

trap cleanup EXIT HUP INT TERM

cd "$ROOT"
TMPDIR="$TMP" "$KEELC" test tests/dwu/005/deflate_test.keel "$@"
