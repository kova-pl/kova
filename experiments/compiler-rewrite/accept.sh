#!/usr/bin/env bash
# Run against the local Stage-1 build. Bootstrap proofs are separate.
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
export KOVA_BIN="$PWD/build/kova" KOVA="$PWD/build/kova" PYTHONPATH="$PWD/tests/cli:$PWD"
dest=$(mktemp -d "$PWD/build/rewrite-suite.XXXXXXXX") || exit 1
echo "Suite logs in $dest"
declare -i failures=0
suite() {
 local name=$1; shift
 if "$@" >"$dest/$name.log" 2>&1; then
  echo "PASS $name"
 else
  echo "FAIL $name"
  tail -18 "$dest/$name.log" |cut -c1-195
  failures+=1
 fi
}
suite version "$KOVA" --version
suite hello env KOVA_STAGE_MEM_TRACE=1 "$KOVA" run examples/hello.kova
suite pipeline python3 -m pytest -q tests/cli/test_frontend_phase_pipeline.py
suite v2_pipeline python3 -m pytest -q tests/cli/test_v2_pipeline.py
suite v2_handoff python3 experiments/compiler-rewrite/interfaces_probe.py
suite lifecycle python3 tests/lsp/test_snapshot_lifecycle.py "$KOVA"
suite long_lifecycle python3 tests/lsp/test_snapshot_lifecycle.py "$KOVA" --versions 250
suite direct python3 tests/tooling/test_direct_backend.py "$KOVA" "$(command -v node)"
suite tls python3 -m unittest -v \
    test_tls_sanitizers_freestanding_kov1433.Kov1433Tests.test_thread_local_backend_preflight \
    test_tls_sanitizers_freestanding_kov1433.Kov1433Tests.test_layered_wasm_direct_strict_legacy_route \
    test_tls_sanitizers_freestanding_kov1433.Kov1433Tests.test_thread_local_diagnostics
suite kpir python3 -m unittest -v \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_default_native_build_skips_text_kir_materialization \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_const_edit_recompiles_an_unedited_reader \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_inline_comptime_const_edit_recompiles_an_unedited_reader \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_layout_edit_recompiles_an_unedited_reader \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_moving_an_inline_aspect_statement_invalidates_debug_cgu \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_busy_cache_rebuilds_without_publishing \
    test_kpir_hotpatch_invalidation.KpirHotpatchInvalidation.test_missing_or_corrupt_snapshot_invalidates_and_failed_build_does_not_publish
suite todo python3 tests/cli/test_ratchet_e1905.py "$KOVA"
suite ctest ctest --test-dir build --no-tests=error -R '^kova_(depfile_emission|lsp_semantic_tokens_positions|stage1_relative-import-root)$' --output-on-failure
for test in boundaries verify differential imports declarations; do suite "$test" python3 experiments/compiler-rewrite/$test.py; done
exit "$failures"
