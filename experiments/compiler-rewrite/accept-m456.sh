#!/usr/bin/env bash
# Run against the compiler and SDK from this checkout. Every group is
# required. Keep the native executables and the diagnostic oracle report.
set -euo pipefail
cd "$(dirname "$0")/../.."
export KOVA_BIN="$PWD/build/kova" KOVA="$PWD/build/kova"
export PYTHONPATH="$PWD/tests/cli:$PWD"
dest=$(mktemp -d "$PWD/build/v051-m456.XXXXXXXX")
echo "M4 through M6 evidence in $dest"
python3 experiments/compiler-rewrite/dependencies.py
python3 -m pytest -q \
    tests/cli/test_hir_move_liveness.py tests/cli/test_domain_sources.py \
    tests/cli/test_v051_callback_effects.py tests/cli/test_effect_invariants.py \
    tests/cli/test_c4_scoped_mut_fn.py tests/cli/test_pir_semantic.py
for fixture in hir_lifetime_flow_test hir_function_snapshot_test; do
    "$KOVA_BIN" build "tests/stage1_conformance/$fixture.kova" --verify-llvm -o "$dest/$fixture"
    "$dest/$fixture"
done
for fixture in domain_sources pir_transform_witness pir_typed_relations pir_roundtrip_and_hash; do
    "$KOVA_BIN" test "tests/conformance/$fixture.kova"
done
cases=()
while IFS= read -r name; do
    cases+=(--case "$name")
done < <(cd tests/v051_baseline && python3 -c 'from cases import CASES
for case in CASES:
    if case.name.startswith(("callback", "write_before_")):
        print(case.name)')
test "${#cases[@]}" -ge 32
python3 tests/v051_baseline/run.py "$KOVA_BIN" --report "$dest/callbacks.json" "${cases[@]}"
