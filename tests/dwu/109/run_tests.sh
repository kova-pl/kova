#!/usr/bin/env bash
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd -- "$here/../../.." && pwd -P)"
scratch="$(mktemp -d "$here/.verify.XXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT

python3 -B "$here/verify.py" "$scratch"

if [[ -n "${KEELC:-}" ]]; then
    compiler="$(command -v "$KEELC")"
elif [[ -x "$root/build/keelc" ]]; then
    compiler="$root/build/keelc"
elif compiler="$(command -v keelc)"; then
    :
elif [[ -x /Users/jihuayu/code/keel/build/keelc ]]; then
    compiler="/Users/jihuayu/code/keel/build/keelc"
else
    echo 'keelc is required for the Keel fixture checks. Set KEELC to a compiler path.' >&2
    exit 1
fi
compiler="$(cd -- "$(dirname -- "$compiler")" && pwd -P)/$(basename -- "$compiler")"

export TMPDIR="$scratch"
cd -- "$scratch"
for source in "$here/fixture.keel" edited.keel repair.keel missing.keel shadowing.keel; do
    "$compiler" fmt "$source" --check
    "$compiler" run "$source" --sanitize=mem
done
echo 'Keel formatting and memory sanitizer checks passed.'
