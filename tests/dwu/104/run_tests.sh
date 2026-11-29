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

    for compiler in "$ROOT"/build/*/keelc; do
        if [ -x "$compiler" ]; then
            printf '%s\n' "$compiler"
            return 0
        fi
    done

    if command -v keelc >/dev/null 2>&1; then
        command -v keelc
        return 0
    fi

    printf 'error: keelc not found; set KEELC or build %s\n' "$ROOT/build/keelc" >&2
    return 1
}

KEELC=$(resolve_compiler)
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-104.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"

"$KEELC" fmt --check \
    std/http/mw_log/mw_log.keel \
    tests/dwu/104/access_log_test.keel
"$KEELC" check std/http/mw_log/mw_log.keel
"$KEELC" check tests/dwu/104/access_log_test.keel

expected="DWU 104 access log PASS"
output=$("$KEELC" run tests/dwu/104/access_log_test.keel)
printf '%s\n' "$output"
if [ "$output" != "$expected" ]; then
    printf 'error: unexpected regular acceptance output\n' >&2
    exit 1
fi

output=$("$KEELC" run --sanitize=mem tests/dwu/104/access_log_test.keel)
printf '%s\n' "$output"
if [ "$output" != "$expected" ]; then
    printf 'error: unexpected sanitized acceptance output\n' >&2
    exit 1
fi

git diff --check
if rg -n '[[:blank:]]+$' \
    std/http/mw_log/mw_log.keel \
    std/http/mw_log/README.md \
    tests/dwu/104/access_log_test.keel \
    tests/dwu/104/run_tests.sh \
    tests/dwu/104/README.md; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi

cleanup
trap - EXIT HUP INT TERM
printf 'dirty_files=0\n'
