#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)
cd "$root"

compiler=${KOVA:-}
if [ -z "$compiler" ]; then
    for candidate in "$root/build/kova" "$root"/build/*/kova; do
        if [ -f "$candidate" ] && [ -x "$candidate" ]; then
            compiler=$candidate
            break
        fi
    done
fi
compiler=${compiler:-kova}
if ! command -v "$compiler" >/dev/null 2>&1; then
    printf 'Compiler not found or not executable: %s. Build kova or set KOVA.\n' "$compiler" >&2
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

"$compiler" build tests/dwu/008/rfc7541_test.kova -o "$work/rfc7541_test"
"$work/rfc7541_test"
"$compiler" build tests/dwu/008/rejection_test.kova -o "$work/rejection_test"
"$work/rejection_test"
"$compiler" test std/http/hpack/encoder_test.kova
