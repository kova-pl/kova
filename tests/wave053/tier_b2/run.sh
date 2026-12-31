#!/usr/bin/env bash
set -euo pipefail

KOVA_BIN="${1:-kova}"
DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$DIR/../../.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/kova-tier-b2.XXXXXX")"
trap 'rm -rf "$TMP"' INT TERM EXIT

echo "=== [1/4] Bridge authoritative CBPIR metadata & checked-arith IR tests ==="
python3 -B -m unittest -v "$DIR/test_bridge_cbpir_b2.py"

echo "=== [2/4] CBPIR Tier B-2 unit tests (roles, noreturn, CguAnalysisV1, PCO SiteKey) ==="
if [[ "${KOVA_TIER_B2_SKIP_KOVA_TEST:-0}" == "1" ]]; then
    echo "SKIP [test_cbpir_b2_units.kova]: KOVA_TIER_B2_SKIP_KOVA_TEST=1"
else
    "$KOVA_BIN" test "$DIR/test_cbpir_b2_units.kova"
fi

echo "=== [3/4] LLVM IR noreturn & checked-arithmetic probe ==="
KOVA_DEBUG_BACKEND=llvm "$KOVA_BIN" build -O0 --emit-llvm "$REPO_ROOT/tests/wave052/audit_coro_pir/coro_arith_probe.kova" -o "$TMP/coro_arith.ll"
if ! grep -qE "declare .* @keel_trap_with_kind\(.*\).*noreturn" "$TMP/coro_arith.ll" && \
   ! grep -qE "attributes #[0-9]+ = \{[^}]*noreturn" "$TMP/coro_arith.ll"; then
    echo "FAIL: missing noreturn attribute on trap helpers in LLVM IR" >&2
    exit 1
fi
echo "PASS [llvm_ir_noreturn]: trap helper carries noreturn attribute"
if ! grep -q "sadd.with.overflow" "$TMP/coro_arith.ll"; then
    echo "FAIL: missing sadd.with.overflow checked arithmetic intrinsic in coro LLVM IR" >&2
    exit 1
fi
echo "PASS [llvm_ir_checked_arith]: sadd.with.overflow active in split coroutine"

echo "=== [4/4] Regression suite: tests/wave052/audit_coro_pir/run.sh ==="
bash "$REPO_ROOT/tests/wave052/audit_coro_pir/run.sh" "$KOVA_BIN"

echo "ALL wave053 tier_b2 checks PASSED"
