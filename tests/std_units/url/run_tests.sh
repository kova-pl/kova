#!/usr/bin/env bash
set -euo pipefail

suite_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
keelc=${KEELC_BIN:-${1:-}}
if [[ -z "$keelc" ]]; then
    keelc="$suite_dir/../../../build/keelc"
    if [[ ! -x "$keelc" ]]; then
        keelc=/Users/jihuayu/code/keel/build/keelc
    fi
fi
if ! command -v "$keelc" >/dev/null; then
    printf 'Keel compiler not found: %s\n' "$keelc" >&2
    exit 1
fi

shopt -s nullglob
test_files=("$suite_dir"/*_test.keel)
if ((${#test_files[@]} == 0)); then
    printf 'No URL unit test files found in %s\n' "$suite_dir" >&2
    exit 1
fi

scratch_dir=$(mktemp -d "$suite_dir/.run.XXXXXXXX")
trap 'rm -rf -- "$scratch_dir"' EXIT

total=0
for test_file in "${test_files[@]}"; do
    if output=$(TMPDIR="$scratch_dir" KEEL_CACHE_DIR="$scratch_dir/cache" "$keelc" test "$test_file"); then
        printf '%s\n' "$output"
    else
        status=$?
        printf '%s\n' "$output"
        exit "$status"
    fi

    expected=$(awk '/^[[:space:]]*test[[:space:]]+"/ { count++ } END { print count+0 }' "$test_file")
    passed=$(awk '/^\[PASS\] / { count++ } END { print count+0 }' <<< "$output")
    if ((expected == 0 || passed != expected)); then
        printf '%s: expected %d tests to pass, got %d\n' "${test_file##*/}" "$expected" "$passed" >&2
        exit 1
    fi
    total=$((total + passed))
done

printf 'std.url: %d passed, 0 failed, 0 skipped\n' "$total"
