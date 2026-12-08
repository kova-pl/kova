#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)

# Resolution order: explicit KOVA override, repository build, then PATH.
if [ -z "${KOVA:-}" ]; then
    if [ -x "$ROOT/build/kova" ]; then
        KOVA="$ROOT/build/kova"
    elif command -v kova >/dev/null 2>&1; then
        KOVA=$(command -v kova)
    else
        printf 'error: kova not found; build ./build/kova, add it to PATH, or set KOVA\n' >&2
        exit 1
    fi
elif [ ! -x "$KOVA" ]; then
    if command -v "$KOVA" >/dev/null 2>&1; then
        KOVA=$(command -v "$KOVA")
    else
        printf 'error: KOVA does not name an executable: %s\n' "$KOVA" >&2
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
    TMPDIR="$BUILD_TMP" "$KOVA" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" run "$fixture"
done

printf 'dwu/004: all fixtures passed\n'
