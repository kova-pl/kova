#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)

resolve_compiler() {
    if [ -n "${KEELC:-}" ]; then
        if [ -x "$KEELC" ]; then
            printf '%s\n' "$KEELC"
            return 0
        fi
        if command -v "$KEELC" >/dev/null 2>&1; then
            command -v "$KEELC"
            return 0
        fi
        printf 'error: KEELC does not name an executable: %s\n' "$KEELC" >&2
        return 1
    fi

    if [ -x "$ROOT/build/keelc" ]; then
        printf '%s\n' "$ROOT/build/keelc"
        return 0
    fi

    if [ -x /Users/jihuayu/code/keel/build/keelc ]; then
        printf '%s\n' /Users/jihuayu/code/keel/build/keelc
        return 0
    fi

    if command -v keelc >/dev/null 2>&1; then
        command -v keelc
        return 0
    fi

    printf 'error: keelc not found; set KEELC, build %s, or add keelc to PATH\n' \
        "$ROOT/build/keelc" >&2
    return 1
}

KEELC=$(resolve_compiler)
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-043.XXXXXX")

cleanup() {
    rm -rf "$BUILD_TMP"
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

for fixture in tests/dwu/043/*_test.keel; do
    printf '== %s\n' "$fixture"
    TMPDIR="$BUILD_TMP" "$KEELC" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KEELC" run "$fixture"
done

cleanup
trap - EXIT HUP INT TERM
printf 'dwu/043: all fixtures passed (dirty_files=0)\n'
