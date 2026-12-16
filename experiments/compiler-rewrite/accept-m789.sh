#!/usr/bin/env bash
# All commands must use the runtime and SDK paired with this checkout.
set -euo pipefail
cd "$(dirname "$0")/../.."
export KOVA_BIN="$PWD/build/kova" KOVA="$PWD/build/kova"
export PYTHONPATH="$PWD/tests/cli:$PWD"
dest=$(mktemp -d "$PWD/build/v051-m789.XXXXXXXX")
echo "M7 through M9 evidence in $dest"
python3 tests/v051_carriers/test_trace.py
python3 tests/v051_carriers/run.py "$KOVA_BIN" --report "$dest/carriers"
python3 tests/v051_carriers/check_cleanup.py "$KOVA_BIN" --report "$dest/cleanup"
python3 tests/v051_owner/run.py "$KOVA_BIN" --report "$dest/owner.json"
python3 tests/v051_baseline/dyn_ownership.py "$KOVA_BIN"
python3 -m pytest -q \
    tests/cli/test_scoped_task_loans.py tests/cli/test_thread_capability.py \
    tests/cli/test_v051_quota_transfer.py tests/cli/test_m7_spawn_transfer.py \
    tests/cli/test_v051_dyn_clients.py tests/cli/test_entity_incarnation.py \
    tests/cli/test_pattern_view_return.py tests/cli/test_entity_short_lease.py \
    tests/cli/test_task_loan_sets.py tests/cli/test_scoped_task_writes.py \
    tests/cli/test_v051_frame_affinity.py tests/cli/test_task_loan_fields.py \
    tests/cli/test_task_loan_relays.py tests/cli/test_defer_fields.py \
    tests/cli/test_file_drop.py \
    tests/cli/test_drop_suspension.py tests/cli/test_v051_object_ownership.py \
    tests/cli/test_v051_generic_containers.py tests/cli/test_v047_p0_dyn_abi_fixes.py \
    tests/cli/test_cleanup_drain.py tests/cli/test_dyn_frame_cleanup.py \
    tests/cli/test_v051_instance_linkage.py tests/cli/test_generic_callback_context.py
"$KOVA_BIN" test tests/conformance/rt_task_scope_permit_p0.kova
"$KOVA_BIN" test tests/conformance/task_local_pump.kova
"$KOVA_BIN" test tests/conformance/task_cleanup_drain.kova
"$KOVA_BIN" test tests/conformance/pir_scoped_reads.kova
"$KOVA_BIN" test tests/conformance/pir_read_relay.kova
"$KOVA_BIN" test tests/conformance/pir_read_drain.kova
"$KOVA_BIN" test tests/conformance/pir_exclusive.kova
for case_name in v1_hardening_s0_cancel_exit v1_p1_s0_cancel v1_hardening_s1_cleanup; do
    cancel=tests/stage1_conformance/$case_name
    "$KOVA_BIN" build "$cancel.kova" --verify-llvm --coro-mode=stackless -o "$dest/$case_name"
    "$dest/$case_name" > "$dest/$case_name.stdout"
    diff -u "$cancel.stdout" "$dest/$case_name.stdout"
done
"$KOVA_BIN" build tests/stage1_conformance/v051_frame_contract.kova --verify-llvm -o "$dest/frame"
status=0
"$dest/frame" || status=$?
test "$status" -eq 42
python3 tests/v051_baseline/run.py "$KOVA_BIN" --report "$dest/actual.json"
