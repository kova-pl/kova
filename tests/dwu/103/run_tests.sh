#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)

resolve_named_command() {
    command -v "$1" 2>/dev/null || true
}

resolve_keelc() {
    if [ -n "${KEELC:-}" ]; then
        if [ -x "$KEELC" ]; then
            printf '%s\n' "$KEELC"
            return 0
        fi
        found=$(resolve_named_command "$KEELC")
        if [ -n "$found" ] && [ -x "$found" ]; then
            printf '%s\n' "$found"
            return 0
        fi
        printf 'KEELC is set but not executable: %s\n' "$KEELC" >&2
        return 1
    fi
    if [ -x "$ROOT/build/keelc" ]; then
        printf '%s\n' "$ROOT/build/keelc"
        return 0
    fi
    if [ -x "/Users/jihuayu/code/keel/build/keelc" ]; then
        printf '%s\n' "/Users/jihuayu/code/keel/build/keelc"
        return 0
    fi
    found=$(resolve_named_command keelc)
    if [ -n "$found" ] && [ -x "$found" ]; then
        printf '%s\n' "$found"
        return 0
    fi
    printf 'keelc not found; set KEELC or build the compiler\n' >&2
    return 127
}

KEELC=$(resolve_keelc)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dwu-103.XXXXXX")

cleanup() {
    rm -rf "$TMP"
}

trap cleanup EXIT HUP INT TERM

cd "$ROOT"
"$KEELC" fmt --check \
    std/http/mw_compress/policy.keel \
    std/http/mw_compress/mw_compress.keel \
    tests/dwu/103/compression_test.keel
"$KEELC" check std/http/mw_compress/mw_compress.keel
"$KEELC" check tests/dwu/103/compression_test.keel
TMPDIR="$TMP" "$KEELC" test tests/dwu/103/compression_test.keel
TMPDIR="$TMP" "$KEELC" test tests/dwu/103/compression_test.keel --sanitize=mem

printf 'DWU 103 compression PASS\n'
