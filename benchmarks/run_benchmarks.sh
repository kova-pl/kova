#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )); then
    printf 'Usage: %s [compiler-build-directory]\n' "${0##*/}" >&2
    exit 2
fi

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
compiler_dir=$(cd -- "${1:-$root/build/macos-arm64-release}" && pwd -P)
compiler="$compiler_dir/keelc"
if [[ ! -x "$compiler" ]]; then
    printf 'Keel compiler missing or not executable: %s\n' "$compiler" >&2
    exit 1
fi

run_dir=$(mktemp -d "${TMPDIR:-/tmp}/keel-bench.XXXXXXXX")
trap 'rm -rf -- "$run_dir"' EXIT
cd -- "$run_dir"
export TMPDIR="$run_dir"

source="$root/benchmarks/bench_keel.keel"
"$compiler" build "$source" -O3 -o "$run_dir/bench_keel"

if ! results=$("$run_dir/bench_keel"); then
    printf '%s\n' "$results" >&2
    exit 1
fi

LC_ALL=C awk -F '\t' '
    NF != 4 || $2 !~ /^[0-9]+$/ || $3 !~ /^[0-9]+$/ || $4 !~ /^[0-9]+$/ ||
        $2 <= 0 || $3 <= 0 || $4 <= 0 { invalid = 1; next }
    { rows[NR] = sprintf("| %s | %s | %.6f | %s | %.3f |", $1, $2, $3 / 1000000, $4, $3 / $2) }
    END {
        if (invalid || NR != 4) {
            print "Invalid benchmark output" > "/dev/stderr"
            exit 1
        }
        print "| Workload | Operations | Wall time (ms) | Ops/sec | Mean ns/op |"
        print "| --- | ---: | ---: | ---: | ---: |"
        for (i = 1; i <= NR; ++i) print rows[i]
    }
' <<< "$results"
