#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
cd "$root"

compiler=${KEELC:-}
if [ -z "$compiler" ]; then
    for candidate in "$root/build/keelc" "$root"/build/*/keelc; do
        if [ -f "$candidate" ] && [ -x "$candidate" ]; then
            compiler=$candidate
            break
        fi
    done
fi
compiler=${compiler:-keelc}
if ! command -v "$compiler" >/dev/null 2>&1; then
    printf 'Compiler not found or not executable: %s. Build keelc or set KEELC.\n' "$compiler" >&2
    exit 1
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-008.XXXXXX")

cleanup() {
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
}
trap cleanup EXIT HUP INT TERM

"$compiler" build tests/dwu/008/rfc7541_test.keel -o "$work/rfc7541_test"
"$work/rfc7541_test"
"$compiler" build tests/dwu/008/rejection_test.keel -o "$work/rejection_test"
"$work/rejection_test"
