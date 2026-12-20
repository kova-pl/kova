#!/usr/bin/env bash
# Run in the same native build as verify_manager_bootstrap.sh. The runtime
# probes also link archives from this build, including the C ABI tests.
set -euo pipefail
cd "$(dirname "$0")/.."
build="$(cd "${1:-build}" && pwd -P)"
unset KEEL_INSTALLED_ROOT KEEL_SOURCE_ROOT KEEL_STD_DIR KOVA_STD_DIR KEEL_BACKEND_RSP
export KOVA_BIN="$build/kova" KOVA="$build/kova" KEEL_GLOBAL_CACHE_DIR="$build/closure-cache"
bash experiments/compiler-rewrite/accept-runtime.sh "$build"
python3 -m pytest -q --tb=short \
    tests/cli/test_{borrowing_callback,callback_parameter_ownership,consuming_closure,slice_owner_replace}.py \
    tests/cli/test_{method_receiver_bounds,owned_byte_string,containers_unique,cleanup_drain}.py \
    tests/cli/test_{dyn_once,m117_limit,m117_named_submission,m117_races,m117_scope_submission,m117_spawn_fields}.py \
    tests/cli/test_{owned_future_cleanup,scope_permit,m7_spawn_transfer,scoped_task_loans,scoped_task_writes}.py \
    tests/cli/test_{task_loan_fields,task_loan_relays,task_loan_sets,defer_fields,v051_capture,stdlib_spawn_api,c4_scoped_mut_fn}.py
KOVA_BIN="$build/kova-stage3" KOVA="$build/kova-stage3" \
    python3 -m pytest -q --tb=short tests/cli/test_{callback_parameter_ownership,m117_named_submission,owned_future_cleanup}.py
