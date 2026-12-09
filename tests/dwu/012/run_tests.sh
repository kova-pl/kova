#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
if [ -z "${KOVA:-}" ]; then
    if [ -f "$ROOT/build/kova" ] && [ -x "$ROOT/build/kova" ]; then
        KOVA="$ROOT/build/kova"
    else
        KOVA=kova
    fi
fi
BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-012.XXXXXX")

cleanup() {
    rm -rf "$BUILD_TMP"
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

fixture=tests/dwu/012/arena_evacuation_e0905.keel
printf '== %s\n' "$fixture"
if TMPDIR="$BUILD_TMP" "$KOVA" check "$fixture" >"$BUILD_TMP/evacuation.log" 2>&1; then
    printf 'Expected arena evacuation to fail with E0905\n' >&2
    exit 1
fi
if ! grep -Fq 'error[E0905]: evacuate requires an Evacuable value' "$BUILD_TMP/evacuation.log"; then
    cat "$BUILD_TMP/evacuation.log" >&2
    exit 1
fi
printf 'DWU 012 ring buffer evacuation rejected with E0905 PASS\n'

for fixture in tests/dwu/012/*_test.keel; do
    printf '== %s\n' "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" run "$fixture"
done

printf 'dwu/012: all fixtures passed\n'
