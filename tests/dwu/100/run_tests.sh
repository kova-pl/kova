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
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-100.XXXXXX")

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
    std/http/mw_timeout/clock.keel \
    std/http/mw_timeout/token.keel \
    std/http/mw_timeout/timeout.keel \
    std/http/mw_timeout/mw_timeout.keel \
    tests/dwu/100/main.keel
"$KEELC" check std/http/mw_timeout/clock.keel
"$KEELC" check std/http/mw_timeout/token.keel
"$KEELC" check std/http/mw_timeout/timeout.keel
"$KEELC" check std/http/mw_timeout/mw_timeout.keel
"$KEELC" check tests/dwu/100/main.keel

output=$("$KEELC" run tests/dwu/100/main.keel)
printf '%s\n' "$output"
printf '%s\n' "$output" >"$BUILD_TMP/regular.stdout"
diff -u tests/dwu/100/main.stdout "$BUILD_TMP/regular.stdout"

output=$("$KEELC" run --sanitize=mem tests/dwu/100/main.keel)
printf '%s\n' "$output"
printf '%s\n' "$output" >"$BUILD_TMP/sanitized.stdout"
diff -u tests/dwu/100/main.stdout "$BUILD_TMP/sanitized.stdout"

git diff --check
if rg -n '[[:blank:]]+$' \
    std/http/mw_timeout/clock.keel \
    std/http/mw_timeout/token.keel \
    std/http/mw_timeout/timeout.keel \
    std/http/mw_timeout/mw_timeout.keel \
    std/http/mw_timeout/README.md \
    tests/dwu/100/main.keel \
    tests/dwu/100/main.stdout \
    tests/dwu/100/run_tests.sh \
    tests/dwu/100/README.md; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi

printf 'dirty_files=0\n'
