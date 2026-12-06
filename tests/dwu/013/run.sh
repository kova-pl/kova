#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
if [ -n "${KEEL_BIN:-}" ]; then
    compiler=$KEEL_BIN
elif [ -n "${KEELC:-}" ]; then
    compiler=$KEELC
else
    compiler="$root/build/keelc"
    if [ ! -x "$compiler" ]; then
        compiler="/Users/jihuayu/code/keel/build/keelc"
    fi
    if [ ! -x "$compiler" ]; then
        compiler=$(command -v keelc 2>/dev/null || true)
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
    std/schema/json2020/types.keel \
    std/schema/json2020/value.keel \
    std/schema/json2020/number.keel \
    std/schema/json2020/uri.keel \
    std/schema/json2020/dialect.keel \
    std/schema/json2020/pattern.keel \
    std/schema/json2020/registry.keel \
    std/schema/json2020/validate.keel \
    std/schema/json2020/json2020.keel \
    tests/dwu/013/registry_test.keel \
    tests/dwu/013/validation_test.keel \
    tests/dwu/013/acceptance_test.keel

"$compiler" check std/schema/json2020/json2020.keel

"$compiler" build tests/dwu/013/registry_test.keel -o "$work/registry_test"
"$work/registry_test"

"$compiler" build tests/dwu/013/validation_test.keel -o "$work/validation_test"
"$work/validation_test"

"$compiler" build tests/dwu/013/acceptance_test.keel -o "$work/acceptance_test"
"$work/acceptance_test"
