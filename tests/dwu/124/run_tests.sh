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

    if [ -n "${KEELC_BIN:-}" ]; then
        if [ -x "$KEELC_BIN" ]; then
            printf '%s\n' "$KEELC_BIN"
            return 0
        fi
        if command -v "$KEELC_BIN" >/dev/null 2>&1; then
            command -v "$KEELC_BIN"
            return 0
        fi
        printf 'error: KEELC_BIN does not name an executable: %s\n' "$KEELC_BIN" >&2
        return 1
    fi

    if [ -x "$ROOT/build/keelc" ]; then
        printf '%s\n' "$ROOT/build/keelc"
        return 0
    fi
    for compiler in "$ROOT"/build/*/keelc; do
        if [ -x "$compiler" ]; then
            printf '%s\n' "$compiler"
            return 0
        fi
    done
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
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-124.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"
export KEEL_LOCAL_CACHE_DIR="$BUILD_TMP/local-cache"
export KEEL_GLOBAL_CACHE_DIR="$BUILD_TMP/global-cache"

"$KEELC" fmt --check \
    std/rpc/core/core.keel \
    std/rpc/core/frame.keel \
    std/rpc/core/reply_io.keel \
    std/rpc/core/session.keel \
    tests/dwu/124/rpc_core_test.keel
"$KEELC" check std/rpc/core/core.keel
"$KEELC" check tests/dwu/124/rpc_core_test.keel

output=$("$KEELC" run tests/dwu/124/rpc_core_test.keel) || {
    status=$?
    printf '%s\n' "$output"
    exit "$status"
}
printf '%s\n' "$output"
if [ "$output" != "DWU 124 RPC core PASS" ]; then
    printf 'error: unexpected regular acceptance output\n' >&2
    exit 1
fi

output=$("$KEELC" run --sanitize=mem tests/dwu/124/rpc_core_test.keel) || {
    status=$?
    printf '%s\n' "$output"
    exit "$status"
}
printf '%s\n' "$output"
if [ "$output" != "DWU 124 RPC core PASS" ]; then
    printf 'error: unexpected sanitized acceptance output\n' >&2
    exit 1
fi

git diff --check

cleanup
trap - EXIT HUP INT TERM
printf 'dwu_124_rpc_core: suites=2 passed=2 failed=0 skipped=0\n'
status=$(git status --porcelain=v1 --untracked-files=all)
dirty_files=$(printf '%s\n' "$status" | awk 'NF { count++ } END { print count + 0 }')
printf 'dirty_files=%s\n' "$dirty_files"
