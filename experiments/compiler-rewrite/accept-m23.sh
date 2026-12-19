#!/usr/bin/env bash
# This gate exercises the installed Stage-1. Self-hosting and the M0d
# application matrix have separate entry points and must be run as well.
set -euo pipefail
cd "$(dirname "$0")/../.."
export KOVA_BIN="$PWD/build/kova" KOVA="$PWD/build/kova"
export PYTHONPATH="$PWD/tests/cli:$PWD"
dest=$(mktemp -d "$PWD/build/v051-m23.XXXXXXXX")
echo "M2 and M3 evidence in $dest"
python3 experiments/compiler-rewrite/dependencies.py
python3 -m pytest -q \
    tests/cli/test_v051_capabilities.py \
    tests/cli/test_v051_generic_containers.py \
    tests/cli/test_thread_capability.py \
    tests/cli/test_conversion_preludes.py \
    tests/cli/test_hir_facts_7d_bmeta_kov1442.py
python3 tests/v051_baseline/generic_calls.py "$KOVA_BIN" --report "$dest/calls.json"
python3 tests/v051_baseline/generic_instances.py "$KOVA_BIN" --root .
python3 tests/v051_baseline/trait_evidence.py "$KOVA_BIN"
for suite in lexer bitpack telemetry; do
    "$KOVA_BIN" test "tests/rfc0018/${suite}_test.kova"
done
