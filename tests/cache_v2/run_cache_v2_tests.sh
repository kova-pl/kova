#!/usr/bin/env bash
set -euo pipefail

suite_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$suite_dir/../.." && pwd)
compiler=${KOVAR_BIN:-${KEEL_BIN:-}}
if [[ -z "$compiler" ]]; then
    compiler="$repo_root/build/kovar"
    if [[ ! -x "$compiler" ]]; then
        compiler="$repo_root/build/keelc"
    fi
fi

if [[ ! -f "$compiler" || ! -x "$compiler" ]]; then
    printf 'Compiler is missing or not executable: %s\nSet KOVAR_BIN or KEEL_BIN to its path.\n' "$compiler" >&2
    exit 2
fi

exec "${PYTHON:-python3}" "$suite_dir/test_cache_v2_stress.py" "$compiler" "$@"
