#!/usr/bin/env bash
# Run from a configured native source build. The Python environment must include pytest.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
build="$(cd "${1:-$root/build}" && pwd -P)"
cd "$root"
if ! grep -Fxq "CMAKE_HOME_DIRECTORY:INTERNAL=$root" "$build/CMakeCache.txt"; then
    echo "Expected a build configured from $root" >&2
    exit 2
fi
python3 -m pytest --version
python3 -B scripts/audit_stage1_boundaries.py
# Keep the same native runtime, SDK and code generation configuration for
# bootstrap and the application probes. Don't inherit a different installation.
unset KEEL_INSTALLED_ROOT KEEL_SOURCE_ROOT KEEL_STD_DIR KOVA_STD_DIR KEEL_BACKEND_RSP
export KEEL_GLOBAL_CACHE_DIR="$build/manager-cache"
bash scripts/verify_bootstrap.sh "$build"
python3 scripts/verify_stage2_no_stage0.py --build-dir "$build" \
    --rsp "$build/keel_backend_libs.rsp" "$build/kova-stage2" "$build/kova-stage3"
python3 tests/tooling/probe_seed_cell.py "$build"
export KOVA_BIN="$build/kova" KOVA="$build/kova"
python3 -m pytest -q --tb=short \
    tests/cli/test_{affine_branch_tail,arena_escape_and_budget_lint,arena_retirements}.py \
    tests/cli/test_{cacheable_quota,check_json_arena_release,compiler_domain_storage}.py \
    tests/cli/test_{copy_string,domain_boundaries,domain_renewal,domain_sources,kir_declaration_return}.py \
    tests/cli/test_{gated_send,generic_derive,manager_parity,scoped_arena}.py \
    tests/cli/test_progressive_lint_phase1.py::ProgressiveLintTests::test_agent_denies_unbounded_arena_constructors
# Verify the resulting compiler itself, independently of the producer.
KOVA_BIN="$build/kova-stage3" KOVA="$build/kova-stage3" \
    python3 -m pytest -q --tb=short tests/cli/test_{manager_parity,domain_renewal}.py
