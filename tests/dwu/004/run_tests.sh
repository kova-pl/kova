#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
KEELC=${KEELC:-/Users/jihuayu/code/keel/build/keelc}
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-004.XXXXXX")

cleanup() {
    rm -rf "$BUILD_TMP"
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

for fixture in tests/dwu/004/*_test.keel; do
    printf '== %s\n' "$fixture"
    TMPDIR="$BUILD_TMP" "$KEELC" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KEELC" run "$fixture"
done

printf 'dwu/004: all fixtures passed\n'
