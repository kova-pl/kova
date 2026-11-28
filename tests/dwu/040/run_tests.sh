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
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-040.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

"$KEELC" fmt --check std/time/zoned/zoned.keel tests/dwu/040/zoned_test.keel
"$KEELC" check std/time/zoned/zoned.keel
TMPDIR="$BUILD_TMP" "$KEELC" build tests/dwu/040/zoned_test.keel \
    -o "$BUILD_TMP/zoned_test"
"$BUILD_TMP/zoned_test"

cleanup
if [ -e "$BUILD_TMP" ]; then
    printf 'error: temporary build directory was not removed: %s\n' "$BUILD_TMP" >&2
    exit 1
fi
trap - EXIT HUP INT TERM
printf 'dwu/040: zoned date-time PASS (dirty_files=0)\n'
