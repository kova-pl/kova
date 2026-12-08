#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)

resolve_compiler() {
    if [ -n "${KOVA:-}" ]; then
        if [ -x "$KOVA" ]; then
            printf '%s\n' "$KOVA"
            return 0
        fi
        if command -v "$KOVA" >/dev/null 2>&1; then
            command -v "$KOVA"
            return 0
        fi
        printf 'error: KOVA does not name an executable: %s\n' "$KOVA" >&2
        return 1
    fi

    if [ -x "$ROOT/build/kova" ]; then
        printf '%s\n' "$ROOT/build/kova"
        return 0
    fi
    if command -v kova >/dev/null 2>&1; then
        command -v kova
        return 0
    fi

    printf 'error: kova not found; set KOVA, build %s, or add kova to PATH\n' \
        "$ROOT/build/kova" >&2
    return 1
}

KOVA=$(resolve_compiler)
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

"$KOVA" fmt --check "$SOURCE" "$TEST"
"$KOVA" check "$SOURCE"
"$KOVA" check "$TEST"

regular=$("$KOVA" run "$TEST")
printf '%s\n' "$regular"
if [ "$regular" != "DWU 046 broadcast PASS" ]; then
    printf 'error: unexpected regular-run output\n' >&2
    exit 1
fi

sanitized=$("$KOVA" run "$TEST" --sanitize=mem)
printf '%s\n' "$sanitized"
if [ "$sanitized" != "DWU 046 broadcast PASS" ]; then
    printf 'error: unexpected sanitized-run output\n' >&2
    exit 1
fi

cleanup
trap - EXIT HUP INT TERM
printf 'dwu/046: FIFO, lag, close, timeout, MPMC, and zero-leak checks passed\n'
