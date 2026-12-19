#!/usr/bin/env bash
# Run benchmarks separately on a quiet machine with both SDKs available.
set -euo pipefail
cd "$(dirname "$0")/../.."
export KOVA_BIN="$PWD/build/kova" KOVA="$PWD/build/kova"
export PYTHONPATH="$PWD/tests/cli:$PWD"
python3 tests/tooling/test_v051_bench.py
python3 -m pytest -q \
    tests/cli/test_comptime_constant_index.py \
    tests/cli/test_bmeta_fingerprint_bytes.py tests/cli/test_kpir_binary_protocol.py \
    tests/cli/test_kpir_hotpatch_invalidation.py tests/cli/test_kpir_replay.py \
    tests/cli/test_m10_cache_publication.py tests/cli/test_v051_incremental.py \
    tests/cli/test_hir_facts_7d_bmeta_kov1442.py tests/cli/test_pir_local_reuse.py
python3 tests/test_atomic_cas_and_lru_gc.py "$KOVA_BIN"
