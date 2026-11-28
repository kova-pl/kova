#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
if [ -n "${KOVAR_BIN:-}" ]; then
    compiler=$KOVAR_BIN
elif [ -n "${KEELC:-}" ]; then
    compiler=$KEELC
else
    compiler="$root/build/keelc"
    if [ ! -x "$compiler" ]; then
        compiler=$(command -v keelc 2>/dev/null || true)
    fi
fi
work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-010.XXXXXX")

cleanup() {
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
}
trap cleanup EXIT HUP INT TERM

if [ -z "$compiler" ]; then
    printf 'compiler not found\n' >&2
    exit 1
fi

if [ ! -x "$compiler" ]; then
    printf 'compiler not executable: %s\n' "$compiler" >&2
    exit 1
fi

cd "$root"
"$compiler" fmt --check \
    "$root/std/time/tzdb/tzdb.keel" \
    "$root/tests/dwu/010/tzdb_test.keel"
TMPDIR="$work" "$compiler" build tests/dwu/010/tzdb_test.keel -o "$work/tzdb_test"
"$work/tzdb_test"
