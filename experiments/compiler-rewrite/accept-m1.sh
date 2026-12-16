#!/usr/bin/env bash
# Keep the M0 regression run separately reproducible while dependencies move.
set -euo pipefail
cd "$(dirname "$0")/../.."
python3 tests/tooling/test_compiler_dependencies.py
python3 experiments/compiler-rewrite/dependencies.py
export KOVA_BIN="$PWD/build/kova" PYTHONPATH="$PWD/tests/cli:$PWD"
python3 -m pytest -q \
    tests/cli/test_frontend_cache_port.py \
    tests/cli/test_semantic_parameter_modes.py \
    tests/cli/test_hir_facts_7d_bmeta_kov1442.py::HirFacts7DBmetaTests::test_source_cfg_snapshot_tracks_closures_and_missing_coverage
exec bash experiments/compiler-rewrite/accept.sh
