#!/usr/bin/env bash
# verify_cmd: bash tests/verify/vt_stackless_spawn/verify.sh
set -euo pipefail
cd "$(dirname "$0")/../../.."
build_dir="${KOVA_BUILD_DIR:-build-mac-rel}"
export KOVA_CGU_JOBS=2
cmake --build "$build_dir" --target kova -j 2
python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466
python3 -B scripts/audit_stage1_boundaries.py
python3 -B scripts/audit_std_core_boundaries.py
KOVA_BIN="$build_dir/kova" python3 -B tests/verify/vt_stackless_spawn/test_spawn.py -v
git diff --check
