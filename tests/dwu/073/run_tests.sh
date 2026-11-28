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

    if [ -x "$ROOT/build/macos-arm64-debug/keelc" ]; then
        printf '%s\n' "$ROOT/build/macos-arm64-debug/keelc"
        return 0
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

    printf 'error: keelc not found; set KEELC or build a local compiler\n' >&2
    return 1
}

KEELC=$(resolve_compiler)
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-073.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"

SOURCES="
std/http/h2_connection/types.keel
std/http/h2_connection/frame.keel
std/http/h2_connection/settings.keel
std/http/h2_connection/flow.keel
std/http/h2_connection/reset_guard.keel
std/http/h2_connection/header_block.keel
std/http/h2_connection/events.keel
std/http/h2_connection/stream.keel
std/http/h2_connection/connection.keel
std/http/h2_connection/shutdown_bridge.keel
std/http/h2_connection/transport.keel
std/http/h2_connection/h2_connection.keel
tests/dwu/073/handshake_test.keel
tests/dwu/073/engine_test.keel
"

CHECK_SOURCES="
std/http/h2_connection/h2_connection.keel
std/http/h2_connection/shutdown_bridge.keel
std/http/h2_connection/transport.keel
tests/dwu/073/handshake_test.keel
tests/dwu/073/engine_test.keel
"

# shellcheck disable=SC2086
"$KEELC" fmt --check $SOURCES
# shellcheck disable=SC2086
"$KEELC" check $CHECK_SOURCES

run_case() {
    name=$1
    sanitizer=$2
    expected=$3
    source=$4
    if [ "$sanitizer" = "mem" ]; then
        output=$("$KEELC" run --sanitize=mem "$source")
    else
        output=$("$KEELC" run "$source")
    fi
    printf '%s\n' "$output"
    if [ "$output" != "$expected" ]; then
        printf 'error: unexpected %s output (%s)\n' "$name" "$sanitizer" >&2
        exit 1
    fi
}

run_case "handshake" "regular" "DWU 073 handshake PASS" tests/dwu/073/handshake_test.keel
run_case "engine" "regular" "DWU 073 engine PASS" tests/dwu/073/engine_test.keel
run_case "handshake" "mem" "DWU 073 handshake PASS" tests/dwu/073/handshake_test.keel
run_case "engine" "mem" "DWU 073 engine PASS" tests/dwu/073/engine_test.keel

git diff --check
if git diff --cached --quiet; then
    :
else
    git diff --cached --check
fi

cleanup
trap - EXIT HUP INT TERM
printf 'tests=2 skipped=0 diff_check=clean\n'
