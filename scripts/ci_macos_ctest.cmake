# CI-only CTest scheduling. Apply after the top-level project registers tests.
if(NOT CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
    return()
endif()

function(kova_macos_ctest_properties)
    # Two consecutive self-links, plus the ABI and sanitizer probes.
    set_tests_properties(kova_llvm_zero_ll_bootstrap PROPERTIES TIMEOUT 2700 RUN_SERIAL TRUE)
    # Reserve both CGU workers. Leave one CPU for single-process tests.
    set_tests_properties(kova_coro_verifier_harness kova_coro_verifier_harness_2
        PROPERTIES COST 640 PROCESSORS 2)
    # Rounded wall times from merge queue run 49112186026.
    set_tests_properties(kova_progressive_lint_phase2_cfg PROPERTIES COST 765)
    set_tests_properties(kova_obs_manifest_gov_tests PROPERTIES COST 300 TIMEOUT 600)
    set_tests_properties(kova_direct_x86_64_pir_diff kova_native_extensions
        kova_direct_x86_64_smoke PROPERTIES COST 230)
    set_tests_properties(kova_debug_decode_tests kova_stage1_win64_path_view_test
        kova_stage1_win64_managed_ref_test PROPERTIES COST 165)
    set_tests_properties(kova_stackless_coro_tests kova_compiler_and_lint_memory_budget
        kova_llvm_perf_tests kova_kpir_binary_protocol PROPERTIES COST 125)
endfunction()

cmake_language(DEFER CALL kova_macos_ctest_properties)
