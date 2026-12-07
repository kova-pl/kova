#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)

# Resolution order: explicit KEELC override, repository build, then PATH.
if [ -z "${KEELC:-}" ]; then
    if [ -x "$ROOT/build/kova" ]; then
        KEELC="$ROOT/build/kova"
    elif command -v kova >/dev/null 2>&1; then
        KEELC=$(command -v kova)
    else
        printf 'error: kova not found; build ./build/kova, add it to PATH, or set KEELC\n' >&2
        exit 1
    fi
elif [ ! -x "$KEELC" ]; then
    if command -v "$KEELC" >/dev/null 2>&1; then
        KEELC=$(command -v "$KEELC")
    else
        printf 'error: KEELC does not name an executable: %s\n' "$KEELC" >&2
        exit 1
    fi
fi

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
