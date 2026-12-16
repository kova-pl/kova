#!/usr/bin/env bash
# Keep the M0 regression run separately reproducible while dependencies move.
set -euo pipefail
cd "$(dirname "$0")/../.."
python3 tests/tooling/test_compiler_dependencies.py
python3 experiments/compiler-rewrite/dependencies.py
exec bash experiments/compiler-rewrite/accept.sh
