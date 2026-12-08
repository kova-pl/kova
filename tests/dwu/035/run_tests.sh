#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)

resolve_named_command() {
    command -v "$1" 2>/dev/null || true
}

resolve_kova() {
    if [ -n "${KOVA:-}" ]; then
        if [ -x "$KOVA" ]; then
            printf '%s\n' "$KOVA"
            return 0
        fi
        found=$(resolve_named_command "$KOVA")
        if [ -n "$found" ] && [ -x "$found" ]; then
            printf '%s\n' "$found"
            return 0
        fi
        printf 'KOVA is set but not executable: %s\n' "$KOVA" >&2
        return 1
    fi
    if [ -x "$ROOT/build/kova" ]; then
        printf '%s\n' "$ROOT/build/kova"
        return 0
    fi
    found=$(resolve_named_command kova)
    if [ -n "$found" ] && [ -x "$found" ]; then
        printf '%s\n' "$found"
        return 0
    fi
    printf 'kova not found; set KOVA or build the compiler\n' >&2
    return 127
}

KOVA=$(resolve_kova)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dwu-035.XXXXXX")

cleanup() {
    rm -rf "$TMP"
}

trap cleanup EXIT HUP INT TERM

cd "$ROOT"
for source in tests/dwu/035/*_noncopyable.keel; do
    diagnostic="$TMP/$(basename "$source").stderr"
    if "$KOVA" check "$source" >/dev/null 2>"$diagnostic"; then
        printf 'expected a compile error for %s\n' "$source" >&2
        exit 1
    fi
    if ! grep -q 'E0713' "$diagnostic"; then
        printf 'expected E0713 for %s\n' "$source" >&2
        cat "$diagnostic" >&2
        exit 1
    fi
done

for test_file in tests/dwu/035/*_test.keel; do
    TMPDIR="$TMP" "$KOVA" test "$test_file" "$@"
done
