#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
compiler="${KEELC:-$root/build/keelc}"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-102.XXXXXX")"

cleanup() {
    local code=$?
    if [ -d "$scratch" ]; then
        find "$scratch" -mindepth 1 -delete
        rmdir "$scratch"
    fi
    exit "$code"
}
trap cleanup EXIT HUP INT TERM

if [ ! -x "$compiler" ]; then
    printf 'error: no executable compiler at %s\n' "$compiler" >&2
    exit 1
fi

export TMPDIR="$scratch"
cd "$root"

"$compiler" fmt --check \
    "$root/std/http/mw_cors/mw_cors.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"

run_case() {
    local label="$1"
    local expected="$2"
    shift 2
    local output="$scratch/$label.stdout"
    "$compiler" run "$here/main.keel" "$@" >"$output"
    diff -u "$expected" "$output"
}

run_case regular "$here/main.stdout"
run_case mem "$here/main.stdout" --sanitize=mem

git diff --check
if rg -n '[[:blank:]]+$' \
    "$root/std/http/mw_cors/mw_cors.keel" \
    "$root/std/http/mw_cors/README.md" \
    "$here/main.keel" \
    "$here/main.stdout" \
    "$here/run_tests.sh" \
    "$here/README.md"; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi

printf 'dirty_files=0\n'
