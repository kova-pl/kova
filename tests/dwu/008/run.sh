#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
compiler=${KEELC:-/Users/jihuayu/code/keel/build/keelc}
work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-008.XXXXXX")

cleanup() {
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$root"
"$compiler" build tests/dwu/008/rfc7541_test.keel -o "$work/rfc7541_test"
"$work/rfc7541_test"
"$compiler" build tests/dwu/008/rejection_test.keel -o "$work/rejection_test"
"$work/rejection_test"
