#!/usr/bin/env bash
# verify_cmd: bash tests/verify/perf2_std_hotpaths/verify.sh
set -euo pipefail

cd "$(dirname "$0")/../../.."
export KOVA_STD_DIR="$PWD/std"
compiler=${KOVA_BIN:-${KOVA:-./build/kova}}
if [[ "$compiler" == ./build/kova && ! -x "$compiler" ]]; then
    compiler=kova
fi

log=$(mktemp "${TMPDIR:-/tmp}/perf2-verify.XXXXXX")
trap 'rm -f "$log"' EXIT
run_check() {
    if ! timeout 300 "$@" >"$log" 2>&1; then
        tail -n 80 "$log" >&2
        return 1
    fi
    printf 'PASS %s\n' "$*"
}

for suite in tests/verify/perf2_std_hotpaths/*_test.kova; do
    run_check "$compiler" test "$suite"
done
run_check python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466
run_check python3 -B scripts/audit_std_core_boundaries.py
