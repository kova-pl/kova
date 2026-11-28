#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)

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
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-046.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"

SOURCE=std/sync/broadcast/broadcast.keel
TEST=tests/dwu/046/broadcast_test.keel

"$KEELC" fmt --check "$SOURCE" "$TEST"
"$KEELC" check "$SOURCE"
"$KEELC" check "$TEST"

regular=$("$KEELC" run "$TEST")
printf '%s\n' "$regular"
if [ "$regular" != "DWU 046 broadcast PASS" ]; then
    printf 'error: unexpected regular-run output\n' >&2
    exit 1
fi

sanitized=$("$KEELC" run "$TEST" --sanitize=mem)
printf '%s\n' "$sanitized"
if [ "$sanitized" != "DWU 046 broadcast PASS" ]; then
    printf 'error: unexpected sanitized-run output\n' >&2
    exit 1
fi

cleanup
trap - EXIT HUP INT TERM
printf 'dwu/046: FIFO, lag, close, timeout, MPMC, and zero-leak checks passed\n'
