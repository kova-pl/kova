#!/usr/bin/env bash
set -euo pipefail

suite_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
keelc="${KEELC_BIN:-${1:-/Users/jihuayu/code/keel/build/keelc}}"

find "$suite_dir" -type f -name '*.keel' -print0 | (
    total=0
    while IFS= read -r -d '' test_file; do
        printf 'Running %s\n' "${test_file#"$suite_dir"/}"
        status=0
        output=$("$keelc" test "$test_file") || status=$?
        printf '%s\n' "$output"
        if (( status != 0 )); then
            exit "$status"
        fi

        passed=$(awk '/^\[PASS\] / { ++count } END { print count + 0 }' <<< "$output")
        if (( passed == 0 )); then
            printf 'No passing tests reported for %s\n' "$test_file" >&2
            exit 1
        fi
        total=$((total + passed))
    done

    if (( total == 0 )); then
        printf 'No .keel test files found in %s\n' "$suite_dir" >&2
        exit 1
    fi
    printf '%d std.iter tests passed\n' "$total"
)
