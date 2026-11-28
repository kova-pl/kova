#!/usr/bin/env bash
set -euo pipefail

suite_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
compiler="${KEELC_BIN:-keelc}"
if ! compiler="$(command -v -- "$compiler")"; then
    printf 'Cannot find keelc. Add it to PATH or set KEELC_BIN to an executable compiler.\n' >&2
    exit 1
fi
if [[ "$compiler" != /* && "$compiler" != [A-Za-z]:/* ]]; then
    compiler="$PWD/$compiler"
fi
cd -- "$suite_dir/../../.."

tests=()
while IFS= read -r -d '' source; do
    tests+=("$source")
done < <(find "$suite_dir" -type f -name '*_test.keel' -print0)
if [[ ${#tests[@]} -eq 0 ]]; then
    printf 'No std.alloc unit test files found.\n' >&2
    exit 1
fi

run_suite() {
    local mode="$1"
    shift
    local source expected output passed total=0
    for source in "${tests[@]}"; do
        expected="$(awk '/^[[:space:]]*test[[:space:]]+"/ { count++ } END { print count + 0 }' "$source")"
        printf '\nRunning %s (%s)\n' "${source#"$suite_dir"/}" "$mode"
        if ! output="$("$compiler" test "$source" "$@" 2>&1)"; then
            printf '%s\n' "$output" >&2
            return 1
        fi
        printf '%s\n' "$output"
        passed="$(awk '/^\[PASS\] / { count++ } END { print count + 0 }' <<< "$output")"
        if [[ "$expected" -eq 0 || "$passed" -ne "$expected" ]]; then
            printf 'Expected %s declared tests to pass, saw %s passes.\n' "$expected" "$passed" >&2
            return 1
        fi
        total=$((total + passed))
    done
    printf '\nstd.alloc (%s) %s passed, 0 failed, 0 skipped\n' "$mode" "$total"
}

run_suite default
if compiler_help="$("$compiler" --help 2>&1)" && [[ "$compiler_help" == *"--sanitize=mem"* ]]; then
    run_suite memory-sanitized --sanitize=mem
else
    printf '\nkeelc does not advertise --sanitize=mem.\n'
fi
