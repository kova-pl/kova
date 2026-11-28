#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

if [[ -n "${KEELC:-}" ]]; then
    compiler="$KEELC"
elif [[ -x "$root/build/keelc" ]]; then
    compiler="$root/build/keelc"
elif [[ -x "/Users/jihuayu/code/keel/build/keelc" ]]; then
    compiler="/Users/jihuayu/code/keel/build/keelc"
else
    compiler="$(command -v keelc || true)"
fi

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'compiler not executable: %s\n' "${compiler:-keelc}" >&2
    exit 1
fi

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-037.XXXXXX")"

cleanup() {
    local code=$?
    rm -rf "$scratch"
    if [[ -e "$scratch" ]]; then
        code=1
    elif [[ $code -eq 0 ]]; then
        printf 'dirty_files=0\n'
    fi
    exit $code
}
trap cleanup EXIT

cd "$root"
"$compiler" fmt --check \
    "$root/std/fs/capability/capability.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"
TMPDIR="$scratch" "$compiler" run "$here/main.keel" >"$scratch/stdout"
cat "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"
