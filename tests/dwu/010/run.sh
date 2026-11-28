#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
compiler=${KOVAR_BIN:-${KEELC:-/Users/jihuayu/code/keel/build/keelc}}
work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-010.XXXXXX")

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
    "$root/std/time/tzdb/tzdb.keel" \
    "$root/tests/dwu/010/tzdb_test.keel"
TMPDIR="$work" "$compiler" build tests/dwu/010/tzdb_test.keel -o "$work/tzdb_test"
"$work/tzdb_test"
