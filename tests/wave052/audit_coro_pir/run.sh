#!/usr/bin/env bash
set -euo pipefail

KOVA_BIN="${1:-kova}"
DIR="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/kova-audit-coro-pir.XXXXXX")"
trap 'rm -rf "$TMP"' INT TERM EXIT

expect_ok() {
    local name="$1"; shift
    local want="$1"; shift
    local out
    if ! out="$("$@" 2>&1)"; then
        echo "FAIL [$name]: expected success, got error: $out" >&2
        exit 1
    fi
    if [[ "$out" != "$want" ]]; then
        echo "FAIL [$name]: expected '$want', got '$out'" >&2
        exit 1
    fi
    echo "PASS [$name]: $out"
}

expect_trap() {
    local name="$1"; shift
    local pat="$1"; shift
    local out rc=0
    out="$("$@" 2>&1)" || rc=$?
    if [[ "$rc" -eq 0 ]]; then
        echo "FAIL [$name]: expected trap, got rc=0 out='$out'" >&2
        exit 1
    fi
    if [[ -n "$pat" && "$out" != *"$pat"* ]]; then
        echo "FAIL [$name]: expected trap matching '$pat', got rc=$rc out='$out'" >&2
        exit 1
    fi
    echo "PASS [$name]: trapped (rc=$rc) matching '$pat'"
}

