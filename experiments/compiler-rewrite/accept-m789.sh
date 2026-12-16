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
python3 tests/v051_owner/run.py "$KOVA_BIN" --report "$dest/owner.json"
python3 tests/v051_baseline/dyn_ownership.py "$KOVA_BIN"
python3 -m pytest -q \
    tests/cli/test_scoped_task_loans.py tests/cli/test_thread_capability.py \
    tests/cli/test_v051_quota_transfer.py tests/cli/test_m7_spawn_transfer.py \
    tests/cli/test_v051_dyn_clients.py tests/cli/test_entity_incarnation.py \
    tests/cli/test_pattern_view_return.py tests/cli/test_entity_short_lease.py \
    tests/cli/test_generic_callback_context.py
"$KOVA_BIN" test tests/conformance/rt_task_scope_permit_p0.kova
"$KOVA_BIN" test tests/conformance/task_local_pump.kova
"$KOVA_BIN" build tests/stage1_conformance/v051_frame_contract.kova --verify-llvm -o "$dest/frame"
status=0
"$dest/frame" || status=$?
test "$status" -eq 42
python3 tests/v051_baseline/run.py "$KOVA_BIN" --report "$dest/actual.json"
