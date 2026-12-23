#!/usr/bin/env bash
# verify_cmd: bash scripts/verify_assert_eq.sh
set -euo pipefail
cd "$(dirname "$0")/.."

(
  export KOVA_BIN="$PWD/build/kova"
  export KEEL_SOURCE_ROOT="$PWD"
  export KOVA_RT_LIB="$PWD/build/libkeel_rt.a"
  export KOVA_LLVM_BRIDGE_PATH="$PWD/build/libkova_llvm_bridge.dylib"
  export KOVA_NO_CACHE=1

  cmake --build build --target kova_llvm_bridge keel_rt
  "$KOVA_BIN" run tests/kov_1796_indirect_fnptr_abi_test.kova
  "$KOVA_BIN" run tests/std_units/task/test_local_named_slots.kova
  "$KOVA_BIN" run tests/std_units/task/test_local_named_slots.kova --release
  uv run --no-project --with pytest python -B -m pytest -q tests/cli/test_assert_eq_diagnostics.py
)
python3 -B scripts/check_cpp_loc_guard.py
python3 -B tests/std_units/test_bits_lowering.py
build/kova test tests/std_units/bits/operations_test.kova --verify-llvm
build/kova test tests/std_units/bytes/u64_window_test.kova --verify-llvm
python3 -B scripts/audit_stage1_boundaries.py
python3 -B scripts/audit_std_core_boundaries.py
python3 -B scripts/check_arch_ratchet.py
git diff --check