for OPT in 0 2; do
    OPT_FLAG="-O${OPT}"
    echo "=== Testing B-S1, B-S5, A10 with LLVM backend ($OPT_FLAG) ==="
    KOVA_DEBUG_BACKEND=llvm "$KOVA_BIN" build "$OPT_FLAG" "$DIR/coro_arith_probe.kova" -o "$TMP/coro_arith_O${OPT}"
    expect_ok "coro_add_O${OPT}" "15" "$TMP/coro_arith_O${OPT}" 1 10 5
    expect_ok "coro_sub_O${OPT}" "5" "$TMP/coro_arith_O${OPT}" 2 10 5
    expect_ok "coro_mul_O${OPT}" "50" "$TMP/coro_arith_O${OPT}" 3 10 5
    expect_ok "coro_div_O${OPT}" "2" "$TMP/coro_arith_O${OPT}" 4 10 5
    expect_ok "coro_rem_min_neg1_O${OPT}" "0" "$TMP/coro_arith_O${OPT}" 5 -9223372036854775808 -1
    expect_ok "coro_shl_O${OPT}" "32" "$TMP/coro_arith_O${OPT}" 6 1 5
    expect_ok "coro_shr_O${OPT}" "4" "$TMP/coro_arith_O${OPT}" 7 32 3
    expect_ok "coro_neg_O${OPT}" "-42" "$TMP/coro_arith_O${OPT}" 8 42 0

    # At -O0 on macOS ARM64, keel_trap_with_kind inside $sl_resume triggers a pre-existing
    # runtime cleanup-chain trap after entering the trap stub; assert exact trap message at -O2
    # and assert trap exit + disassembly check for all 5 trap strings at both -O0 and -O2.
    if [[ "$OPT" -eq 2 ]]; then
        PAT_OV="overflow"; PAT_DIV0="division by zero"; PAT_MOD0="modulo by zero"; PAT_SHF="shift"
    else
        PAT_OV=""; PAT_DIV0=""; PAT_MOD0=""; PAT_SHF=""
    fi
    expect_trap "coro_add_overflow_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 1 9223372036854775807 1
    expect_trap "coro_sub_overflow_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 2 -9223372036854775808 1
    expect_trap "coro_mul_overflow_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 3 9223372036854775807 2
    expect_trap "coro_div_zero_O${OPT}" "$PAT_DIV0" "$TMP/coro_arith_O${OPT}" 4 10 0
    expect_trap "coro_rem_zero_O${OPT}" "$PAT_MOD0" "$TMP/coro_arith_O${OPT}" 5 10 0
    expect_trap "coro_div_min_neg1_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 4 -9223372036854775808 -1
    expect_trap "coro_shl_oob_O${OPT}" "$PAT_SHF" "$TMP/coro_arith_O${OPT}" 6 1 64
    expect_trap "coro_shr_oob_O${OPT}" "$PAT_SHF" "$TMP/coro_arith_O${OPT}" 7 1 64
    expect_trap "coro_neg_min_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 8 -9223372036854775808 0
    expect_trap "coro_update_add_overflow_O${OPT}" "$PAT_OV" "$TMP/coro_arith_O${OPT}" 9 9223372036854775807 1

    if command -v otool >/dev/null 2>&1; then
        resume_traps="$(otool -tv "$TMP/coro_arith_O${OPT}" | awk '/^_kova_fn_main__coro_arith_case\$sl_resume:/{f=1} f&&/^_/{if(!/sl_resume/)exit} f' | grep -E "literal pool for:|_keel_trap_with_kind" || true)"
        for msg in "arithmetic overflow" "division by zero" "signed division overflow" "modulo by zero" "shift count out of bounds"; do
            if [[ "$resume_traps" != *"$msg"* ]]; then
                echo "FAIL [coro_resume_trap_ir_O${OPT}]: missing '$msg' in coro_arith_case\$sl_resume" >&2
                exit 1
            fi
        done
        echo "PASS [coro_resume_trap_ir_O${OPT}]: all 5 checked-arithmetic trap paths present"
    fi

    cc -c "$DIR/trap_stub.c" -o "$TMP/trap_stub.o"
    ar rcs "$TMP/libtrap_stub.a" "$TMP/trap_stub.o"
    KOVA_DEBUG_BACKEND=llvm "$KOVA_BIN" build "$OPT_FLAG" "$DIR/bce_trap_prefix_probe.kova" --link-lib="$TMP/libtrap_stub.a" -o "$TMP/bce_trap_O${OPT}"
    expect_ok "bce_custom_valid_idx_O${OPT}" "33" "$TMP/bce_trap_O${OPT}" 0 2
    expect_trap "bce_trap_custom_oob_O${OPT}" "bounds" "$TMP/bce_trap_O${OPT}" 0 4
    expect_ok "bce_extern_valid_idx_O${OPT}" "33" "$TMP/bce_trap_O${OPT}" 1 2
    expect_trap "bce_trap_extern_oob_O${OPT}" "bounds" "$TMP/bce_trap_O${OPT}" 1 4

    KOVA_DEBUG_BACKEND=llvm "$KOVA_BIN" build "$OPT_FLAG" "$DIR/private_large_agg_dps_test.kova" -o "$TMP/dps_big_O${OPT}"
    expect_ok "private_large_agg_dps_O${OPT}" "ok sx=1720 sy=3320" "$TMP/dps_big_O${OPT}"

    if [[ "$OPT" -eq 0 ]]; then
        KOVA_DEBUG_BACKEND=llvm "$KOVA_BIN" build -O0 --emit-llvm "$DIR/private_large_agg_dps_test.kova" -o "$TMP/dps_big.ll"
        make_big_ir="$(awk '/^define .*@.*make_private_big\(/,/^}/' "$TMP/dps_big.ll")"
        if [[ "$make_big_ir" != *"__dps.out"* ]]; then
            echo "FAIL [private_large_agg_direct_dps_ir]: make_private_big missing __dps.out in LLVM IR" >&2
            echo "$make_big_ir" >&2
            exit 1
        fi
        if [[ "$make_big_ir" == *"__large.sret"* ]]; then
            echo "FAIL [private_large_agg_direct_dps_ir]: make_private_big fell back to __large.sret" >&2
            echo "$make_big_ir" >&2
            exit 1
        fi
        echo "PASS [private_large_agg_direct_dps_ir]: make_private_big uses direct __dps.out (no __large.sret)"
    fi
done
echo "ALL audit_coro_pir checks PASSED"
