#!/usr/bin/env bash
set -euo pipefail

suite_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
kova_bin=${KOVA_BIN:-kova}
suite="$suite_dir/regex_test.kova"
scratch=$(mktemp -d "$suite_dir/.regex-run.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

# Keep compiler scratch files and caches inside the suite's directory.
TMPDIR="$scratch" KEEL_CACHE_DIR="$scratch/cache" KEEL_GLOBAL_CACHE_DIR="$scratch/cache" \
    "$kova_bin" test "$suite" | tee "$scratch/results"

expected=$(awk '/^@test\(/ { count++ } END { print count + 0 }' "$suite")
awk -v expected="$expected" '
    /^\[PASS\] / { passed++ }
    /^\[SKIP(PED)?\]/ { skipped++ }
    END {
        if (expected == 0 || passed != expected || skipped > 0) {
            printf "Expected %d regex tests to pass, got %d passed and %d skipped\n",
                   expected, passed, skipped > "/dev/stderr"
            exit 1
        }
        printf "%d passed, 0 failed, 0 skipped (100%%)\n", passed
    }
' "$scratch/results"
