#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)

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
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-043.XXXXXX")

cleanup() {
    rm -rf "$BUILD_TMP"
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

for fixture in tests/dwu/043/*_test.kova; do
    printf '== %s\n' "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" run "$fixture"
done

cleanup
trap - EXIT HUP INT TERM
printf 'dwu/043: all fixtures passed (dirty_files=0)\n'
