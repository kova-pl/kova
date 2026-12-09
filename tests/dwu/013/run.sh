#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
if [ -n "${KEEL_BIN:-}" ]; then
    compiler=$KEEL_BIN
elif [ -n "${KOVA:-}" ]; then
    compiler=$KOVA
else
    compiler="$root/build/kova"
    if [ ! -x "$compiler" ]; then
        compiler=$(command -v kova 2>/dev/null || true)
    fi
fi
work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-013.XXXXXX")

cleanup() {
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
}
trap cleanup EXIT HUP INT TERM

if [ ! -x "$compiler" ]; then
    printf 'compiler not executable: %s\n' "$compiler" >&2
    exit 1
fi

cd "$root"
"$compiler" fmt --check \
    std/schema/json2020/types.kova \
    std/schema/json2020/value.kova \
    std/schema/json2020/number.kova \
    std/schema/json2020/uri.kova \
    std/schema/json2020/dialect.kova \
    std/schema/json2020/pattern.kova \
    std/schema/json2020/registry.kova \
    std/schema/json2020/validate.kova \
    std/schema/json2020/json2020.kova \
    tests/dwu/013/registry_test.kova \
    tests/dwu/013/validation_test.kova \
    tests/dwu/013/acceptance_test.kova

"$compiler" check std/schema/json2020/json2020.kova

"$compiler" build tests/dwu/013/registry_test.kova -o "$work/registry_test"
"$work/registry_test"

"$compiler" build tests/dwu/013/validation_test.kova -o "$work/validation_test"
"$work/validation_test"

"$compiler" build tests/dwu/013/acceptance_test.kova -o "$work/acceptance_test"
"$work/acceptance_test"
