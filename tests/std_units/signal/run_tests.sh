#!/usr/bin/env bash
set -euo pipefail

suite_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
kova="${KOVA_BIN:-kova}"
compiler="$(command -v -- "$kova")" || {
    printf 'Keel compiler not found: %s\n' "$kova" >&2
    exit 1
}
case "$compiler" in
    /*) ;;
    *) compiler="$PWD/$compiler" ;;
esac

scratch="$(mktemp -d "$suite_dir/.signal-test.XXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
export TMPDIR="$scratch" KEEL_GLOBAL_CACHE_DIR="$scratch/cache" KEEL_CACHE_DIR="$scratch/cache"
export TMP="$scratch" TEMP="$scratch"
# Cache GC normally runs in a detached process. All cache files here
# belong to this invocation and are deleted by the exit trap.
export KOVA_CACHE_GC_INTERVAL_SECONDS=disabled
cd -- "$scratch"

"${CC:-cc}" -std=c11 -c "$suite_dir/process_signals.c" -o process_signals.o
source_file="$suite_dir/signal_test.kova"
expected="$(sed -n 's/^@test("\(.*\)")$/[PASS] \1/p' "$source_file")"
if ! "$compiler" test "$source_file" --link-lib="$scratch/process_signals.o" > result.log; then
    cat result.log
    exit 1
fi
cat result.log
passed="$(sed -n '/^\[PASS\] /p' result.log)"
if [[ -z "$expected" || "$passed" != "$expected" ]]; then
    printf 'Expected every declared signal test to pass.\n' >&2
    exit 1
fi
printf '%s passed, 0 failed, 0 skipped\n' "$(printf '%s\n' "$passed" | wc -l | tr -d '[:space:]')"
