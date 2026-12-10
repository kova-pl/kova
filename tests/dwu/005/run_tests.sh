#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)
if [ -z "${KOVA:-}" ]; then
    if [ -x "$ROOT/build/kova" ]; then
        KOVA="$ROOT/build/kova"
    else
        KOVA=kova
    fi
fi
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dwu-005.XXXXXX")

cleanup() {
    rm -rf "$TMP"
}

trap cleanup EXIT HUP INT TERM

cd "$ROOT"
TMPDIR="$TMP" "$KOVA" test tests/dwu/005/deflate_test.kova "$@"
