# Several test fixtures use the native SDK's C++ compiler.
if(NOT CMAKE_CXX_COMPILER_LOADED)
    return()
endif()

# Tests
enable_testing()
option(KOVA_ENABLE_LEGACY_KIR_CTESTS "Enable pre-Zero-KIR legacy CTest suites and stage1-tests harness" OFF)
add_test(NAME kova_rt_abi_parity_checker
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_check_rt_abi_parity.py")
if(TARGET keel_llvm_bridge)
    add_executable(kova_llvm_bridge_abi_tests tests/test_llvm_bridge_abi.c)
    if(APPLE AND (KEEL_SHARED_LLVM_BRIDGE OR KEEL_LAZY_LLVM_BRIDGE))
        target_sources(kova_llvm_bridge_abi_tests PRIVATE compiler/backend/llvm/bridge/macho_stack.c)
    endif()
    set_target_properties(kova_llvm_bridge_abi_tests PROPERTIES C_STANDARD 99 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
    target_link_libraries(kova_llvm_bridge_abi_tests PRIVATE keel_llvm_bridge)
    keel_enable_warnings(kova_llvm_bridge_abi_tests)
    keel_apply_host_link_options(kova_llvm_bridge_abi_tests)

    set(_keel_llvm_bridge_test_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm bridge ABI outputs")
    file(MAKE_DIRECTORY "${_keel_llvm_bridge_test_dir}")
    add_test(NAME kova_llvm_bridge_abi_tests
        COMMAND kova_llvm_bridge_abi_tests "${_keel_llvm_bridge_test_dir}" ${_keel_macos_sdk})
    add_test(NAME kova_llvm_bridge_worker_cache
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_bridge_worker_cache.py"
            "$<TARGET_FILE:kova_llvm_bridge_abi_tests>" "${_keel_public_exe}")
endif()

set(_keel_bootstrap_dependency_test
    "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_bootstrap_dependencies.py"
    --source-dir "${CMAKE_CURRENT_SOURCE_DIR}"
    --cmake "${CMAKE_COMMAND}"
    --generator "${CMAKE_GENERATOR}"
    --jobs 1
    "--build-type=${CMAKE_BUILD_TYPE}"
    "--c-compiler=${CMAKE_C_COMPILER}"
    "--cxx-compiler=${CMAKE_CXX_COMPILER}"
    "--llvm-dir=${LLVM_DIR}"
    "--lld-dir=${LLD_DIR}"
)
add_test(NAME kova_bootstrap_dependencies
    COMMAND ${_keel_bootstrap_dependency_test}
            "--osx-architectures=${CMAKE_OSX_ARCHITECTURES}"
            --prebuilt-kova "${_keel_public_exe}" --prebuilt-backend-rsp "${_keel_backend_rsp}")
set_tests_properties(kova_bootstrap_dependencies PROPERTIES TIMEOUT 1800 RUN_SERIAL TRUE)
if(KEEL_ENABLE_SLOW_BOOTSTRAP_TEST)
    add_test(NAME kova_bootstrap_dependencies_full
        COMMAND ${_keel_bootstrap_dependency_test}
                "--osx-architectures=${CMAKE_OSX_ARCHITECTURES}" --full-cold-bootstrap)
    set_tests_properties(kova_bootstrap_dependencies_full PROPERTIES LABELS "slow;bootstrap" TIMEOUT 1800)
endif()
set(_keel_audit_nm_arg "")
if(WIN32)
    find_program(KEEL_AUDIT_NM NAMES llvm-nm
        HINTS "${LLVM_TOOLS_BINARY_DIR}" "C:/Program Files/LLVM/bin")
    if(KEEL_AUDIT_NM)
        set(_keel_audit_nm_arg --nm "${KEEL_AUDIT_NM}")
    endif()
endif()
add_test(NAME kova_stage2_no_stage0
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/verify_stage2_no_stage0.py"
            ${_keel_audit_nm_arg} --rsp "${_keel_backend_rsp}"
            --build-dir "${CMAKE_CURRENT_BINARY_DIR}" "${_keel_public_exe}")
add_test(NAME kova_emit_analysis_tests
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_emit_analysis.py"
            "${_keel_public_exe}")
add_test(NAME kova_live_compiler_opts
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_live_compiler_opts.py"
            "${_keel_public_exe}")
add_test(NAME kova_analysis_worker
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_analysis_worker.py"
            "${_keel_public_exe}")
# Keep concurrent CTest jobs from skewing the warm edit latency check.
set_tests_properties(kova_analysis_worker PROPERTIES RUN_SERIAL TRUE)

set(_keel_depfile_test_environment
    "KOVA_BIN=${_keel_public_exe};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")
if(CMAKE_GENERATOR MATCHES "^Ninja")
    set(_keel_test_ninja_exe "${CMAKE_MAKE_PROGRAM}")
else()
    find_program(_keel_test_ninja_exe NAMES ninja)
endif()
if(_keel_test_ninja_exe)
    string(APPEND _keel_depfile_test_environment ";KOVA_TEST_NINJA=${_keel_test_ninja_exe}")
endif()
foreach(suite IN ITEMS depfile_emission cmake_depfile_incremental bmeta_cgu_early_cutoff)
    add_test(NAME kova_${suite}
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_${suite}.py")
    set_tests_properties(kova_${suite} PROPERTIES
        ENVIRONMENT "${_keel_depfile_test_environment}")
endforeach()

add_test(NAME kova_arena_escape_and_budget_lint
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_arena_escape_and_budget_lint.py"
            "${_keel_public_exe}")
set_tests_properties(kova_arena_escape_and_budget_lint PROPERTIES
    ENVIRONMENT "${_keel_depfile_test_environment}" TIMEOUT 300)

add_test(NAME kova_generic_effects COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/test_effect_bc03.py" "${_keel_public_exe}" -k unused_generic)
add_test(NAME kova_warm_noop COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/dev_cache/test_warm_noop.py" "${_keel_public_exe}")

# The snapshot, codegen and white-box fixtures share one self-linked compiler build.
set(_keel_stage1_test_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-test-harness")
set(_keel_stage1_test_exe "${_keel_stage1_test_dir}/stage1-tests${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_stage1_test_fixtures)
foreach(fixture IN ITEMS
    stage1_conformance/stage1_test_harness
    stage1_conformance/kir_post_emit_verify_test
    stage1_conformance/diag_type_name_stdin_test
    migrated_l3/cgu_codegen_probe)
    keel_source_path(source "${CMAKE_CURRENT_SOURCE_DIR}/tests/${fixture}")
    list(APPEND _keel_stage1_test_fixtures "${source}")
endforeach()
set(_keel_stage1_test_sources "${_keel_stage1_test_dir}/sources")
list(GET _keel_stage1_test_fixtures 0 _keel_stage1_harness_source)
get_filename_component(_keel_stage1_harness_name "${_keel_stage1_harness_source}" NAME)
set(_keel_stage1_test_entry "${_keel_stage1_test_sources}/compiler/${_keel_stage1_harness_name}")
set(_keel_scalar_stage2_dir "${CMAKE_CURRENT_BINARY_DIR}/scalar-diagnostics")
set(_keel_scalar_stage2 "${_keel_scalar_stage2_dir}/kova-stage2${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_self_hosted_compiler_deps kova "${_keel_stage1_exe}")
set(_keel_stage1_test_source_deps ${_keel_bootstrap_source_deps} ${_keel_std_sources}
    ${_kova_rt_sources} ${_keel_extension_sources})
set(_keel_stage2_source_deps ${_keel_bootstrap_source_deps})
set(_keel_stage1_test_rewrite)
set(_keel_stage2_rewrite)
if(KOVA_USE_EXACT_DEPFILE)
    set(_keel_self_hosted_compiler_deps "${_keel_public_exe}")
    # The original harness entry is among the fixture dependencies.
    set(_keel_stage1_test_source_deps "${_keel_rewrite_depfile}")
    set(_keel_stage2_source_deps "${CMAKE_CURRENT_SOURCE_DIR}/${_keel_stage1_entry}"
        "${_keel_rewrite_depfile}")
    set(_keel_stage2_rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
        ${_keel_stage_source_membership_args}
        "${_keel_scalar_stage2}.d" "${_keel_scalar_stage2}")
    set(_keel_stage1_test_rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
        ${_keel_harness_source_membership_args}
        "${_keel_stage1_test_exe}.d" "${_keel_stage1_test_exe}"
        --staged "${_keel_stage1_test_sources}" ${_keel_stage1_test_fixtures})
endif()
if(KEEL_CACHE_STAGE1_OBJECTS)
    keel_link_stage1("${_keel_stage1_test_exe}" stage1-tests CGU_ARCHIVE LINK_RUNTIME_CORE
        STAGED_SOURCES "${_keel_stage1_test_sources}"
        PREPARE "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage_stage1_test_harness.py"
            --checkout-imports "${_keel_stage1_test_sources}" ${_keel_stage1_test_fixtures}
        ENV
            "KEEL_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KEEL_CGU_JOBS=1"
            "KEEL_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
            "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
            "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
        COMPILE "${_keel_public_exe}" build "${_keel_stage1_test_entry}"
            --self-link --opt=0
        DEPENDS ${_keel_self_hosted_compiler_deps} tests/stage_stage1_test_harness.py
            ${_keel_stage1_test_fixtures})
else()
keel_depfile_args("${_keel_stage1_test_exe}.d")
add_custom_command(
    OUTPUT "${_keel_stage1_test_exe}"
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage_stage1_test_harness.py"
        --checkout-imports "${_keel_stage1_test_sources}" ${_keel_stage1_test_fixtures}
    COMMAND ${_keel_stage1_bootstrap_env} "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
        "KEEL_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
        "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std" "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
        "${_keel_public_exe}" build "${_keel_stage1_test_entry}"
        -o "${_keel_stage1_test_exe}" --self-link --opt=0 ${depfile_arg}
    ${_keel_stage1_test_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_self_hosted_compiler_deps} kova_rt_core "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
        ${_keel_stage1_test_source_deps}
        tests/stage_stage1_test_harness.py ${_keel_stage1_test_fixtures}
    ${depfile_keyword}
    JOB_POOL keel_stage1_compile
    VERBATIM
    COMMENT "Building shared Stage-1 test harness"
)
endif()
if(KEEL_SHARED_LLVM_BRIDGE)
    keel_stage_shared_bridge(_keel_stage1_test_dll "${_keel_stage1_test_dir}")
endif()
if(KOVA_ENABLE_LEGACY_KIR_CTESTS)
    add_custom_target(kova_stage1_test_harness ALL DEPENDS "${_keel_stage1_test_exe}" ${_keel_stage1_test_dll})
else()
    add_custom_target(kova_stage1_test_harness DEPENDS "${_keel_stage1_test_exe}" ${_keel_stage1_test_dll})
endif()

add_test(NAME kova_bc01_package_conformance
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_bc01.py"
            "${_keel_public_exe}")
set_tests_properties(kova_bc01_package_conformance PROPERTIES TIMEOUT 240)

add_test(NAME kova_diagnostic_registry
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/check_diagnostic_registry.py"
            --compiler "${_keel_public_exe}")
set_tests_properties(kova_diagnostic_registry PROPERTIES TIMEOUT 300)

add_test(NAME kova_effect_report_cli
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_effect_report_cli.py"
            "${_keel_public_exe}")
set_tests_properties(kova_effect_report_cli PROPERTIES TIMEOUT 180)

if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_executable(kova_flight_recorder_tests runtime/obs/tests/flight_recorder_test.c ${_keel_flight_objects})
    set_target_properties(kova_flight_recorder_tests PROPERTIES C_STANDARD 11)
    target_include_directories(kova_flight_recorder_tests PRIVATE runtime/abi/include runtime/native)
    target_link_libraries(kova_flight_recorder_tests PRIVATE Threads::Threads)
    keel_enable_warnings(kova_flight_recorder_tests)
    add_test(NAME kova_flight_recorder_tests COMMAND kova_flight_recorder_tests)
    set_tests_properties(kova_flight_recorder_tests PROPERTIES TIMEOUT 30)

    add_test(NAME kova_comutex_postmortem
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_comutex_postmortem.py"
                "${_keel_public_exe}" "${CMAKE_C_COMPILER}")
    set_tests_properties(kova_comutex_postmortem PROPERTIES TIMEOUT 180)
endif()

add_test(NAME kova_stage1_check_snapshot
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_check_snapshot.py"
            "${_keel_public_exe}" "${_keel_stage1_test_exe}")
add_test(NAME kova_frontend_p0_syntax_parity
    COMMAND "${CMAKE_COMMAND}" -E env "KOVA_BIN=${_keel_public_exe}"
            "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_frontend_p0_syntax_parity.py)
set_tests_properties(kova_frontend_p0_syntax_parity PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 300)
if(KEEL_LINUX_CI_TEST_SHARDS)
    foreach(shard RANGE 1 2)
        add_test(NAME kova_stage1_golden_sentinels_${shard}
            COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_golden_sentinels.py"
                    "${_keel_public_exe}" --shard "${shard}/2" --jobs 4)
        set_tests_properties(kova_stage1_golden_sentinels_${shard}
            PROPERTIES TIMEOUT 600 COST 240 PROCESSORS 4)
    endforeach()
else()
    add_test(NAME kova_stage1_golden_sentinels
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_golden_sentinels.py"
                "${_keel_public_exe}")
    set_tests_properties(kova_stage1_golden_sentinels PROPERTIES TIMEOUT 600)
endif()
add_test(NAME kova_stage1_target_abi_contract
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_target_abi_contract.py"
            "${_keel_public_exe}")
set_tests_properties(kova_stage1_target_abi_contract PROPERTIES TIMEOUT 60)

add_test(NAME kova_stage1_kir_post_emit_verify_test COMMAND "${_keel_stage1_test_exe}" kir-post-emit)
if(UNIX)
    add_test(NAME kova_gnu_link_candidate_fingerprint COMMAND "${_keel_stage1_test_exe}" gnu-link-candidate)
    add_test(NAME kova_shared_gcc_crt_selection COMMAND "${_keel_stage1_test_exe}" shared-gcc-crt)
endif()
add_test(NAME kova_stage1_diag_type_name_stdin_test
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_v044.py"
        "${_keel_public_exe}" diag_type_name_stdin_test.kova "${_keel_stage1_test_exe}")
set_tests_properties(kova_stage1_kir_post_emit_verify_test kova_stage1_diag_type_name_stdin_test
    PROPERTIES TIMEOUT 660)

foreach(_fixture IN ITEMS v1_p0_hir_selfcheck obs_agent_stream_test win64_path_view_test win64_managed_ref_test wasm_evidence_ranges_test)
    keel_source_path(_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/${_fixture}")
    get_filename_component(_source_name "${_source}" NAME)
    add_test(NAME kova_stage1_${_fixture}
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_v044.py"
                "${_keel_public_exe}" "${_source_name}")
    set_tests_properties(kova_stage1_${_fixture} PROPERTIES TIMEOUT 660)
endforeach()
set_tests_properties(kova_stage1_v1_p0_hir_selfcheck kova_stage1_kir_post_emit_verify_test
    PROPERTIES RUN_SERIAL TRUE)
foreach(_case IN ITEMS word-width stdin managers relative-import-root)
    add_test(NAME kova_stage1_${_case}
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_v044.py"
                "${_keel_public_exe}" "${_case}")
    set_tests_properties(kova_stage1_${_case} PROPERTIES TIMEOUT 120)
endforeach()

keel_source_path(_keel_task_local_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/task_local_test")
foreach(_opt IN ITEMS 0 3)
    add_test(NAME kova_task_local_O${_opt}
        COMMAND "${_keel_public_exe}" test --opt=${_opt} "${_keel_task_local_test}")
    set_tests_properties(kova_task_local_O${_opt} PROPERTIES TIMEOUT 120)
endforeach()

add_test(NAME kova_rt_pure_types_ab_parity
    COMMAND "${_keel_public_exe}" test --release
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/rt_pure_types_ab_parity.kova")
set_tests_properties(kova_rt_pure_types_ab_parity PROPERTIES TIMEOUT 120)

set(_keel_native_test_runtime_env)
if(KEEL_PREBUILT_STAGE1_COMPILER AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The copied compiler embeds its producer's runtime path. Link fixtures
    # against the runtime built for this configuration.
    list(APPEND _keel_native_test_runtime_env "KEEL_RT_LIB=$<TARGET_FILE:keel_rt>")
endif()

add_test(NAME kova_rt_core_replay_conformance
    COMMAND "${_keel_public_exe}" run --release
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/rfc6_p0_dst_shrink.kova")
set_tests_properties(kova_rt_core_replay_conformance PROPERTIES TIMEOUT 120
    ENVIRONMENT "${_keel_native_test_runtime_env}")

foreach(_fixture IN ITEMS wa55_pos_comptime_bitwise wb56_pos_comptime_composites)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/${_fixture}")
    add_test(NAME kova_${_fixture} COMMAND "${_keel_public_exe}" run
        "${_test_source}")
    set_tests_properties(kova_${_fixture} PROPERTIES TIMEOUT 120)
endforeach()

foreach(_fixture IN ITEMS std_json_typed_demo std_sync_col_demo)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/${_fixture}")
    add_test(NAME kova_${_fixture} COMMAND "${_keel_public_exe}" run
        "${_test_source}")
    set_tests_properties(kova_${_fixture} PROPERTIES TIMEOUT 120
        ENVIRONMENT "${_keel_native_test_runtime_env}")
endforeach()
foreach(_fixture IN ITEMS std_http_wire_demo std_http_sse_test_demo)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/${_fixture}")
    add_test(NAME kova_${_fixture} COMMAND "${_keel_public_exe}" run "${_test_source}")
    set_tests_properties(kova_${_fixture} PROPERTIES TIMEOUT 120
        ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")
endforeach()
add_test(NAME kova_std_external_import_gate
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_std_external_import_gate.py"
        "${_keel_public_exe}" --jobs 2)
set_tests_properties(kova_std_external_import_gate PROPERTIES TIMEOUT 600 COST 30 PROCESSORS 2)
foreach(_fixture IN ITEMS std_sql_real_demo std_sql_comprehensive)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/examples/sql_demo/${_fixture}")
    add_test(NAME kova_${_fixture} COMMAND "${_keel_public_exe}" run "${_test_source}")
    set_tests_properties(kova_${_fixture} PROPERTIES TIMEOUT 120
        ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}")
endforeach()
keel_source_path(_keel_http_backend_service_demo "${CMAKE_CURRENT_SOURCE_DIR}/examples/backend_service/main")
add_test(NAME kova_http_backend_service_demo COMMAND "${_keel_public_exe}" run
    "${_keel_http_backend_service_demo}" --sanitize=mem)
set_tests_properties(kova_http_backend_service_demo PROPERTIES TIMEOUT 120
    ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    PASS_REGULAR_EXPRESSION "Order API PASS")
add_test(NAME kova_std_sql_compile_fail
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_v044.py"
            "${_keel_public_exe}" sql-compile-fail)
set_tests_properties(kova_std_sql_compile_fail PROPERTIES TIMEOUT 120)
keel_source_path(_keel_fs_streaming_file "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/fs_streaming_file_p0")
add_test(NAME kova_fs_streaming_file_p0 COMMAND "${_keel_public_exe}" test
    "${_keel_fs_streaming_file}" --sanitize=mem)
add_test(NAME kova_fs_streaming_compile_fail
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_v044.py"
            "${_keel_public_exe}" fs-streaming-compile-fail)
set_tests_properties(kova_fs_streaming_file_p0 kova_fs_streaming_compile_fail PROPERTIES TIMEOUT 120)

keel_source_path(_kova_pir_roundtrip "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/pir_roundtrip_and_hash")
add_test(NAME kova_pir_roundtrip_and_hash
    COMMAND "${_keel_public_exe}" test "${_kova_pir_roundtrip}")
keel_source_path(_kova_pir_relations "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/pir_typed_relations")
add_test(NAME kova_pir_typed_relations
    COMMAND "${_keel_public_exe}" test "${_kova_pir_relations}")
add_test(NAME kova_kpir_binary_protocol
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kpir_binary_protocol.py")
set_tests_properties(kova_kpir_binary_protocol PROPERTIES
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_TEST_CC=${CMAKE_C_COMPILER}")
set_tests_properties(kova_pir_roundtrip_and_hash kova_pir_typed_relations kova_kpir_binary_protocol PROPERTIES TIMEOUT 180)

add_test(NAME kova_direct_x86_64_pir_diff
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_direct_x86_64_pir_diff.py"
            DirectPirDifferential)
add_test(NAME kova_direct_x86_64_smoke
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_direct_x86_64_pir_diff.py"
            DirectSmokeFixtures)
set_tests_properties(kova_direct_x86_64_pir_diff kova_direct_x86_64_smoke PROPERTIES
    TIMEOUT 600
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_TEST_CC=${CMAKE_C_COMPILER};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR}")

foreach(_suite IN ITEMS
    std_stage_b
    comptime_pir_vm_kov1488
    hir_facts_7d_bmeta_kov1442
    tls_sanitizers_freestanding_kov1433
    contract_ensures_and_comptime_hof
    progressive_lint_phase2_cfg
    lsp_semantic_tokens_positions
    pir_scc_e0912_and_sema_json
    llvm_zero_ll_bootstrap)
    add_test(NAME kova_${_suite}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest "tests/cli/test_${_suite}.py")
    set_tests_properties(kova_${_suite} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_STD_SDK=${_kova_std_sdk};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli"
        TIMEOUT 300)
endforeach()
# Each RSS fixture has its own compiler invocation budget. Run the two most
# expensive fixtures separately so their cumulative time cannot exhaust the
# suite's CTest deadline.
set(_keel_memory_test_class tests.cli.test_compiler_and_lint_memory_budget.CompilerAndLintMemoryBudgetTests)
set(_keel_memory_environment "KOVA_BIN=${_keel_public_exe};KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_STD_SDK=${_kova_std_sdk};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli")
add_test(NAME kova_compiler_and_lint_memory_budget
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest
        ${_keel_memory_test_class}.test_borrow_diagnostic_after_frontend_release
        ${_keel_memory_test_class}.test_trace_preserves_check_diagnostics
        ${_keel_memory_test_class}.test_hello_check_and_build_memory
        ${_keel_memory_test_class}.test_materialized_kir_retains_shared_body_digest
        ${_keel_memory_test_class}.test_same_package_directory_lint_shares_source_checks_and_semantic_hints
        ${_keel_memory_test_class}.test_cross_file_lint_batches_preserve_order_with_bounded_rss)
foreach(_keel_memory_case IN ITEMS compiler_check_memory_and_phase_trace lint_peak_rss_and_retained_import_diagnostic)
    add_test(NAME kova_compiler_and_lint_memory_budget_${_keel_memory_case}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest ${_keel_memory_test_class}.test_${_keel_memory_case})
endforeach()
set_tests_properties(kova_compiler_and_lint_memory_budget
    kova_compiler_and_lint_memory_budget_compiler_check_memory_and_phase_trace
    kova_compiler_and_lint_memory_budget_lint_peak_rss_and_retained_import_diagnostic
    PROPERTIES WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_memory_environment}" TIMEOUT 300 PROCESSORS 2)

set_tests_properties(kova_progressive_lint_phase2_cfg PROPERTIES TIMEOUT 1200)
add_test(NAME kova_llvm_zero_ll_stage23_bootstrap
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_llvm_zero_ll_stage23_bootstrap.py)
set_tests_properties(kova_llvm_zero_ll_stage23_bootstrap PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_STD_SDK=${_kova_std_sdk};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli"
    LABELS "nightly;release_bootstrap" RUN_SERIAL TRUE TIMEOUT 1800)

foreach(_fixture IN ITEMS cmap frozen)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/77/${_fixture}")
    add_test(NAME kova_std_${_fixture}_publication COMMAND "${_keel_public_exe}" test
        "${_test_source}")
    set_tests_properties(kova_std_${_fixture}_publication PROPERTIES TIMEOUT 120)
endforeach()

# These fixtures exercise library behavior. Avoid fingerprinting a large static
# compiler for every invocation, especially in emulated Debug builds.
set(_keel_library_conformance_env "KEEL_FRONTEND_CACHE=0;KEEL_CGU_CACHE=0")
list(APPEND _keel_library_conformance_env ${_keel_native_test_runtime_env})
foreach(_fixture IN ITEMS
    rt_atomic_nosuspend
    rt_atomic_adapters
    rt_sys_posix
    rt_sys_windows
    rt_mem_arena_frozen_slot
    rt_coro_stack_carrier
    rt_sched_steal_timer_park
    rt_sync_mutex_sem_channel
    sync_guard_short_circuit
    rt_wait_core_races
    obs_causal_task_slot_p0
    rt_io_sys_poller_token
    rt_io_reactor_linux
    rt_io_reactor_orphan_sched
    rt_obs_event_ledger
    obs_capture_integration
    runtime_diag/live_provider_adapter
    runtime_diag/incident_consumer_adapter
    runtime_diag/diagnostic_playbook
    mem_v051_support_matrix)
    get_filename_component(_name "${_fixture}" NAME)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/${_fixture}")
    add_test(NAME kova_${_name} COMMAND "${_keel_public_exe}" test
        "${_test_source}" "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--opt=3>")
    set_tests_properties(kova_${_name} PROPERTIES TIMEOUT 120
        ENVIRONMENT "${_keel_library_conformance_env}")
endforeach()

add_test(NAME kova_rt_atomic_inline
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_inline_llvm_atomics_kov1432.py"
        InlineLLVMAtomics.test_native_all_widths_and_adapters)
set_tests_properties(kova_rt_atomic_inline PROPERTIES TIMEOUT 120
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}")

keel_source_path(_keel_mem_modal_mt_stress "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/rt_mem_modal_mt_stress")
add_test(NAME kova_rt_mem_modal_mt_stress COMMAND "${_keel_public_exe}" run
    "${_keel_mem_modal_mt_stress}" --coro-mode=stackless --sanitize=mem)
set_tests_properties(kova_rt_mem_modal_mt_stress PROPERTIES TIMEOUT 120
    ENVIRONMENT "${_keel_library_conformance_env}")

keel_source_path(_keel_c8_iotransfer "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/c8_iotransfer_capsule_p0")
add_test(NAME kova_c8_iotransfer_capsule_p0 COMMAND "${_keel_public_exe}" run
    "${_keel_c8_iotransfer}" --sanitize=mem)
set_tests_properties(kova_c8_iotransfer_capsule_p0 PROPERTIES TIMEOUT 120
    ENVIRONMENT "${_keel_library_conformance_env}")

foreach(_kernel IN ITEMS
    cgu_partition
    link_action_input
    remote_cost_selector_kernel
    bundle_range_index
    trust_domain_kernel)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/dev_cache/test_${_kernel}")
    add_test(NAME kova_${_kernel} COMMAND "${_keel_public_exe}" test
        "${_test_source}")
    set_tests_properties(kova_${_kernel} PROPERTIES TIMEOUT 120
        ENVIRONMENT "KEEL_NO_CACHE=1;${_keel_library_conformance_env}")
endforeach()

if(UNIX)
    add_test(NAME kova_hotpatch_e2e
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_hotpatch_codesign.py"
                "${_keel_public_exe}")
    set_tests_properties(kova_hotpatch_e2e PROPERTIES TIMEOUT 180)
endif()

keel_source_path(_keel_std_crypto_ed25519 "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/std_crypto_ed25519")
add_test(NAME kova_std_crypto_ed25519 COMMAND "${_keel_public_exe}" run
    "${_keel_std_crypto_ed25519}")
set_tests_properties(kova_std_crypto_ed25519 PROPERTIES
    ENVIRONMENT "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")

add_test(NAME kova_std_config_codecs
    COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/075_codec_config/verify.py"
        --kova "${_keel_public_exe}")
set_tests_properties(kova_std_config_codecs PROPERTIES TIMEOUT 240
    ENVIRONMENT "${_keel_library_conformance_env}")

foreach(_suite IN ITEMS codec security_fuzz)
    keel_source_path(_test_source "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_compress/compress_${_suite}_test")
    add_test(NAME kova_std_compress_${_suite} COMMAND "${_keel_public_exe}" test
        "${_test_source}")
    set_tests_properties(kova_std_compress_${_suite} PROPERTIES TIMEOUT 240
        ENVIRONMENT "${_keel_library_conformance_env}")
endforeach()

keel_source_path(_keel_main "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/main")
add_test(NAME kova_issue071_err_tree COMMAND "${_keel_public_exe}" run
    "${_keel_main}")
add_test(NAME kova_issue071_err_tree_sanitize COMMAND "${_keel_public_exe}" run
    "${_keel_main}" --sanitize=mem)

keel_source_path(_keel_propagation "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/propagation")
add_test(NAME kova_issue071_err_propagation COMMAND "${_keel_public_exe}" run
    "${_keel_propagation}" --sanitize=mem)
keel_source_path(_keel_guard_fault "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/guard_fault")
add_test(NAME kova_issue071_err_guard_fault COMMAND "${_keel_public_exe}" run
    "${_keel_guard_fault}")
add_test(NAME kova_issue071_err_guard_fault_sanitize COMMAND "${_keel_public_exe}" run
    "${_keel_guard_fault}" --sanitize=mem)
set_tests_properties(kova_issue071_err_tree kova_issue071_err_tree_sanitize
    kova_issue071_err_propagation kova_issue071_err_guard_fault kova_issue071_err_guard_fault_sanitize
    PROPERTIES ENVIRONMENT "${_keel_native_test_runtime_env}")

keel_source_path(_keel_bc05_builtins_fmt_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc05_builtins_fmt_test")
add_test(NAME kova_bc05_builtins_fmt COMMAND "${_keel_public_exe}" test
    "${_keel_bc05_builtins_fmt_test}")
set_tests_properties(kova_bc05_builtins_fmt PROPERTIES TIMEOUT 120)

keel_source_path(_keel_bc04_numeric_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc04_numeric_test")
add_test(NAME kova_bc04_numeric COMMAND "${_keel_public_exe}" test
    "${_keel_bc04_numeric_test}")
set_tests_properties(kova_bc04_numeric PROPERTIES TIMEOUT 120)

add_test(NAME kova_bc04_migration COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_migrate_bc04_as.py"
    --compiler "${_keel_public_exe}")
set_tests_properties(kova_bc04_migration PROPERTIES TIMEOUT 150
    ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")

# Generated fixtures keep the BC-04 rejection contract beside its CTest entry.
# Check the diagnostic as well as the exit code so unrelated failures cannot pass.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" [=[
import json
import pathlib
import subprocess
import sys
import tempfile

cases = [
    ("lossy_integer_to", "let n: i16 = 128; let x = n.to[i8]()", "is not lossless"),
    ("signed_to_unsigned", "let n: i8 = 1; let x = n.to[u16]()", "is not lossless"),
    ("unsigned_to_signed", "let n: u8 = 1; let x = n.to[i8]()", "is not lossless"),
    ("integer_float_precision", "let n: i32 = 1; let x = n.to[f32]()", "is not lossless"),
    ("float_to_integer", "let x = 1.0.to[i64]()", "is not lossless"),
    ("float_narrowing", "let x = 1.0.to[f32]()", "is not lossless"),
    ("truncate_widening", "let n: u8 = 1; let x = n.truncate[u16]()", "narrower"),
    ("truncate_same_width", "let x = 1.truncate[u64]()", "narrower"),
    ("truncate_float", "let x = 1.0.truncate[u8]()", "integer target"),
    ("bitcast_width", "let x = 1.bitcast[u8]()", "same width"),
    ("bitcast_float", "let x = 1.0.bitcast[u64]()", "integer source"),
    ("nonnumeric", 'let x = "hello".try_to[u64]()', "numeric source"),
    ("pointer_target", "let x = 1.to[*u8]()", "pointer conversions"),
    ("missing_target", "let x = 1.to()", "one target type"),
    ("extra_target", "let x = 1.to[u8, u16]()", "one target type"),
    ("extra_value", "let x = 1.to[i64](2)", "one source value"),
    ("argument_overflow", "fn byte(n: u8) {} fn bad() { byte(256) }", "out of range for u8"),
    ("argument_negative", "fn byte(n: u8) {} fn bad() { byte(-1) }", "out of range for u8"),
    ("signed_argument", "fn byte(n: i8) {} fn bad() { byte(-129) }", "out of range for i8"),
    ("generic_argument", "fn byte[T](n: T) {} fn bad() { byte[u8](256) }", "out of range for u8"),
    ("inferred_argument", "fn same[T](a: T, b: T) {} fn bad() { let b: u8 = 1; same(256, b) }", "out of range for u8"),
    ("u128_overflow", "let x: u128 = 340282366920938463463374607431768211456", "out of range for u128"),
    ("i128_overflow", "let x: i128 = 170141183460469231731687303715884105728", "out of range for i128"),
    ("i128_underflow", "let x: i128 = -170141183460469231731687303715884105729", "out of range for i128"),
]
with tempfile.TemporaryDirectory(prefix="keel-bc04-") as directory:
    expected = {}
    for name, body, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".kova")
        declarations = body.startswith("fn ")
        source.write_text("package bc04.reject\n" + (body if declarations else "fn bad() { " + body + " }") + "\n")
        expected[source.name] = diagnostic
    result = subprocess.run(
        [sys.argv[1], "check", "--format=json", *(str(pathlib.Path(directory) / name) for name in expected)],
        text=True, capture_output=True,
    )
    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    report = json.loads(result.stdout)
    targets = {pathlib.Path(target["path"]).name: target for target in report["targets"]}
    assert report["checked"] == report["failed"] == len(expected) and targets.keys() == expected.keys(), report
    for name, diagnostic in expected.items():
        target = targets[name]
        assert target["status"] == "fail" and any(
            item["severity"] == "error" and item["code"] == "E0202" and diagnostic in item["message"]
            for item in target["diagnostics"]
        ), target
    source = pathlib.Path(directory) / "target_width.kova"
    source.write_text("fn byte(n: usize) {} fn bad() { byte(4294967296) }\n")
    result = subprocess.run([sys.argv[1], "check", str(source), "--target=wasm32-unknown-unknown"], text=True, capture_output=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "out of range for usize" in output, output
]=])
add_test(NAME kova_bc04_numeric_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" "${_keel_public_exe}")
# These intentional failures cannot publish a check snapshot.
set_tests_properties(kova_bc04_numeric_rejections PROPERTIES TIMEOUT 120
    ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

# Build the O0 Stage-2 compiler once so CTest can check its diagnostics and
# codegen directly. verify_bootstrap.sh covers the full Stage-2/Stage-3 fixed point.
if(KEEL_CACHE_STAGE1_OBJECTS)
    keel_link_stage1("${_keel_scalar_stage2}" kova-stage2 CGU_ARCHIVE LINK_RUNTIME_CORE
        ENV
            "KEEL_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KEEL_CGU_JOBS=1"
        COMPILE "${_keel_public_exe}" build "${_keel_stage1_entry}"
            --self-link --opt=0
        DEPENDS ${_keel_self_hosted_compiler_deps})
else()
keel_depfile_args("${_keel_scalar_stage2}.d")
add_custom_command(
    OUTPUT "${_keel_scalar_stage2}"
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_scalar_stage2_dir}"
    COMMAND ${_keel_stage1_bootstrap_env} "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
        "${_keel_public_exe}" build "${_keel_stage1_entry}"
        -o "${_keel_scalar_stage2}" --self-link --opt=0 ${depfile_arg}
    ${_keel_stage2_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_self_hosted_compiler_deps} kova_rt_core ${_keel_stage2_source_deps}
        "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
    ${depfile_keyword}
    JOB_POOL keel_stage1_compile
    VERBATIM
    COMMENT "Building the O0 Stage-2 compiler for scalar diagnostics"
)
endif()
if(KEEL_SHARED_LLVM_BRIDGE)
    keel_stage_shared_bridge(_keel_stage2_dll "${_keel_scalar_stage2_dir}")
endif()
add_custom_target(kova_scalar_diagnostics_stage2 ALL DEPENDS "${_keel_scalar_stage2}" ${_keel_stage2_dll})

# Exercise String arguments across the instruction-selector fallback boundary.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" [=[
import json
import os
import pathlib
import subprocess
import sys
import tempfile

compilers = [pathlib.Path(path).resolve() for path in sys.argv[1:3]]
root = pathlib.Path(sys.argv[3]).resolve()
environment = {**os.environ, "KEEL_BACKEND_RSP": sys.argv[4], "KEEL_CGU_COUNT": sys.argv[5]}
message = "integer literal is out of range for u8"


def run(*args):
    return subprocess.run(args, cwd=root, env=environment, text=True,
                          capture_output=True, timeout=60)


def check_diagnostic(executable, source):
    for mode in ("--format=json", "--emit-sema-json"):
        result = run(executable, "check", source, mode)
        assert result.returncode == 1, (
            executable, mode, f"{result.returncode:#x}", result.stdout, result.stderr)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        assert diagnostics and all(d["code"] and d["message"] for d in diagnostics), (executable, diagnostics)
        diagnostic, = diagnostics
        assert (diagnostic["code"], diagnostic["message"], diagnostic["severity"]) == (
            "E0202", message, "error"), (executable, diagnostic)
    result = run(executable, "check", source)
    assert result.returncode == 1 and "error[E0202]: " + message in result.stderr, (
        executable, result.stdout, result.stderr)
    print(f"{executable.name}: E0202: {message}", flush=True)


with tempfile.TemporaryDirectory(prefix="keel-scalar-diagnostics-") as directory:
    work = pathlib.Path(directory)
    environment["TMPDIR"] = directory
    # The String metadata straddles the register/stack boundary. The checked
    # u128 multiplication forces LLVM's O0 GlobalISel to fall back on Darwin.
    abi = work / "string_abi.kova"
    abi.write_text('''fn diagnostic(st: i64, pos: i64, ty: i64, negative: bool,
    code: String, message: String, value: u128) {
    let scaled = value * 10
    if scaled == 20 { println(code + ": " + message) }
}
fn main() {
    diagnostic(0, 0, 9, false, "E0202", "integer literal is out of range for u8", 2)
}
''')
    source = work / "overflow.kova"
    source.write_text("package scalar_diagnostics\nfn byte(n: u8) {}\nfn bad() { byte(256) }\n")
    for compiler in compilers:
        check_diagnostic(compiler, source)
        for optimization in (0, 2, 3):
            executable = work / (f"{compiler.stem}-string-abi-{optimization}" + compiler.suffix)
            result = run(compiler, "build", abi, "-o", executable, f"--opt={optimization}")
            assert result.returncode == 0, (compiler, optimization, result.stdout, result.stderr)
            result = run(executable)
            assert result.returncode == 0 and result.stdout == "E0202: " + message + "\n", (
                compiler, optimization, result.stdout, result.stderr)
]=])
add_test(NAME kova_scalar_diagnostics COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" "${_keel_public_exe}" "${_keel_scalar_stage2}"
    "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_backend_rsp}" "${KOVA_BOOTSTRAP_CGU_COUNT}")
set_tests_properties(kova_scalar_diagnostics PROPERTIES TIMEOUT 90
    ENVIRONMENT "${_keel_library_conformance_env}")

keel_source_path(_keel_bc04_provenance_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc04_provenance_test")
add_test(NAME kova_bc04_provenance COMMAND "${_keel_public_exe}" test
    "${_keel_bc04_provenance_test}")
set_tests_properties(kova_bc04_provenance PROPERTIES TIMEOUT 120)

file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" [=[
import json
import pathlib
import re
import subprocess
import sys
import tempfile

cases = [
    ("cast_unsafe", "fn bad(p: *const u8) { let x = p.ptr_cast[*const u32]() }", "E0223", "requires an unsafe block"),
    ("builtin_cast_unsafe", "fn bad(p: *const u8) { let x = builtin.ptr_cast[*const u32](p) }", "E0223", "requires an unsafe block"),
    ("from_addr_unsafe", "fn bad(a: usize) { let x = ptr.from_addr[*const u8](a) }", "E0223", "requires an unsafe block"),
    ("read_unsafe", "fn bad(p: *const u8) -> u8 { return *p }", "E0223", "dereference requires an unsafe block"),
    ("write_unsafe", "fn bad(p: *mut u8) { *p = 1 }", "E0223", "dereference requires an unsafe block"),
    ("write_readonly", "fn bad(p: *const u8) { unsafe { *p = 1 } }", "E0203", "read-only raw pointer"),
    ("bitcast_pointer_source", "fn bad(p: *const u8) { let x = unsafe { p.bitcast[usize]() } }", "E0202", "integer source and target"),
    ("bitcast_pointer_target", "fn bad(a: usize) { let x = unsafe { a.bitcast[*const u8]() } }", "E0202", "integer source and target"),
    ("bitcast_pointers", "fn bad(p: *const u8) { let x = unsafe { p.bitcast[*const u32]() } }", "E0202", "integer source and target"),
    ("cast_integer_source", "fn bad(a: usize) { let x = unsafe { a.ptr_cast[*const u8]() } }", "E0202", "raw pointer source and target"),
    ("cast_integer_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[usize]() } }", "E0202", "raw pointer source and target"),
    ("cast_missing_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[*const u8, *const u32]() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_source", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[*const u8](p) } }", "E0202", "one source value"),
    ("addr_integer", "fn bad(a: usize) { let x = a.addr() }", "E0202", "raw pointer source"),
    ("addr_target", "fn bad(p: *const u8) { let x = p.addr[usize]() }", "E0202", "no target types"),
    ("addr_extra_source", "fn bad(p: *const u8) { let x = p.addr(p) }", "E0202", "one source value"),
    ("from_addr_signed", "fn bad(a: isize) { let x = unsafe { ptr.from_addr[*const u8](a) } }", "E0202", "usize"),
    ("from_addr_float", "fn bad(a: f64) { let x = unsafe { ptr.from_addr[*const u8](a) } }", "E0202", "usize"),
    ("from_addr_pointer", "fn bad(p: *const u8) { let x = unsafe { ptr.from_addr[*const u8](p) } }", "E0202", "usize"),
    ("from_addr_integer_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr[usize](a) } }", "E0202", "raw pointer target"),
    ("from_addr_missing_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr(a) } }", "E0202", "one raw pointer target type"),
    ("from_addr_missing_source", "fn bad() { let x = unsafe { ptr.from_addr[*const u8]() } }", "E0202", "one source value"),
]
with tempfile.TemporaryDirectory(prefix="keel-bc04-provenance-") as directory:
    expected = {}
    for name, body, code, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".kova")
        source.write_text("package bc04.provenance.reject\n" + body + "\n")
        expected[source.name] = (code, diagnostic)
    result = subprocess.run(
        [sys.argv[1], "check", "--format=json", *(str(pathlib.Path(directory) / name) for name in expected)],
        text=True, capture_output=True,
    )
    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    report = json.loads(result.stdout)
    targets = {pathlib.Path(target["path"]).name: target for target in report["targets"]}
    assert report["checked"] == report["failed"] == len(expected) and targets.keys() == expected.keys(), report
    for name, (code, diagnostic) in expected.items():
        target = targets[name]
        assert target["status"] == "fail" and any(
            item["severity"] == "error" and item["code"] == code and diagnostic in item["message"]
            for item in target["diagnostics"]
        ), target
    source = pathlib.Path(directory) / "lowering.kova"
    source.write_text("""
@export
@no_suspend
@no_alloc
fn pointer_address(p: *const u8) -> usize { return addr(p) }
@export
@no_suspend
@no_alloc
fn pointer_from_address(a: usize) -> *mut u8 { return unsafe { ptr.from_addr[*mut u8](a) } }
@export
@no_suspend
@no_alloc
fn pointer_retype(p: *mut u8) -> *mut u32 { return unsafe { ptr_cast[*mut u32](p) } }
""")
    for target, width in [(None, 64), ("wasm32-unknown-unknown", 32), ("wasm64-unknown-unknown", 64)]:
        command = [sys.argv[1], "check", str(source), "--emit-llvm", "--opt=0"]
        if target:
            command.append("--target=" + target)
        result = subprocess.run(command, text=True, capture_output=True)
        output = result.stdout + result.stderr
        assert result.returncode == 0, (target, result.returncode, output)
        # usize follows the selected target, including both Wasm pointer widths.
        assert re.search(r"ptrtoint ptr [^\n]+ to i" + str(width) + r"\b", output), (target, output)
        assert re.search(r"inttoptr i" + str(width) + r" [^\n]+ to ptr", output), (target, output)
]=])
add_test(NAME kova_bc04_provenance_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" "${_keel_public_exe}")
set_tests_properties(kova_bc04_provenance_rejections PROPERTIES TIMEOUT 120
    ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

option(KEEL_NATIVE_SANITIZER_TESTS "Verify generated error guards and runtime with ASan/UBSan/LSan" OFF)
if(KEEL_NATIVE_SANITIZER_TESTS)
    if(NOT UNIX OR NOT CMAKE_C_COMPILER_ID MATCHES "Clang")
        message(FATAL_ERROR "KEEL_NATIVE_SANITIZER_TESTS requires a Unix Clang toolchain with LeakSanitizer")
    endif()
    find_program(KEEL_SANITIZER_CLANG NAMES clang HINTS "${LLVM_TOOLS_BINARY_DIR}" REQUIRED)

    function(keel_strip_sanitizer_musl_options target)
        if(_keel_musl_triple)
            # Clang's Linux sanitizer runtimes need a dynamically linked glibc executable.
            # The Kova core archive and freestanding leaf objects use the native calling convention.
            get_target_property(compile_options ${target} COMPILE_OPTIONS)
            if(compile_options)
                list(REMOVE_ITEM compile_options ${_keel_musl_compile_options})
                set_property(TARGET ${target} PROPERTY COMPILE_OPTIONS "${compile_options}")
            endif()
            get_target_property(link_options ${target} LINK_OPTIONS)
            if(link_options)
                list(REMOVE_ITEM link_options ${_keel_musl_link_options})
                set_property(TARGET ${target} PROPERTY LINK_OPTIONS "${link_options}")
            endif()
        endif()
    endfunction()

    # This archive replaces keel_rt only in sanitizer tests. Keep the compiler's
    # runtime uninstrumented: its embedded linker does not link sanitizer runtimes.
    add_library(keel_rt_native_sanitizers STATIC)
    foreach(objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(keel_rt_native_sanitizers PRIVATE ${sources})
    endforeach()
    if(_keel_rt_arch_object)
        target_sources(keel_rt_native_sanitizers PRIVATE "${_keel_rt_arch_object}")
    endif()
    target_include_directories(keel_rt_native_sanitizers PUBLIC runtime/abi/include)
    target_compile_definitions(keel_rt_native_sanitizers PRIVATE KEEL_ASAN_FIBERS=1)
    target_compile_options(keel_rt_native_sanitizers PUBLIC
        -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -fexceptions)
    target_link_options(keel_rt_native_sanitizers INTERFACE -fsanitize=address,undefined)
    target_link_libraries(keel_rt_native_sanitizers PUBLIC Threads::Threads ${CMAKE_DL_LIBS} keel_crypto_rt)
    keel_strip_sanitizer_musl_options(keel_rt_native_sanitizers)

    function(keel_link_sanitizer_runtime target)
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            # Either archive can introduce new references to the other on any pass.
            # LINK_GROUP requires CMake 3.24; this project also supports 3.20.
            target_link_libraries(${target} PRIVATE
                "-Wl,--start-group" keel_rt_native_sanitizers kova_rt_core "-Wl,--end-group")
        else()
            target_link_libraries(${target} PRIVATE
                keel_rt_native_sanitizers kova_rt_core keel_rt_native_sanitizers)
        endif()
    endfunction()
    # Reuse the migrated C probe with the instrumented runtime archive.
    set(_keel_runtime_probe_script "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_runtime.py")
    set(_keel_runtime_probe_source "${CMAKE_CURRENT_BINARY_DIR}/runtime_native_sanitizers.c")
    set(_keel_runtime_probe_generator "${CMAKE_CURRENT_BINARY_DIR}/generate_runtime_sanitizer_probe.py")
    file(GENERATE OUTPUT "${_keel_runtime_probe_generator}" CONTENT [=[
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(sys.argv[1])["C_PROBE"]
Path(sys.argv[2]).write_text(
    probe + "\nint main(void) { return (int)keel_test_runtime_cases(); }\n", encoding="utf-8")
]=])
    add_custom_command(
        OUTPUT "${_keel_runtime_probe_source}"
        COMMAND "${Python3_EXECUTABLE}" "${_keel_runtime_probe_generator}"
                "${_keel_runtime_probe_script}" "${_keel_runtime_probe_source}"
        DEPENDS "${_keel_runtime_probe_generator}" "${_keel_runtime_probe_script}"
        VERBATIM)
    add_executable(kova_runtime_native_sanitizers "${_keel_runtime_probe_source}")
    keel_strip_sanitizer_musl_options(kova_runtime_native_sanitizers)
    keel_link_sanitizer_runtime(kova_runtime_native_sanitizers)
    add_test(NAME kova_runtime_native_sanitizers COMMAND kova_runtime_native_sanitizers)
    set_tests_properties(kova_runtime_native_sanitizers PROPERTIES ENVIRONMENT
        "ASAN_OPTIONS=detect_leaks=1:halt_on_error=1;UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1;LSAN_OPTIONS=exitcode=23")
    add_test(NAME kova_issue071_err_guard_fault_native_sanitizers
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_err_guard_native_sanitizers.py"
            "${_keel_public_exe}" "${KEEL_SANITIZER_CLANG}" "$<TARGET_FILE:keel_rt_native_sanitizers>"
            "$<TARGET_FILE:kova_rt_core>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
endif()

add_test(NAME kova_native_extensions
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" extensions
        "${_keel_public_exe}" native)
set_tests_properties(kova_native_extensions PROPERTIES TIMEOUT 600)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR STREQUAL "x86_64"
   AND CMAKE_BUILD_TYPE STREQUAL "Release")
    # Reserve all four release CI slots for the cold build to avoid oversubscription.
    set_tests_properties(kova_native_extensions PROPERTIES PROCESSORS 4)
endif()
if(KEEL_HAS_RUNTIME_wasm32)
    add_test(NAME kova_native_extensions_wasm
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" extensions
            "${_keel_public_exe}" wasm)
    set_tests_properties(kova_native_extensions_wasm PROPERTIES TIMEOUT 300)
endif()

find_program(KEEL_NODE_EXECUTABLE NAMES node nodejs)
if(KEEL_NODE_EXECUTABLE)
    execute_process(COMMAND "${KEEL_NODE_EXECUTABLE}" -e
        "require('node:test'); if (typeof Response !== 'function') process.exit(1)"
        RESULT_VARIABLE _keel_node_test_support ERROR_QUIET)
    if(_keel_node_test_support STREQUAL "0")
        add_test(NAME kova_wasm_loader_node_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_loader.mjs")
        if(KEEL_HAS_RUNTIME_wasm32)
            add_test(NAME kova_wasm_trace_recorder_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_trace_recorder.mjs")
            set_tests_properties(kova_wasm_trace_recorder_tests PROPERTIES
                ENVIRONMENT "CLANG=${KEEL_WASM_CLANG}")
        endif()
        function(keel_add_wasm_node_test name mode)
            add_test(NAME "${name}" COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_cli.mjs"
                "${mode}" "${_keel_public_exe}")
        endfunction()
        if(KEEL_HAS_RUNTIME_wasm32)
            keel_add_wasm_node_test(kova_wasm32_node_tests wasm32-unknown-unknown)
            add_test(NAME kova_direct_backend_tests COMMAND "${Python3_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_direct_backend.py"
                "${_keel_public_exe}" "${KEEL_NODE_EXECUTABLE}")
            if(KEEL_SPLIT_SLOW_CTESTS)
                foreach(shard RANGE 1 3)
                    keel_add_wasm_node_test(kova_wasm_layered_node_tests_${shard} layered-${shard})
                    set_tests_properties(kova_wasm_layered_node_tests_${shard}
                        PROPERTIES COST 24 PROCESSORS 1)
                endforeach()
            else()
                keel_add_wasm_node_test(kova_wasm_layered_node_tests layered)
            endif()
            add_test(NAME kova_wasm_ai_split_e2e_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_ai_split_e2e.mjs" "${_keel_public_exe}")
            if(KEEL_HAS_RUNTIME_wasip2)
                keel_add_wasm_node_test(kova_wasip2_node_tests wasm32-wasip2)
                keel_add_wasm_node_test(kova_wasip2_structured_log_tests wasip2-structured-logs)
                add_test(NAME kova_wasm_stdlib_tier2 COMMAND "${KEEL_NODE_EXECUTABLE}"
                    "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_stdlib_tier2.mjs"
                    "${CMAKE_CURRENT_BINARY_DIR}")
                set_tests_properties(kova_wasm_stdlib_tier2 PROPERTIES
                    ENVIRONMENT "KOVA=${_keel_public_exe}")
            endif()
        endif()
        if(KEEL_HAS_RUNTIME_wasm64)
            keel_add_wasm_node_test(kova_wasm64_node_tests wasm64-unknown-unknown)
        endif()
    endif()
endif()

function(keel_add_migrated_l3_test suite)
    add_test(NAME kova_${suite}_tests
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_${suite}.py"
                ${ARGN})
endfunction()

function(keel_add_migrated_l3_shard suite shard count cost)
    add_test(NAME kova_${suite}_tests_${shard}
        COMMAND "${Python3_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/run_unittest_shard.py"
                --suite "${suite}" --compiler "${_keel_public_exe}"
                --shard "${shard}/${count}")
    set_tests_properties(kova_${suite}_tests_${shard} PROPERTIES
        COST ${cost}
        PROCESSORS 1
        ENVIRONMENT "KEEL_TEST_TMP_PARENT=${CMAKE_CURRENT_BINARY_DIR}/it")
endfunction()

function(keel_check_l3_llvm_tool result executable)
    execute_process(COMMAND "${executable}" --version
        RESULT_VARIABLE status OUTPUT_VARIABLE version ERROR_QUIET TIMEOUT 10)
    string(REGEX MATCH "LLVM version ([0-9]+\\.[0-9]+\\.[0-9]+)" reported "${version}")
    set(expected "${LLVM_VERSION_MAJOR}.${LLVM_VERSION_MINOR}.${LLVM_VERSION_PATCH}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        # The SDK's command-line tools are distributed separately on macOS.
        set(version_matches FALSE)
        if(CMAKE_MATCH_1 MATCHES "^23\\.")
            set(version_matches TRUE)
        endif()
    elseif(CMAKE_MATCH_1 STREQUAL expected)
        set(version_matches TRUE)
    endif()
    if(status STREQUAL "0" AND version_matches)
        set(${result} TRUE PARENT_SCOPE)
    else()
        set(${result} FALSE PARENT_SCOPE)
    endif()
endfunction()

function(keel_find_l3_llvm_tool variable tool)
    set(${variable} "" CACHE FILEPATH "Path to ${tool} from the selected LLVM SDK")
    if(${variable})
        keel_check_l3_llvm_tool(matches "${${variable}}")
        if(NOT matches)
            message(FATAL_ERROR "${variable} (${${variable}}) is not a compatible LLVM ${tool}.")
        endif()
        return()
    endif()

    set(directories "${LLVM_TOOLS_BINARY_DIR}")
    set(major "${LLVM_VERSION_MAJOR}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        set(major 23)
        list(APPEND directories "$ENV{LLVM_ROOT}/bin")
    endif()
    if(WIN32)
        list(APPEND directories "$ENV{ProgramFiles}/LLVM/bin")
    endif()
    cmake_path(CONVERT "$ENV{PATH}" TO_CMAKE_PATH_LIST path)
    list(APPEND directories ${path})
    list(REMOVE_DUPLICATES directories)
    foreach(directory IN LISTS directories)
        foreach(name IN ITEMS "${tool}" "${tool}-${major}")
            set(candidate "${directory}/${name}${CMAKE_EXECUTABLE_SUFFIX}")
            if(EXISTS "${candidate}")
                keel_check_l3_llvm_tool(matches "${candidate}")
                if(matches)
                    set(${variable} "${candidate}" PARENT_SCOPE)
                    return()
                endif()
            endif()
        endforeach()
    endforeach()
endfunction()

keel_find_l3_llvm_tool(KEEL_L3_LLVM_OPT opt)
keel_find_l3_llvm_tool(KEEL_L3_LLVM_AS llvm-as)
if((NOT KEEL_L3_LLVM_OPT OR NOT KEEL_L3_LLVM_AS) AND NOT KEEL_SHARED_LLVM_BRIDGE)
    # The Windows CI fallback SDK installs LLVM libraries with LLVM_BUILD_TOOLS=OFF.
    # Use that same SDK's IR reader, verifier and pass pipeline for the test invocations.
    set(_keel_l3_llvm_probe "${CMAKE_CURRENT_BINARY_DIR}/l3_llvm_probe.cpp")
    file(GENERATE OUTPUT "${_keel_l3_llvm_probe}" CONTENT [=[
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/IRReader/IRReader.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/raw_ostream.h>

#include <string_view>

int main(int argc, char** argv) {
    const auto arg = [argv](int i) { return std::string_view(argv[i]); };
    const char* input;
    const bool optimize = argc == 6 && arg(1) == "-passes=default<O2>,verify" &&
                          arg(2) == "-S" && arg(4) == "-o" && arg(5) == "-";
    if (argc == 3 && arg(1) == "--disable-output") {
        input = argv[2];
    } else if (argc == 4 && arg(1) == "-passes=verify" && arg(2) == "-disable-output") {
        input = argv[3];
    } else if (optimize) {
        input = argv[3];
    } else {
        llvm::errs() << "Unsupported LLVM IR test arguments\n";
        return 2;
    }

    llvm::LLVMContext context;
    llvm::SMDiagnostic diagnostic;
    auto module = llvm::parseIRFile(input, diagnostic, context);
    if (!module) {
        diagnostic.print(argv[0], llvm::errs());
        return 1;
    }
    if (llvm::verifyModule(*module, &llvm::errs())) return 1;
    if (optimize) {
        llvm::LoopAnalysisManager loops;
        llvm::FunctionAnalysisManager functions;
        llvm::CGSCCAnalysisManager sccs;
        llvm::ModuleAnalysisManager modules;
        llvm::PassBuilder builder;
        builder.registerLoopAnalyses(loops);
        builder.registerFunctionAnalyses(functions);
        builder.registerCGSCCAnalyses(sccs);
        builder.registerModuleAnalyses(modules);
        builder.crossRegisterProxies(loops, functions, sccs, modules);
        auto pipeline = builder.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O2);
        pipeline.run(*module, modules);
        if (llvm::verifyModule(*module, &llvm::errs())) return 1;
        module->print(llvm::outs(), nullptr);
    }
    return 0;
}
]=])
    add_executable(keel_l3_llvm_probe "${_keel_l3_llvm_probe}")
    target_include_directories(keel_l3_llvm_probe SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(_keel_lld_is_shared)
        target_link_libraries(keel_l3_llvm_probe PRIVATE ${_keel_llvm_link_libs})
    else()
        llvm_map_components_to_libnames(_keel_l3_llvm_libs irreader passes)
        target_link_libraries(keel_l3_llvm_probe PRIVATE ${_keel_l3_llvm_libs})
    endif()
    keel_apply_host_link_options(keel_l3_llvm_probe)
    foreach(tool IN ITEMS KEEL_L3_LLVM_OPT KEEL_L3_LLVM_AS)
        if(NOT ${tool})
            set(${tool} "$<TARGET_FILE:keel_l3_llvm_probe>")
        endif()
    endforeach()
endif()
if(KEEL_L3_LLVM_AS)
    keel_add_migrated_l3_test(cgu_codegen "${_keel_public_exe}" "${_keel_backend_rsp}"
        --llvm-as "${KEEL_L3_LLVM_AS}" --probe-harness "${_keel_stage1_test_exe}")
else()
    message(STATUS "LLVM 23 llvm-as unavailable. Install it to enable the cgu_codegen suite.")
endif()
keel_add_migrated_l3_test(debug_decode "${_keel_public_exe}" --backend-rsp "${_keel_backend_rsp}")
if(KEEL_L3_LLVM_OPT)
    keel_add_migrated_l3_test(dwarf_debug "${_keel_public_exe}" --llvm-opt "${KEEL_L3_LLVM_OPT}")
    keel_add_migrated_l3_test(llvm_ir_contracts "${_keel_public_exe}" --llvm-opt "${KEEL_L3_LLVM_OPT}")
else()
    keel_add_migrated_l3_test(dwarf_debug "${_keel_public_exe}")
    message(STATUS "LLVM 23 opt unavailable. Install it to enable the llvm_ir_contracts suite.")
endif()

set(_keel_parallel_migrated_l3_suites
    build_system doc_tool ephemeral_probe governance_cli lint_check llvm_perf
    obs_agent_stream obs_manifest_gov runtime wasm_size_timings wasm_split)
if(KEEL_SPLIT_SLOW_CTESTS)
    list(REMOVE_ITEM _keel_parallel_migrated_l3_suites build_system lint_check)
endif()
foreach(suite IN LISTS _keel_parallel_migrated_l3_suites)
    keel_add_migrated_l3_test(${suite} "${_keel_public_exe}")
endforeach()
foreach(suite IN ITEMS obs_agent_stream obs_manifest_gov)
    add_custom_target(kova_${suite}_tests DEPENDS kova)
endforeach()
if(KEEL_SPLIT_SLOW_CTESTS)
    foreach(shard RANGE 1 4)
        keel_add_migrated_l3_shard(lint_check ${shard} 4 58)
    endforeach()
    foreach(shard RANGE 1 3)
        keel_add_migrated_l3_shard(build_system ${shard} 3 32)
    endforeach()
endif()

foreach(suite IN ITEMS frontend global_cache pipeline)
    keel_add_migrated_l3_test(${suite})
    set_tests_properties(kova_${suite}_tests PROPERTIES ENVIRONMENT "KOVA=${_keel_public_exe}")
endforeach()

keel_add_migrated_l3_test(ed25519)
set_tests_properties(kova_ed25519_tests PROPERTIES
    ENVIRONMENT "KOVA=${_keel_public_exe};KEEL_BACKEND_RSP=${_keel_backend_rsp}")

if(WIN32 AND KEEL_OBSD_EXECUTABLE)
    add_test(NAME kova_obsd_help COMMAND "${KEEL_OBSD_EXECUTABLE}" --help)
endif()
if(UNIX AND KEEL_OBSD_EXECUTABLE)
    add_custom_target(kova_obs_client_cursor_tests DEPENDS kova kova-obsd)
    add_test(NAME kova_obs_client_cursor_tests
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_obs_client_cursor.py"
                --kova "${_keel_public_exe}" --obsd "${KEEL_OBSD_EXECUTABLE}")
    include("${CMAKE_CURRENT_SOURCE_DIR}/tests/obsd_windows/register.cmake")
    set(_keel_obsd_test_daemon "${KEEL_OBSD_EXECUTABLE}")
    if(APPLE)
        # Darwin checks RLIMIT_FSIZE against the descriptor offset before applying O_APPEND.
        # For the audit short-write fixture, place the offset at EOF so the kernel
        # returns a genuine short write even after the daemon repairs the log tail.
        set(_keel_obsd_test_source "${CMAKE_CURRENT_BINARY_DIR}/obsd_test_append_limit.c")
        file(GENERATE OUTPUT "${_keel_obsd_test_source}" CONTENT [=[
#include <fcntl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

static ssize_t write_with_append_limit(int fd, const void *buffer, size_t size) {
    struct rlimit limit;
    if (getrlimit(RLIMIT_FSIZE, &limit) == 0 && limit.rlim_cur != RLIM_INFINITY) {
        const int flags = fcntl(fd, F_GETFL);
        struct stat info;
        if (flags >= 0 && (flags & O_APPEND) && fstat(fd, &info) == 0 && S_ISREG(info.st_mode)) {
            if (lseek(fd, 0, SEEK_END) < 0) return -1;
        }
    }
    return write(fd, buffer, size);
}

typedef ssize_t (*write_fn)(int, const void *, size_t);
__attribute__((used, section("__DATA,__interpose")))
static const struct { write_fn replacement; write_fn original; }
    append_limit_interposer = {write_with_append_limit, write};
]=])
        add_library(keel_obsd_test_append_limit SHARED "${_keel_obsd_test_source}")
        keel_enable_warnings(keel_obsd_test_append_limit)
        set(_keel_obsd_test_daemon "${CMAKE_CURRENT_BINARY_DIR}/obsd-mtls/run-obsd")
        file(GENERATE OUTPUT "${_keel_obsd_test_daemon}" CONTENT [=[#!/bin/sh
export DYLD_INSERT_LIBRARIES="$KEEL_OBSD_TEST_APPEND_LIMIT"
exec "$KEEL_OBSD_TEST_BINARY" "$@"
]=] FILE_PERMISSIONS OWNER_READ OWNER_WRITE OWNER_EXECUTE)
    endif()
    keel_add_migrated_l3_test(obsd_mtls "${_keel_obsd_test_daemon}"
        --kova "${_keel_public_exe}" --stub-library "$<TARGET_FILE:keel_rt_obs_stub>")
    add_custom_target(kova_obsd_mtls_tests DEPENDS kova kova-obsd keel_rt_obs_stub)
    if(TARGET keel_obsd_test_append_limit)
        add_dependencies(kova_obsd_mtls_tests keel_obsd_test_append_limit)
    endif()
    # The mTLS fixture compiles a C client against the two observation archives.
    # Append the host runtime after those archives for native runtime services.
    set(_keel_obsd_test_cc "${CMAKE_CURRENT_BINARY_DIR}/obsd-mtls/cc-with-runtime")
    file(GENERATE OUTPUT "${_keel_obsd_test_cc}" CONTENT [=[#!/bin/sh
exec "$KEEL_OBSD_TEST_CC" "$@" "$KEEL_OBSD_TEST_RT"
]=] FILE_PERMISSIONS OWNER_READ OWNER_WRITE OWNER_EXECUTE)
    set_property(TEST kova_obsd_mtls_tests APPEND PROPERTY ENVIRONMENT
        "CC=\"${_keel_obsd_test_cc}\"" "KEEL_OBSD_TEST_CC=${CMAKE_C_COMPILER}"
        "KEEL_OBSD_TEST_RT=$<TARGET_FILE:keel_rt>")
    if(APPLE)
        set_property(TEST kova_obsd_mtls_tests APPEND PROPERTY ENVIRONMENT
            "KEEL_OBSD_TEST_APPEND_LIMIT=$<TARGET_FILE:keel_obsd_test_append_limit>"
            "KEEL_OBSD_TEST_BINARY=${KEEL_OBSD_EXECUTABLE}")
    endif()
endif()

keel_add_migrated_l3_test(tool_dispatch "${_keel_public_exe}")
set_tests_properties(kova_tool_dispatch_tests PROPERTIES TIMEOUT 120)
keel_add_migrated_l3_test(tooling_ffi "${_keel_public_exe}")

add_test(NAME kova_native_runtime_search
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_native_runtime_search.py"
            "${_keel_public_exe}")

if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_test(NAME kova_relocated_crypto_tests
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" crypto
        "${_keel_public_exe}"
        "${_keel_std_crypto_ed25519}"
        "$<TARGET_FILE:keel_rt>" "$<TARGET_FILE:keel_crypto_rt>" "$<TARGET_FILE:keel_rt_compact>"
        "$<TARGET_FILE:kova_rt_core>")
    add_test(NAME kova_build_system_native COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_native_build.py"
        "${_keel_public_exe}" "${_keel_stage1_test_exe}")
endif()

function(keel_link_test_runtime target)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        # Adapters can both supply and consume runtime symbols. CMake 3.20
        # predates LINK_GROUP, so use the linker flags directly.
        target_link_libraries(${target} PRIVATE
            "-Wl,--start-group" ${ARGN} keel_rt kova_rt_core "-Wl,--end-group")
    else()
        target_link_libraries(${target} PRIVATE ${ARGN} keel_rt kova_rt_core ${ARGN} keel_rt)
    endif()
endfunction()

add_executable(kova_obs_safepoint_tests tests/rt_c99/test_kova_obs_safepoint.c)
target_compile_features(kova_obs_safepoint_tests PRIVATE c_std_11)
keel_link_test_runtime(kova_obs_safepoint_tests)
if(NOT WIN32)
    target_link_libraries(kova_obs_safepoint_tests PRIVATE Threads::Threads)
endif()
if(APPLE)
    target_link_options(kova_obs_safepoint_tests PRIVATE "LINKER:-dead_strip")
endif()
keel_enable_warnings(kova_obs_safepoint_tests)
add_test(NAME kova_obs_safepoint_tests COMMAND kova_obs_safepoint_tests)

add_executable(kova_obs_ring_tests tests/rt_c99/test_kova_obs_ring.c)
keel_link_test_runtime(kova_obs_ring_tests)
if(APPLE)
    target_link_options(kova_obs_ring_tests PRIVATE "LINKER:-dead_strip")
endif()
keel_enable_warnings(kova_obs_ring_tests)
add_test(NAME kova_obs_ring_tests COMMAND kova_obs_ring_tests)

if(UNIX AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    add_executable(kova_hotpatch_v2 tests/rt_c99/test_rt_hotpatch_v2.c)
    target_include_directories(kova_hotpatch_v2 PRIVATE runtime/abi/include)
    keel_link_test_runtime(kova_hotpatch_v2 Threads::Threads ${CMAKE_DL_LIBS})
    add_test(NAME kova_hotpatch_v2 COMMAND kova_hotpatch_v2)
    set_tests_properties(kova_hotpatch_v2 PROPERTIES TIMEOUT 60)
endif()

if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    add_executable(kova_rt_wasm_json_tests tests/test_rt_wasm_json.c)
    if(KOVA_RT_PURE_TYPES)
        keel_link_test_runtime(kova_rt_wasm_json_tests)
    else()
        target_sources(kova_rt_wasm_json_tests PRIVATE runtime/native/rt_wasm_json.c)
    endif()
    target_include_directories(kova_rt_wasm_json_tests PRIVATE runtime/abi/include)
    keel_enable_warnings(kova_rt_wasm_json_tests)
    add_test(NAME kova_rt_wasm_json_tests COMMAND kova_rt_wasm_json_tests)
endif()

# MSVC enables the runtime headers' C11 atomics in its C11 mode.
set(_keel_runtime_test_c_standard 99)
if(MSVC)
    set(_keel_runtime_test_c_standard 11)
endif()

function(keel_add_runtime_test module)
    set(target kova_rt_${module}_tests)
    add_executable(${target} tests/rt_c99/test_rt_${module}.c)
    set_target_properties(${target} PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
    keel_link_test_runtime(${target} ${ARGN})
    keel_enable_warnings(${target})
    add_test(NAME ${target} COMMAND ${target})
endfunction()

keel_add_runtime_test(carrier_sched)
if(NOT MSVC)
    target_compile_options(kova_rt_carrier_sched_tests PRIVATE -fexceptions)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_libraries(kova_rt_carrier_sched_tests PRIVATE m)
endif()
set_tests_properties(kova_rt_carrier_sched_tests PROPERTIES TIMEOUT 90)
keel_add_runtime_test(sched_pressure)
set_target_properties(kova_rt_sched_pressure_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_pressure_tests PROPERTIES TIMEOUT 60)
keel_add_runtime_test(sched_deque)
set_target_properties(kova_rt_sched_deque_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_deque_tests PROPERTIES TIMEOUT 60)
keel_add_runtime_test(sched_park)
set_target_properties(kova_rt_sched_park_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_park_tests PROPERTIES TIMEOUT 60)
keel_add_runtime_test(sched_timer)
set_target_properties(kova_rt_sched_timer_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_timer_tests PROPERTIES TIMEOUT 60)
keel_add_runtime_test(wait_core keel_rt_obs_stub)
set_target_properties(kova_rt_wait_core_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_wait_core_tests PROPERTIES TIMEOUT 60)
keel_add_runtime_test(sync)
add_test(NAME kova_rt_select_cancel COMMAND kova_rt_sync_tests)
set_tests_properties(kova_rt_select_cancel PROPERTIES ENVIRONMENT "KOVA_SYNC_TEST=select_cancel" TIMEOUT 60)
add_test(NAME kova_rt_select_budget COMMAND kova_rt_sync_tests)
set_tests_properties(kova_rt_select_budget PROPERTIES
    ENVIRONMENT "KOVA_SYNC_TEST=select_budget"
    PASS_REGULAR_EXPRESSION "async frame budget exceeded" TIMEOUT 60)
# Run the native exception check alongside the standalone C99 sync suite.
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp" CONTENT [=[
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_core.h"

#include <cstdio>
#include <cstdlib>

extern "C" int keel_test_rt_sync_c99_main(void);

namespace {
void check(bool condition, const char* message) {
    if (!condition) {
        std::fputs(message, stderr);
        std::fputc('\n', stderr);
        std::abort();
    }
}

void test_task_scope_guard_native_unwind() {
    struct Trap {};
    struct Guard {
        keel_task_scope_guard_t scope;
        bool& destroyed;

        Guard(keel_local_sched_t* scheduler, bool& destroyed) : destroyed(destroyed) {
            check(keel_task_scope_guard_enter_local(&scope, scheduler, 0),
                  "could not create a TaskScope guard for native unwinding");
        }

        ~Guard() {
            check(!scope.scope && scope.result == -1,
                  "trap cleanup did not cancel and release the native TaskScope");
            check(keel_task_scope_guard_leave(&scope, KEEL_CLEANUP_NORMAL) == -1,
                  "TaskScope destructor did not preserve the trap cleanup result");
            destroyed = true;
        }
    };

    auto* scheduler = keel_local_sched_create(0);
    check(scheduler, "could not create native unwind TaskScope scheduler");
    auto* mark = keel_cleanup_top();
    const bool ok = keel_rt_isolate_call_unwind([](void* arg) -> int64_t {
        bool destroyed = false;
        try {
            Guard guard(static_cast<keel_local_sched_t*>(arg), destroyed);
            keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside native TaskScope");
            std::abort();
        } catch (const Trap&) {
            check(destroyed, "native trap must unwind the TaskScope guard before it is caught");
            return 0;
        }
    }, scheduler, [] { throw Trap{}; });
    check(!ok && keel_cleanup_top() == mark, "native TaskScope trap did not restore the caller's chain");
    keel_local_sched_destroy(scheduler);
}

void test_fixed_scope_callback_native_unwind() {
    struct CallbackFailure {};
    for (int race = 0; race < 2; ++race) {
        keel_task_scope_group_t group;
        keel_task_scope_group_init(&group, nullptr, 0);
        check(keel_task_scope_spawn(&group, [](keel_cancel_state_t*, void*, int64_t*) -> int {
            throw CallbackFailure{};
        }, nullptr) == 0, "could not admit a throwing callback");
        bool caught = false;
        try {
            if (race) keel_task_scope_race(&group, nullptr, nullptr);
            else keel_task_scope_join_all(&group);
        } catch (const CallbackFailure&) {
            caught = true;
        }
        check(caught && !group.tasks[0].finished, "scope dispatch must preserve native callback unwinding");
    }
}
} // namespace

int main() {
    test_task_scope_guard_native_unwind();
    test_fixed_scope_callback_native_unwind();
    return keel_test_rt_sync_c99_main();
}
]=] @ONLY)
target_sources(kova_rt_sync_tests PRIVATE "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp")
target_compile_definitions(kova_rt_sync_tests PRIVATE "$<$<COMPILE_LANGUAGE:C>:main=keel_test_rt_sync_c99_main>")
if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
    keel_apply_host_link_options(kova_rt_sync_tests)
endif()
keel_add_runtime_test(io_fs)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_options(kova_rt_io_fs_tests PRIVATE
        LINKER:--wrap=keel_pal_fs_open_beneath
        LINKER:--wrap=keel_pal_fs_info_at
        LINKER:--wrap=keel_pal_fs_scan_borrowed)
endif()
keel_add_runtime_test(net_tls ${_keel_static_tls_target})
if(_keel_static_tls_target)
    # The DNS assertions need a resolver hook in a fully static executable.
    target_compile_definitions(kova_rt_net_tls_tests PRIVATE KEEL_TEST_STATIC_MUSL)
    target_link_options(kova_rt_net_tls_tests PRIVATE LINKER:--wrap=getaddrinfo)
endif()
keel_add_runtime_test(http_tls)
set_tests_properties(kova_rt_http_tls_tests PROPERTIES RUN_SERIAL TRUE)
# Share std.http's frame scanner with the native transport test harness.
set(_keel_http_frame_object "${CMAKE_CURRENT_BINARY_DIR}/http_frame${CMAKE_C_OUTPUT_EXTENSION}")
set(_keel_http_frame_library "${CMAKE_CURRENT_BINARY_DIR}/http_frame${CMAKE_SHARED_LIBRARY_SUFFIX}")
keel_source_path(_keel_http_frame "${CMAKE_CURRENT_SOURCE_DIR}/tests/rt_c99/http_frame")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_http_frame}")
file(READ "${_keel_http_frame}" _keel_http_frame_source)
# The native fixture only exercises the scanner. Load that module directly.
string(REPLACE "import std.http.{http_wire_frame_length}" "import std.http.scan.{http_wire_frame_length}"
    _keel_http_frame_source "${_keel_http_frame_source}")
set(_keel_http_frame_fixture "${CMAKE_CURRENT_BINARY_DIR}/http-frame-test/http_frame.kova")
file(CONFIGURE OUTPUT "${_keel_http_frame_fixture}" CONTENT "${_keel_http_frame_source}" @ONLY)
add_custom_command(
    OUTPUT "${_keel_http_frame_object}"
    BYPRODUCTS "${_keel_http_frame_library}"
    COMMAND "${CMAKE_COMMAND}" -E env "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
        "${_keel_public_exe}" build "${_keel_http_frame_fixture}"
        --shared --release "--keep-obj=${_keel_http_frame_object}" -o "${_keel_http_frame_library}"
    DEPENDS kova "${_keel_stage1_exe}"
        "${_keel_http_frame_fixture}" ${_keel_std_sources}
    VERBATIM)
target_sources(kova_rt_http_tls_tests PRIVATE "${_keel_http_frame_object}")
keel_add_runtime_test(os_crypto)
keel_add_runtime_test(core_mem)
keel_add_runtime_test(arena_dma_reclaim)
add_dependencies(kova_rt_arena_dma_reclaim_tests kova_rt_io_fs_tests)
set_tests_properties(kova_rt_arena_dma_reclaim_tests PROPERTIES TIMEOUT 30)
if(KEEL_NATIVE_SANITIZER_TESTS)
    add_executable(kova_rt_arena_dma_reclaim_sanitizers tests/rt_c99/test_rt_arena_dma_reclaim.c)
    keel_strip_sanitizer_musl_options(kova_rt_arena_dma_reclaim_sanitizers)
    set_target_properties(kova_rt_arena_dma_reclaim_sanitizers PROPERTIES
        C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
    keel_link_sanitizer_runtime(kova_rt_arena_dma_reclaim_sanitizers)
    add_dependencies(kova_rt_arena_dma_reclaim_tests kova_rt_arena_dma_reclaim_sanitizers)
    add_test(NAME kova_rt_arena_dma_reclaim_sanitizers COMMAND kova_rt_arena_dma_reclaim_sanitizers)
    set_tests_properties(kova_rt_arena_dma_reclaim_sanitizers PROPERTIES TIMEOUT 30 ENVIRONMENT
        "ASAN_OPTIONS=detect_leaks=1:halt_on_error=1;UBSAN_OPTIONS=halt_on_error=1;LSAN_OPTIONS=exitcode=23")
endif()
keel_add_runtime_test(mem_arena_obs)
keel_add_runtime_test(debug)

add_executable(kova_pal_windows_env_tests tests/test_pal_windows_env.c)
set_target_properties(kova_pal_windows_env_tests PROPERTIES C_STANDARD 99 C_EXTENSIONS OFF)
target_include_directories(kova_pal_windows_env_tests PRIVATE runtime/native)
keel_enable_warnings(kova_pal_windows_env_tests)
add_test(NAME kova_pal_windows_env_tests COMMAND kova_pal_windows_env_tests)

keel_add_runtime_test(collections)
keel_add_runtime_test(obs_stub keel_rt_obs_stub)
add_dependencies(kova_rt_obs_stub_tests kova_rt_mem_arena_obs_tests)
if(UNIX)
    add_executable(kova_obs_log_export_tests runtime/obs/tests/log_export_test.c)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        keel_link_test_runtime(kova_obs_log_export_tests)
    else()
        target_link_libraries(kova_obs_log_export_tests PRIVATE kova_rt_core keel_rt kova_rt_core keel_rt)
    endif()
    keel_enable_warnings(kova_obs_log_export_tests)
    add_test(NAME kova_obs_log_export_tests COMMAND kova_obs_log_export_tests)
    set_tests_properties(kova_obs_log_export_tests PROPERTIES TIMEOUT 30)
    add_dependencies(kova_rt_obs_stub_tests kova_obs_log_export_tests)
endif()
if(TARGET kova_flight_recorder_tests)
    add_dependencies(kova_rt_obs_stub_tests kova_flight_recorder_tests)
endif()
if(TARGET kova-obsd)
    add_dependencies(kova_rt_obs_stub_tests kova-obsd)
endif()
if(TARGET keel_obsd_test_append_limit)
    add_dependencies(kova_rt_obs_stub_tests keel_obsd_test_append_limit)
endif()

if(UNIX)
    add_executable(kova_rt_stack_guard_tests tests/test_rt_stack_guard.c)
    set_target_properties(kova_rt_stack_guard_tests PROPERTIES C_STANDARD 99 C_EXTENSIONS OFF)
    keel_link_test_runtime(kova_rt_stack_guard_tests)
    keel_enable_warnings(kova_rt_stack_guard_tests)
    add_test(NAME kova_rt_stack_guard_tests COMMAND kova_rt_stack_guard_tests)
    set_tests_properties(kova_rt_stack_guard_tests PROPERTIES TIMEOUT 15)
endif()

add_executable(kova_m23_task_arena_tests tests/rt_c99/test_m23_task_arena.c)
set_target_properties(kova_m23_task_arena_tests PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
keel_link_test_runtime(kova_m23_task_arena_tests)
keel_apply_rpath(kova_m23_task_arena_tests)
keel_enable_warnings(kova_m23_task_arena_tests)
add_test(NAME kova_m23_task_arena_tests COMMAND kova_m23_task_arena_tests)
set_tests_properties(kova_m23_task_arena_tests PROPERTIES TIMEOUT 60)

add_executable(kova_stackless_coro_tests tests/rt_c99/test_stackless_coro.c)
set_target_properties(kova_stackless_coro_tests PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
keel_link_test_runtime(kova_stackless_coro_tests)
keel_apply_rpath(kova_stackless_coro_tests)
add_dependencies(kova_stackless_coro_tests kova)
keel_enable_warnings(kova_stackless_coro_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
keel_source_path(_keel_coro_stackless_demo "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/coro_stackless_demo")
add_test(NAME kova_stackless_coro_tests
         COMMAND kova_stackless_coro_tests "${_keel_public_exe}"
                 "${_keel_coro_stackless_demo}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
# The Debug compiler runs the parity matrix and fallback fixtures serially.
set_tests_properties(kova_stackless_coro_tests PROPERTIES TIMEOUT 660)

if(KEEL_LINUX_CI_TEST_SHARDS)
    # Wall times rounded from CI run 47804971234. CTest starts heavier tests first.
    set_tests_properties(kova_ephemeral_probe_tests PROPERTIES COST 270)
    if(TEST kova_lint_check_tests)
        set_tests_properties(kova_lint_check_tests PROPERTIES COST 230)
    endif()
    set_tests_properties(kova_global_cache_tests PROPERTIES COST 195)
    if(TEST kova_build_system_native)
        set_tests_properties(kova_build_system_native PROPERTIES COST 130)
    endif()
    if(TEST kova_build_system_tests)
        set_tests_properties(kova_bootstrap_dependencies kova_build_system_tests PROPERTIES COST 95)
    else()
        set_tests_properties(kova_bootstrap_dependencies PROPERTIES COST 95)
    endif()
    set_tests_properties(kova_tooling_ffi_tests PROPERTIES COST 70)
    set_tests_properties(kova_doc_tool_tests kova_native_runtime_search PROPERTIES COST 55)
    if(TEST kova_wasm_layered_node_tests)
        set_tests_properties(kova_wasm_layered_node_tests PROPERTIES COST 70)
    endif()
    if(TEST kova_wasm_stdlib_tier2)
        set_tests_properties(kova_wasm_stdlib_tier2 PROPERTIES COST 55)
    endif()
    set_tests_properties(kova_emit_analysis_tests kova_live_compiler_opts kova_obs_manifest_gov_tests PROPERTIES COST 40)
    set_tests_properties(kova_pipeline_tests kova_stackless_coro_tests PROPERTIES COST 35)
    set_tests_properties(kova_debug_decode_tests kova_relocated_crypto_tests kova_llvm_perf_tests PROPERTIES COST 30)
    # This suite needs all four runner CPUs to stay inside its timeout.
    set_tests_properties(kova_cgu_codegen_tests PROPERTIES COST 25 PROCESSORS 4)
endif()

if(TEST kova_cgu_codegen_tests)
    # test_parallel_cache_and_execution asserts an incremental codegen
    # wall-clock budget and needs exclusive runner CPUs under ctest --parallel.
    set_tests_properties(kova_cgu_codegen_tests PROPERTIES RUN_SERIAL TRUE)
endif()

if(UNIX)
    # Keep generated test sources and their relative imports in the build tree.
    set(_keel_import_test_tmp "${CMAKE_CURRENT_BINARY_DIR}/import-test-tmp")
    file(MAKE_DIRECTORY "${_keel_import_test_tmp}")
    foreach(source_test IN ITEMS
            kova_stage1_check_snapshot kova_stackless_coro_tests
            kova_wasm_ai_split_e2e_tests kova_lint_check_tests)
        if(TEST ${source_test})
            set_property(TEST ${source_test} APPEND PROPERTY
                ENVIRONMENT "TMPDIR=${_keel_import_test_tmp}")
        endif()
    endforeach()
endif()

foreach(_keel_coro_verifier_case IN ITEMS harness harness_2 0 2)
    add_test(NAME kova_coro_verifier_${_keel_coro_verifier_case}
        COMMAND ${_keel_stage1_bootstrap_env}
            "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/coro_verifier/run.py"
            "${_keel_coro_verifier_case}" "${_keel_public_exe}")
    set_tests_properties(kova_coro_verifier_${_keel_coro_verifier_case} PROPERTIES TIMEOUT 660)
endforeach()
set_tests_properties(kova_coro_verifier_harness kova_coro_verifier_harness_2 PROPERTIES TIMEOUT 1200)

# Active Zero-KIR / M22 / M23 / M24 / Direct AArch64 / Boundary Audit CTests.
add_test(NAME kova_stage1_boundary_audit
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/scripts/audit_stage1_boundaries.py")
set_tests_properties(kova_stage1_boundary_audit PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 60)

add_test(NAME kova_m22_zero_kir_build
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_m22_zero_kir_build.py)
set_tests_properties(kova_m22_zero_kir_build PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
    TIMEOUT 180)

if(APPLE AND CMAKE_SYSTEM_PROCESSOR MATCHES "arm64|aarch64")
    add_test(NAME kova_direct_aarch64_macos_e2e
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_direct_aarch64_macos_e2e.py)
    set_tests_properties(kova_direct_aarch64_macos_e2e PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
        TIMEOUT 180)
endif()

add_test(NAME kova_m24_combined_e2e_mem
    COMMAND "${CMAKE_CURRENT_BINARY_DIR}/kova" run --sanitize=mem
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/m24_combined_e2e_test.kova")
set_tests_properties(kova_m24_combined_e2e_mem PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 120)

if(UNIX)
    add_test(NAME kova_web_sqlite_service_e2e
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/examples/web_sqlite_service/verify_e2e.py")
    set_tests_properties(kova_web_sqlite_service_e2e PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
        TIMEOUT 180)
endif()

if(NOT KOVA_ENABLE_LEGACY_KIR_CTESTS)
    set(_kova_zerokir_active_ctests
        kova_stage1_boundary_audit
        kova_m22_zero_kir_build
        kova_direct_aarch64_macos_e2e
        kova_m24_combined_e2e_mem
        kova_web_sqlite_service_e2e
        kova_rt_abi_parity_checker
        kova_llvm_bridge_worker_cache
        kova_stage2_no_stage0
        kova_diagnostic_registry
        kova_std_http_wire_demo
        kova_lsp_semantic_tokens_positions
        kova_rt_atomic_nosuspend
        kova_rt_sys_posix
        kova_rt_mem_arena_frozen_slot
        kova_rt_coro_stack_carrier
        kova_rt_sched_steal_timer_park
        kova_rt_sync_mutex_sem_channel
        kova_sync_guard_short_circuit
        kova_rt_obs_event_ledger
        kova_live_provider_adapter
        kova_incident_consumer_adapter
        kova_cgu_partition
        kova_link_action_input
        kova_remote_cost_selector_kernel
        kova_bundle_range_index
        kova_trust_domain_kernel
        kova_wasm_loader_node_tests
        kova_wasm_trace_recorder_tests
        kova_governance_cli_tests
        kova_ed25519_tests
        kova_tool_dispatch_tests
        kova_hotpatch_v2
        kova_rt_wasm_json_tests
        kova_rt_sched_deque_tests
        kova_rt_sched_timer_tests
        kova_rt_http_tls_tests
        kova_rt_select_cancel
        kova_rt_select_budget
        kova_rt_arena_dma_reclaim_tests
        kova_rt_mem_arena_obs_tests
        kova_rt_debug_tests
        kova_pal_windows_env_tests
        kova_rt_collections_tests
        kova_obs_log_export_tests
        kova_m23_task_arena_tests
    )
    get_property(_kova_all_ctests DIRECTORY PROPERTY TESTS)
    foreach(_kova_t IN LISTS _kova_all_ctests)
        list(FIND _kova_zerokir_active_ctests "${_kova_t}" _kova_idx)
        if(_kova_idx EQUAL -1)
            set_tests_properties("${_kova_t}" PROPERTIES DISABLED TRUE)
        endif()
    endforeach()
endif()

# Long-running suites commonly spawn compilers. Reserve at least two CTest
# slots unless a suite already has a stronger reservation or runs serially.
get_property(_keel_registered_tests DIRECTORY PROPERTY TESTS)
foreach(_keel_test IN LISTS _keel_registered_tests)
    get_property(_keel_timeout TEST "${_keel_test}" PROPERTY TIMEOUT)
    get_property(_keel_processors TEST "${_keel_test}" PROPERTY PROCESSORS)
    get_property(_keel_serial TEST "${_keel_test}" PROPERTY RUN_SERIAL)
    if(_keel_timeout AND _keel_timeout GREATER_EQUAL 300 AND NOT _keel_processors AND NOT _keel_serial)
        set_property(TEST "${_keel_test}" PROPERTY PROCESSORS 2)
    endif()
endforeach()
