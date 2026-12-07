#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd "$here/../../.." && pwd -P)"

if [[ -n "${KEELC:-}" ]]; then
    compiler="$KEELC"
elif [[ -x "$root/build/kova" ]]; then
    compiler="$root/build/kova"
elif command -v kova >/dev/null 2>&1; then
    compiler="$(command -v kova)"
else
    printf 'error: kova not found; set KEELC or build %s/build/kova\n' "$root" >&2
    exit 1
fi

if [[ ! -x "$compiler" ]]; then
    if command -v "$compiler" >/dev/null 2>&1; then
        compiler="$(command -v "$compiler")"
    else
        printf 'error: compiler is not executable: %s\n' "$compiler" >&2
        exit 1
    fi
fi

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kova-dwu-038.XXXXXX")"
cleanup() {
    rm -rf "$scratch"
}
trap cleanup EXIT HUP INT TERM

export PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$scratch"
cd "$root"

"$compiler" fmt --check \
    std/unicode/properties/properties.keel \
    std/unicode/properties/tables.keel \
    tests/dwu/038/vectors.keel

python3 -B "$here/run_tests.py" --compiler "$compiler" --scratch "$scratch"
