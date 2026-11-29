#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
if [[ -n "${KEELC:-}" ]]; then
    compiler="$(command -v "$KEELC")"
elif [[ -x "$root/build/keelc" ]]; then
    compiler="$root/build/keelc"
else
    compiler="$(command -v keelc)"
fi

scratch="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-166.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
export TMPDIR="$scratch"

cd "$root"
while IFS= read -r -d '' source; do
    "$compiler" check "$source"
done < <(find wasm/p2-host tests/dwu/166 -type f -name '*.keel' -print0)

while IFS= read -r -d '' source; do
    "$compiler" run "$source"
    "$compiler" run "$source" --sanitize=mem
done < <(find tests/dwu/166 -type f -name '*.keel' -print0)

"${PYTHON:-python3}" -B -m unittest discover -s "$here" -v
