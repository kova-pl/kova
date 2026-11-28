#!/usr/bin/env bash
set -euo pipefail

suite_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
keelc_bin=${KEELC_BIN:-/Users/jihuayu/code/keel/build/keelc}
suite="$suite_dir/regex_test.keel"
scratch=$(mktemp -d "$suite_dir/.regex-run.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

# Keep compiler scratch files and caches inside the suite's directory.
TMPDIR="$scratch" KEEL_CACHE_DIR="$scratch/cache" KEEL_GLOBAL_CACHE_DIR="$scratch/cache" \
    "$keelc_bin" test "$suite" | tee "$scratch/results"

expected=$(awk '/^test "/ { count++ } END { print count + 0 }' "$suite")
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
