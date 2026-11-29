#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-105.XXXXXX")"
compiler="${KEELC:-$root/build/keelc}"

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
    printf 'error: missing compiler at %s\n' "$compiler" >&2
    exit 1
fi

cd "$root"
export TMPDIR="$scratch/tmp"
mkdir -p "$TMPDIR"

"$compiler" fmt --check \
    "$root/std/http/mw_recovery/mw_recovery.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"

run_case() {
    local label="$1"
    shift
    local output="$scratch/$label.stdout"
    "$compiler" run "$here/main.keel" "$@" >"$output"
    diff -u "$here/main.stdout" "$output"
}

run_case regular
run_case mem --sanitize=mem

git diff --check
if rg -n '[[:blank:]]+$' \
    "$root/std/http/mw_recovery/mw_recovery.keel" \
    "$root/std/http/mw_recovery/README.md" \
    "$here/main.keel" \
    "$here/main.stdout" \
    "$here/run_tests.sh" \
    "$here/README.md"; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
    printf 'dirty worktree:\n%s\n' "$(git status --porcelain)" >&2
    exit 1
fi

printf 'dirty_files=0\n'
