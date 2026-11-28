#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
cd "$root"

compiler="${KEELC:-}"
if [[ -z "$compiler" ]]; then
    if [[ -x "$root/build/keelc" ]]; then
        compiler="$root/build/keelc"
    elif command -v keelc >/dev/null 2>&1; then
        compiler=keelc
    else
        main_checkout="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"
        compiler="$main_checkout/build/keelc"
    fi
fi
if ! compiler="$(command -v "$compiler")"; then
    echo "keelc not found. Build it or set KEELC." >&2
    exit 1
fi
compiler="$(cd "$(dirname "$compiler")" && pwd)/$(basename "$compiler")"
KEELC="$compiler" PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}" python3 -B "$here/test_bundle.py" -v
