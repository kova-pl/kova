#!/usr/bin/env bash
set -euo pipefail

suite_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -n "${KEELC_BIN:-}" ]]; then
    keelc="$KEELC_BIN"
elif [[ -n "${1:-}" ]]; then
    keelc="$1"
else
    keelc="$suite_dir/../../../build/keelc"
fi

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

        expected=$(awk '/^@test\(/ { count++ } END { print count + 0 }' "$test_file")
        passed=$(awk '/^\[PASS\] / { ++count } END { print count + 0 }' <<< "$output")
        if (( expected == 0 || passed != expected )); then
            printf 'Expected %s declared tests to pass, saw %s passes for %s\n' "$expected" "$passed" "$test_file" >&2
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
