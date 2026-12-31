# verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-vt-step0 -j 2 --target test_vtn_abi kova_rt_carrier_sched_tests kova_rt_sched_pressure_tests kova_rt_sched_deque_tests kova_rt_sched_park_tests && build-vt-step0/test_vtn_abi && build-vt-step0/kova_rt_carrier_sched_tests && build-vt-step0/kova_rt_sched_pressure_tests && build-vt-step0/kova_rt_sched_deque_tests && build-vt-step0/kova_rt_sched_park_tests && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && git diff --check
# Several test fixtures use the native SDK's C++ compiler.
if(NOT CMAKE_CXX_COMPILER_LOADED)
    return()
endif()

# Tests
enable_testing()
option(KOVA_ENABLE_LEGACY_KIR_CTESTS "Enable pre-Zero-KIR legacy CTest suites and stage1-tests harness" OFF)
add_test(NAME kova_rt_abi_parity_checker
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_check_rt_abi_parity.py")
if(TARGET kova_llvm_bridge)
    add_executable(kova_llvm_bridge_abi_tests tests/test_llvm_bridge_abi.c)
    if(APPLE AND (KEEL_SHARED_LLVM_BRIDGE OR KEEL_LAZY_LLVM_BRIDGE))
        target_sources(kova_llvm_bridge_abi_tests PRIVATE compiler/backend/llvm/bridge/macho_stack.c)
    endif()
    set_target_properties(kova_llvm_bridge_abi_tests PROPERTIES C_STANDARD 99 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
    target_link_libraries(kova_llvm_bridge_abi_tests PRIVATE kova_llvm_bridge)
    keel_enable_warnings(kova_llvm_bridge_abi_tests)
    keel_apply_host_link_options(kova_llvm_bridge_abi_tests)

    set(_keel_llvm_bridge_test_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm bridge ABI outputs")
    file(MAKE_DIRECTORY "${_keel_llvm_bridge_test_dir}")
    target_compile_definitions(kova_llvm_bridge_abi_tests PRIVATE
        KEEL_ABI_TEST_DIR="${_keel_llvm_bridge_test_dir}"
        KEEL_ABI_TEST_SDK="${_keel_macos_sdk}")
    add_test(NAME kova_llvm_bridge_abi_tests
        COMMAND kova_llvm_bridge_abi_tests "${_keel_llvm_bridge_test_dir}" ${_keel_macos_sdk})
    add_test(NAME kova_llvm_bridge_worker_cache
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_bridge_worker_cache.py"
            "$<TARGET_FILE:kova_llvm_bridge_abi_tests>" "${_keel_public_exe}")
    if(NOT KEEL_PREBUILT_LLVM_BRIDGE)
        add_dependencies(kova kova_llvm_bridge_abi_tests)
    endif()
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
add_test(NAME kova_emit_analysis_closures_and_filter
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_emit_analysis_closures_and_filter.py)
set_tests_properties(kova_emit_analysis_closures_and_filter PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2108_closure_capture_auth
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest
            tests/cli/test_kov2108_closure_capture_auth.py)
set_tests_properties(kova_kov2108_closure_capture_auth PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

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
            "KOVA_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KEEL_CGU_JOBS=1"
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

add_test(NAME kova_official_offline_pkg_discovery_kov1826
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_official_offline_pkg_discovery_kov1826.py)
set_tests_properties(kova_official_offline_pkg_discovery_kov1826 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_diagnostic_registry
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/check_diagnostic_registry.py"
            --compiler "${_keel_public_exe}")
set_tests_properties(kova_diagnostic_registry PROPERTIES TIMEOUT 300)

add_test(NAME kova_effect_report_cli
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_effect_report_cli.py"
            "${_keel_public_exe}")
set_tests_properties(kova_effect_report_cli PROPERTIES TIMEOUT 180)

add_test(NAME kova_effect_diff_escape_hatches
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/bmeta_three_layer/test_effect_diff.py"
            "${_keel_public_exe}")
set_tests_properties(kova_effect_diff_escape_hatches PROPERTIES TIMEOUT 180)

add_test(NAME kova_public_effect_compat
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_public_effect_compat.py"
            "${_keel_public_exe}")
set_tests_properties(kova_public_effect_compat PROPERTIES TIMEOUT 300)

add_test(NAME kova_inferred_vs_public_effect_promises
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_inferred_vs_public_effect_promises.py"
            "${_keel_public_exe}")
set_tests_properties(kova_inferred_vs_public_effect_promises PROPERTIES TIMEOUT 300)

add_test(NAME kova_effects_hof_trait_ffi_xpkg
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_effects_hof_trait_ffi_xpkg.py"
            "${_keel_public_exe}")
set_tests_properties(kova_effects_hof_trait_ffi_xpkg PROPERTIES TIMEOUT 360)

add_test(NAME kova_kov2091_positional_calls
    COMMAND "${_keel_public_exe}" run --opt=0
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2091_positional_calls.kova")
set_tests_properties(kova_kov2091_positional_calls PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2091_positional_calls_cli
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2091_positional_calls.py")
set_tests_properties(kova_kov2091_positional_calls_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov1994_scoped_cb_contract
    COMMAND "${_keel_public_exe}" run --opt=0
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov1994_scoped_cb_contract_test.kova")
set_tests_properties(kova_kov1994_scoped_cb_contract PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov1994_ordinary_pkg_par_callbacks
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov1994_ordinary_pkg_par_callbacks.py"
            "${_keel_public_exe}")
set_tests_properties(kova_kov1994_ordinary_pkg_par_callbacks PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov2022_executor_boundary
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2022_executor_boundary.py"
            "${_keel_public_exe}"
            "$<TARGET_FILE:kova_kov2022_executor_probe>")
set_tests_properties(kova_kov2022_executor_boundary PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov2122_third_party_rule_lock
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2122_third_party_rule_lock.py"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2122_third_party_rule_lock PROPERTIES
    TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")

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

add_test(NAME kova_rt_pure_types_ab_parity
    COMMAND "${_keel_public_exe}" test --release
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/rt_pure_types_ab_parity.kova")
set_tests_properties(kova_rt_pure_types_ab_parity PROPERTIES TIMEOUT 120)

set(_keel_native_test_runtime_env)
if(KEEL_PREBUILT_STAGE1_COMPILER AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The copied compiler embeds its producer's runtime path. Link fixtures
    # against the runtime built for this configuration.
    list(APPEND _keel_native_test_runtime_env "KOVA_RT_LIB=$<TARGET_FILE:kova_rt>")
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
    cgu_shard_direct_fallback
    std_stage_b
    comptime_pir_vm_kov1488
    hir_facts_7d_bmeta_kov1442
    tls_sanitizers_freestanding_kov1433
    cli_sanitizer_e2e_kov1705
    contract_ensures_and_comptime_hof
    contract_ir_wdvc_kov1690
    progressive_lint_phase2_cfg
    lint_batch_arena_reclaim
    lsp_semantic_tokens_positions
    fmt_layout_and_imports_regressions
    fmt_w23_regressions
    lsp_batch_multiline_and_pruning
    pir_scc_e0912_and_sema_json
    llvm_ffi_abi_boundaries
    llvm_zero_ll_bootstrap
    kov1794_const_match
    kov2035_numeric_typing
    kov2036_numeric_conversions
    kov2140_vec_clone_bounds
    kov2039_strict_numeric
    kov1796_sync_hof_recursion
    obs_export_lifecycle_and_redaction
    verify_g1_enum_termination_ghost)
    add_test(NAME kova_${_suite}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest "tests/cli/test_${_suite}.py")
    set_tests_properties(kova_${_suite} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_STD_SDK=${_kova_std_sdk};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli"
        TIMEOUT 300)
endforeach()
set_property(TEST kova_kov2039_strict_numeric APPEND PROPERTY ENVIRONMENT "KOV2039_LIVE=1")
# Each RSS fixture has its own compiler invocation budget. Run the two most
# expensive fixtures separately so their cumulative time cannot exhaust the
# suite's CTest deadline.
set(_kova_memory_test_class tests.cli.test_compiler_and_lint_memory_budget.CompilerAndLintMemoryBudgetTests)
set(_keel_memory_environment "KOVA_BIN=${_keel_public_exe};KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_STD_SDK=${_kova_std_sdk};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli")
add_test(NAME kova_compiler_and_lint_memory_budget
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest
        ${_kova_memory_test_class}.test_borrow_diagnostic_after_frontend_release
        ${_kova_memory_test_class}.test_trace_preserves_check_diagnostics
        ${_kova_memory_test_class}.test_hello_check_and_build_memory
        ${_kova_memory_test_class}.test_materialized_kir_retains_shared_body_digest
        ${_kova_memory_test_class}.test_same_package_directory_lint_shares_source_checks_and_semantic_hints
        ${_kova_memory_test_class}.test_lint_distinguishes_packages_and_keeps_sibling_copy_warnings
        ${_kova_memory_test_class}.test_lint_rechecks_siblings_after_package_analysis_fails
        ${_kova_memory_test_class}.test_cross_file_lint_batches_preserve_order_with_bounded_rss)
foreach(_kova_memory_case IN ITEMS compiler_check_memory_and_phase_trace lint_peak_rss_and_retained_import_diagnostic)
    add_test(NAME kova_compiler_and_lint_memory_budget_${_kova_memory_case}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest ${_kova_memory_test_class}.test_${_kova_memory_case})
endforeach()
set_tests_properties(kova_compiler_and_lint_memory_budget
    kova_compiler_and_lint_memory_budget_compiler_check_memory_and_phase_trace
    kova_compiler_and_lint_memory_budget_lint_peak_rss_and_retained_import_diagnostic
    PROPERTIES WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_memory_environment}" TIMEOUT 300 PROCESSORS 2)

set_tests_properties(kova_cgu_shard_direct_fallback PROPERTIES TIMEOUT 900 RUN_SERIAL TRUE COST 310)
set_tests_properties(kova_progressive_lint_phase2_cfg PROPERTIES TIMEOUT 1200)
set_tests_properties(kova_lint_batch_arena_reclaim PROPERTIES TIMEOUT 600)
add_test(NAME kova_llvm_probestack_loopmd
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_llvm_probestack_loopmd.py")
set_tests_properties(kova_llvm_probestack_loopmd PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_memory_environment}" TIMEOUT 300)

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
    runtime_diag/incident_bundle
    runtime_diag/incident_bundle_persist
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

add_test(NAME kova_kov2081_match_ownership
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2081_match_ownership.py)
set_tests_properties(kova_kov2081_match_ownership PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2081_match_cancel
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2081_match_cancel.py)
set_tests_properties(kova_kov2081_match_cancel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 260)

add_test(NAME kova_kov2083_match_cancel
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2083_match_cancel.py)
set_tests_properties(kova_kov2083_match_cancel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 260)

add_test(NAME kova_kov2081_match_cleanup
    COMMAND "${_keel_public_exe}" test --sanitize=mem
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/kov2081_match_cleanup_test.kova")
set_tests_properties(kova_kov2081_match_cleanup PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_eq_cmp_hash_law_replay
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2060/test_laws.py")
set_tests_properties(kova_eq_cmp_hash_law_replay PROPERTIES TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}")

add_test(NAME kova_kov2109_callable_permissions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2109_callable_binding.Permissions)
set_tests_properties(kova_kov2109_callable_permissions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 360)

add_test(NAME kova_eq_cmp_hash_laws
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2060/laws.py" "${_keel_public_exe}")
set_tests_properties(kova_eq_cmp_hash_laws PROPERTIES TIMEOUT 180
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}")



add_test(NAME kova_kov2093_call_roles
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2093_call_roles)
set_tests_properties(kova_kov2093_call_roles PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_offline_package_identity_kov2024
    COMMAND "${Python3_EXECUTABLE}" -B
            tests/cli/test_offline_package_identity_kov2024.py)
set_tests_properties(kova_offline_package_identity_kov2024 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov1918_offline_upgrade
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_dep_upgrade_report.py")
set_tests_properties(kova_kov1918_offline_upgrade PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 120)

add_test(NAME kova_kov1918_upgrade_report
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_dep_upgrade_report.py")
set_tests_properties(kova_kov1918_upgrade_report PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_library_conformance_env}"
    TIMEOUT 30)

add_test(NAME kova_kov2032_locked_replay
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/locked_replay_kov2032.py")
set_tests_properties(kova_kov2032_locked_replay PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2032_r22_handoff
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_locked_replay_kov2032.py")
set_tests_properties(kova_kov2032_r22_handoff PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2078_openness
    COMMAND "${_keel_public_exe}" test
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2078_openness_test.kova" --opt=0)
set_tests_properties(kova_kov2078_openness PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 900)

add_test(NAME kova_kov2078_openness_cli
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2078_openness.py)
set_tests_properties(kova_kov2078_openness_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2082_open_access
    COMMAND "${_keel_public_exe}" test
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2082_open_access_test.kova" --opt=0)
set_tests_properties(kova_kov2082_open_access PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov1913_worktree_handoff
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kov1913_worktree_handoff.py)
set_tests_properties(kova_kov1913_worktree_handoff PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_comparison_dispatch
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2056/comparisons.py"
            "${_keel_public_exe}" dispatch)
set_tests_properties(kova_comparison_dispatch PROPERTIES TIMEOUT 240 ENVIRONMENT "${_keel_library_conformance_env}")

add_test(NAME kova_comparison_lint_evidence
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2061/evidence.py"
            "${_keel_public_exe}" lint)
set_tests_properties(kova_comparison_lint_evidence PROPERTIES
    TIMEOUT 300 ENVIRONMENT "${_keel_library_conformance_env}")

add_test(NAME kova_kov2062_comparison_run
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2062/parity.py"
            "${_keel_public_exe}" run)
set_tests_properties(kova_kov2062_comparison_run PROPERTIES
    ENVIRONMENT "${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2144_copy_cost_cli
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/kov2144_copy_cost.py" "${_keel_public_exe}")
set_tests_properties(kova_kov2144_copy_cost_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_comparison_reject
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2056/comparisons.py"
            "${_keel_public_exe}" reject)
set_tests_properties(kova_comparison_reject PROPERTIES TIMEOUT 240 ENVIRONMENT "${_keel_library_conformance_env}")

add_test(NAME kova_comparison_query_evidence
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2061/evidence.py"
            "${_keel_public_exe}" query)
set_tests_properties(kova_comparison_query_evidence PROPERTIES
    TIMEOUT 300 ENVIRONMENT "${_keel_library_conformance_env}")

add_test(NAME kova_kov2062_comparison_check
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_SOURCE_DIR}/tests/kov2062/parity.py"
            "${_keel_public_exe}" check)
set_tests_properties(kova_kov2062_comparison_check PROPERTIES
    ENVIRONMENT "${_keel_library_conformance_env}"
    TIMEOUT 300)

foreach(_opt IN ITEMS 0 2)
    add_test(NAME kova_kov2144_copy_cost_o${_opt}
        COMMAND "${_keel_public_exe}" run --backend=llvm --opt=${_opt}
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2144_copy_cost.kova")
    set_tests_properties(kova_kov2144_copy_cost_o${_opt} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
        PASS_REGULAR_EXPRESSION "snapshot=41 before=42 after=99"
        TIMEOUT 180)
endforeach()

add_test(NAME kova_kov2082_open_access_cli
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2082_open_access.py)
set_tests_properties(kova_kov2082_open_access_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2102_map_set_iteration
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2102_map_set_iteration.py)
set_tests_properties(kova_kov2102_map_set_iteration PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_library_conformance_env};KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

# Resolve rt.obs imports from the source tree in out-of-tree builds.
set_property(TEST kova_rt_obs_event_ledger APPEND PROPERTY ENVIRONMENT
    "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std" "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")

add_test(NAME kova_kov1916_semantic_diff
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover
        -s tests/cli/semantic-diff)
set_tests_properties(kova_kov1916_semantic_diff PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

keel_source_path(_kova_replay_capsule_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/runtime_diag/replay_capsule")
add_test(NAME kova_replay_capsule
    COMMAND "${_keel_public_exe}" test "${_kova_replay_capsule_test}" --opt=0)
set_tests_properties(kova_replay_capsule PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2083_match_parity
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kov2083_match_parity.py)
set_tests_properties(kova_kov2083_match_parity PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)
add_test(NAME kova_kov2103_method_candidates
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/iter-inference-baseline -p test_method_candidates.py)
set_tests_properties(kova_kov2103_method_candidates PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2103_iter_chain
    COMMAND "${Python3_EXECUTABLE}" -B tests/kov2103/test_chain.py)
set_tests_properties(kova_kov2103_iter_chain PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_llvm_stack_lifetimes
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_llvm_stack_lifetimes.py")
set_tests_properties(kova_llvm_stack_lifetimes PROPERTIES TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}")

add_test(NAME kova_llvm_attrs_effects
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_llvm_attrs_effects.py")
set_tests_properties(kova_llvm_attrs_effects PROPERTIES TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}")

add_test(NAME kova_llvm_range_nsw_assume
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_llvm_range_nsw_assume.py")
set_tests_properties(kova_llvm_range_nsw_assume PROPERTIES TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}")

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

# Run each verification suite separately so its local Python helpers cannot
# shadow a different suite's modules during discovery.
function(kova_add_verify_suite name)
    add_test(NAME kova_verify_${name} COMMAND ${ARGN})
    set_tests_properties(kova_verify_${name} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 300 PROCESSORS 2
        LABELS "verify"
        ENVIRONMENT "KOVA_BIN=${_keel_public_alias};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_CGU_JOBS=2;${_keel_native_test_runtime_env}")
    list(APPEND _kova_verify_tests kova_verify_${name})
    set(_kova_verify_tests "${_kova_verify_tests}" PARENT_SCOPE)
endfunction()

foreach(_suite IN ITEMS
    arch1_workspace_toolchain arch2_cfg_abi_cbpir arch3_pure_std_and_fix
    arch3_pure_std_cores_fix dogfood_regressions fv_borrow_pattern fv_pir_cleanup
    fv_std_codecs fv_std_mem_collections fv_tv_backend p0_abi_gate p0_cbpir_types
    p0_eval_once verify_mem_and_dag verify_smt_gaps vt_frame_planner vt_stackless_spawn)
    kova_add_verify_suite(${_suite} "${Python3_EXECUTABLE}" -B -m unittest discover
        -s "tests/verify/${_suite}")
endforeach()
kova_add_verify_suite(fv_sync_bmc "${Python3_EXECUTABLE}" -B -m unittest discover
    -s tests/verify/fv_sync_bmc -t tests/verify)
# Keep test names available to the suite label lists even without a solver.
find_program(KOVA_Z3_EXE z3)
execute_process(COMMAND "${Python3_EXECUTABLE}" -B -c "import z3"
    RESULT_VARIABLE _kova_z3_import ERROR_QUIET)
if(NOT _kova_z3_import EQUAL 0)
    set_tests_properties(kova_verify_fv_borrow_pattern kova_verify_fv_pir_cleanup
        kova_verify_fv_tv_backend kova_verify_fv_sync_bmc PROPERTIES DISABLED TRUE)
endif()
# The Linux and Windows Actions runners install the CLI after restoring CTest.
if(NOT KOVA_Z3_EXE AND NOT (DEFINED ENV{GITHUB_ACTIONS} AND (WIN32 OR CMAKE_SYSTEM_NAME STREQUAL "Linux")))
    set(_kova_missing_z3_cli TRUE)
    set_tests_properties(kova_verify_fv_std_codecs PROPERTIES DISABLED TRUE)
    if(WIN32)
        set_tests_properties(kova_verify_p0_eval_once PROPERTIES DISABLED TRUE)
    endif()
endif()
if(UNIX)
    kova_add_verify_suite(vt_runtime "${Python3_EXECUTABLE}" -B
        tests/verify/vt_runtime/run.py "${CMAKE_CURRENT_BINARY_DIR}")
    foreach(suite IN ITEMS vtn_mail vtn_tpc vtn_policy)
        file(GLOB runner CONFIGURE_DEPENDS "tests/verify/${suite}/run.py")
        if(runner)
            kova_add_verify_suite(${suite} "${Python3_EXECUTABLE}" -B
                "${runner}" "${CMAKE_CURRENT_BINARY_DIR}")
        endif()
    endforeach()
endif()
foreach(_case IN ITEMS
    abi_regressions/callback abi_regressions/vec p0_win64_direct/test_abi
    dogfood_regressions/private_generic/collision dogfood_regressions/private_closure/collision
    dogfood_regressions/vec_abi/diff dogfood_regressions/path_dep/tests/unit/tests/web_test)
    string(REPLACE "/" "_" _name "${_case}")
    kova_add_verify_suite(${_name} "${_keel_public_alias}" test "tests/verify/${_case}.kova")
endforeach()

add_test(NAME kova_std_config_codecs
    COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/075_codec_config/verify.py"
        --kova "${_keel_public_alias}")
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

add_test(NAME kova_cross_manager_transfer_cancel COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_units/mem/cross_manager_transfer_cancel_test.kova"
    --sanitize=mem)
set_tests_properties(kova_cross_manager_transfer_cancel PROPERTIES TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}")

add_test(NAME kova_kov2098_vec_into_iter_o1_sanitize
    COMMAND "${_keel_public_exe}" run
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2098/vec_into_iter_o1_probe.kova" --sanitize=mem)
set_tests_properties(kova_kov2098_vec_into_iter_o1_sanitize PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 300
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}")

add_test(NAME kova_fact_wire_find_item
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/fact_wire_find_item_test.kova")
set_tests_properties(kova_fact_wire_find_item PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov1997_goosedb_numeric_perf
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/goosedb-numeric/test_goosedb_numeric.py)
set_tests_properties(kova_kov1997_goosedb_numeric_perf PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2012_goosedb_view
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/goosedb-view/test_packed.py)
set_tests_properties(kova_kov2012_goosedb_view PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2013_goosedb_scan
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/goosedb-view/test_scan.py)
set_tests_properties(kova_kov2013_goosedb_scan PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2014_ui_cross_generation
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/ui-view/test_cross_generation.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2014_ui_cross_generation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_library_conformance_env}"
    TIMEOUT 450)

add_test(NAME kova_kov2006_agent_parity
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2006_agent_parity.py")
set_tests_properties(kova_kov2006_agent_parity PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov2116_closure_evidence
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/goosedb-numeric/test_fastlanes.py" Evidence)
set_tests_properties(kova_kov2116_closure_evidence PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    LABELS closure_capture
    TIMEOUT 360)

add_test(NAME kova_kov2116_fastlanes
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/goosedb-numeric/test_fastlanes.py" FastLanes)
set_tests_properties(kova_kov2116_fastlanes PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    LABELS closure_capture
    TIMEOUT 360)

foreach(_opt IN ITEMS 0 2)
    add_test(NAME kova_kov2149_copy_snapshot_o${_opt}
        COMMAND "${_keel_public_exe}" run --opt=${_opt}
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2149_copy_snapshot.kova")
    set_tests_properties(kova_kov2149_copy_snapshot_o${_opt} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
        TIMEOUT 180)

    add_test(NAME kova_kov2149_argument_order_llvm_o${_opt}
        COMMAND "${_keel_public_exe}" run --backend=llvm --opt=${_opt}
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2149_argument_order.kova")
    set_tests_properties(kova_kov2149_argument_order_llvm_o${_opt} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
        TIMEOUT 180)
endforeach()
add_test(NAME kova_indirect_mut_slice
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/indirect_mut_slice.py" "${_keel_public_exe}")
set_tests_properties(kova_indirect_mut_slice PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_library_conformance_env}" TIMEOUT 180)

add_test(NAME kova_string_update
    COMMAND "${_keel_public_exe}" run --backend=llvm --coro-mode=stackless --opt=2
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/string_update.kova")
set_tests_properties(kova_string_update PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_library_conformance_env}" TIMEOUT 180)

if(APPLE AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(arm64|aarch64)$")
    add_test(NAME kova_kov2149_argument_order_direct_cbpir
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/kov2149_direct_cbpir.py" "${_keel_public_exe}")
    set_tests_properties(kova_kov2149_argument_order_direct_cbpir PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
        TIMEOUT 180)
endif()

add_test(NAME kova_kov2043_goosedb_batch_index
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/goosedb-numeric/test_kov2043_batch_index.py")
set_tests_properties(kova_kov2043_goosedb_batch_index PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2043_goosedb_batch
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/goosedb-numeric/test_goosedb_batch.py)
set_tests_properties(kova_kov2043_goosedb_batch PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2025_dev_ci_release_matrix
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/dev-ci-release/test_matrix.py)
set_tests_properties(kova_kov2025_dev_ci_release_matrix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2087_pattern_coverage_oracle
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/pattern-coverage-oracle/test_pattern_coverage_oracle.py)
set_tests_properties(kova_kov2087_pattern_coverage_oracle PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2000_lifetime_flow_witness
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2000_lifetime_flow_witness.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2000_lifetime_flow_witness PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov1797_1798_check_generics_test_dx
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1797_1798_check_generics_test_dx.py)
set_tests_properties(kova_kov1797_1798_check_generics_test_dx PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov2148_call_access_cli
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2148_call_access.py")
set_tests_properties(kova_kov2148_call_access_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

foreach(_case IN ITEMS transfer suspend snapshot)
    add_test(NAME kova_kov2092_${_case}
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/kov2092/test_parity.py"
                "${_keel_public_exe}" "${_case}")
    set_tests_properties(kova_kov2092_${_case} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "${_keel_library_conformance_env}"
        TIMEOUT 600)
endforeach()

add_test(NAME kova_kov2148_call_access
    COMMAND "${_keel_public_exe}" run --opt=0
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2148_call_access.kova")
set_tests_properties(kova_kov2148_call_access PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2130_manager_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2130_manager_authorization.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2130_manager_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2130_manager_authorization
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2130_manager_authorization_test.kova")
set_tests_properties(kova_kov2130_manager_authorization PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)
add_test(NAME kova_kov2142_place_replacement_cleanup
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2142_place_replacement_cleanup.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2142_place_replacement_cleanup PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2074_origins
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2074.py Origins)
set_tests_properties(kova_kov2074_origins PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2068_storage
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2068_storage_test.kova")
set_tests_properties(kova_kov2068_storage PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2069_manager_slots
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2069_manager_slots_test.kova")
set_tests_properties(kova_kov2069_manager_slots PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2071_prefix
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2071_prefix_test.kova")
set_tests_properties(kova_kov2071_prefix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2071_zero
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2071_zero_test.kova")
set_tests_properties(kova_kov2071_zero PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2071_batch
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2071_batch_test.kova")
set_tests_properties(kova_kov2071_batch PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

# Exercise the native file and worker callbacks in the linked executable.
add_test(NAME kova_kov2072_page
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2072_page_test.kova")
set_tests_properties(kova_kov2072_page PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_JIT_RUN=0;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2073_once_lock
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/sync/kov2073_once_lock.kova")
set_tests_properties(kova_kov2073_once_lock PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2104_ownership_sanitize
    COMMAND "${_keel_public_exe}" test
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2104/owned/ownership.kova" --sanitize=mem)
set_tests_properties(kova_kov2104_ownership_sanitize PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}")


add_test(NAME kova_kov2109_callable_evaluation
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2109_callable_binding.Evaluation)
set_tests_properties(kova_kov2109_callable_evaluation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 360)

add_test(NAME kova_kov2131_policy_boundary
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2131_policy_boundary.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2131_policy_boundary PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2131_policy_transfer
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/manager_flow/policy_transfer.kova")
set_tests_properties(kova_kov2131_policy_transfer PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

keel_source_path(_keel_task_local_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/task_local_test")
foreach(_opt IN ITEMS 0 3)
    add_test(NAME kova_task_local_O${_opt}
        COMMAND "${_keel_public_exe}" test --opt=${_opt} "${_keel_task_local_test}")
    set_tests_properties(kova_task_local_O${_opt} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "${_keel_library_conformance_env}"
        TIMEOUT 120)
endforeach()

add_test(NAME kova_kov2132_with_boundary
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2132_with_boundary.py "${_keel_public_exe}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2132_with_boundary PROPERTIES
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2132_with_trace
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2132_with_trace.py "${_keel_public_exe}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2132_with_trace PROPERTIES
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

foreach(_bmc_ticket IN ITEMS 1924 1927 1928 1929 1930 1931 1932 1933 1934 1935 1936)
    add_test(NAME kova_kov${_bmc_ticket}_bmc
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests
            -p "test_kov${_bmc_ticket}_bmc*.py")
    set_tests_properties(kova_kov${_bmc_ticket}_bmc PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
        TIMEOUT 300)
    if(_kova_missing_z3_cli AND _bmc_ticket MATCHES "^(1929|193[023456])$")
        set_tests_properties(kova_kov${_bmc_ticket}_bmc PROPERTIES DISABLED TRUE)
    endif()
endforeach()
add_test(NAME kova_kov2110_closure_views
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2110_closure_views.py")
set_tests_properties(kova_kov2110_closure_views PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)
add_test(NAME kova_kov2111_once_runtime
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2111_once_cleanup.Cleanup)
set_tests_properties(kova_kov2111_once_runtime PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CLEANUP_VERIFY=1;${_keel_library_conformance_env}"
    TIMEOUT 600)
add_test(NAME kova_kov2112_closure_worker
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2112_closure_transfer.Worker)
set_tests_properties(kova_kov2112_closure_worker PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)

add_test(NAME kova_kov2113_callable_lifecycle
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2113_callable_erasure.Lifecycle)
set_tests_properties(kova_kov2113_callable_lifecycle PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CLEANUP_VERIFY=1;${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov2114_manager_protocol
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2114_manager.Protocol)
set_tests_properties(kova_kov2114_manager_protocol PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CLEANUP_VERIFY=1;${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov1982_contract_boundary
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov1982_contract_boundary.py")
set_tests_properties(kova_kov1982_contract_boundary PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2001_ownership_verify_boundary
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2001_ownership_verify_boundary.py")
set_tests_properties(kova_kov2001_ownership_verify_boundary PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2005_resource_identity_facts
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2005_resource_identity_facts.py")
set_tests_properties(kova_kov2005_resource_identity_facts PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2120_cross_pkg_readonly_facts
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2120_cross_pkg_readonly_facts.py")
set_tests_properties(kova_kov2120_cross_pkg_readonly_facts PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2121_ordinary_protocol_rules
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2121_ordinary_protocol_rules.py")
set_tests_properties(kova_kov2121_ordinary_protocol_rules PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2123_evidence_separation
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2123_evidence_separation.py")
set_tests_properties(kova_kov2123_evidence_separation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2124_2128_framework_verify
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2124_2128_framework_verify.py")
set_tests_properties(kova_kov2124_2128_framework_verify PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2143_cross_pkg_ownership_invalidation
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2143_cross_pkg_ownership_invalidation.py")
set_tests_properties(kova_kov2143_cross_pkg_ownership_invalidation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_kov1996_drop_quiescence
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov1996_drop_quiescence_test.kova")
set_tests_properties(kova_kov1996_drop_quiescence PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov1999_cross_pkg_projection_summary
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov1999_cross_pkg_projection_summary.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov1999_cross_pkg_projection_summary PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_mega2b_borrow_views_conformance
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2004_2008_2009_2011_borrow_views_test.kova")
set_tests_properties(kova_mega2b_borrow_views_conformance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov2004_2008_borrow_views_cursor
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2004_2008_borrow_views_cursor.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2004_2008_borrow_views_cursor PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov2101_cursor_published
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2101_cursor_published.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2101_cursor_published PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov2002_cleanup_obligations
    COMMAND "${_keel_public_exe}" test --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2002_cleanup_obligations_test.kova")
set_tests_properties(kova_kov2002_cleanup_obligations PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2002_hir_pir_cleanup_obligations
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2002_hir_pir_cleanup_obligations.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2002_hir_pir_cleanup_obligations PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov2009_2011_derived_views_suspend
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2009_2011_derived_views_suspend.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2009_2011_derived_views_suspend PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1"
    TIMEOUT 600)

add_test(NAME kova_kov1910_semantic_diff_caller_impact
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/cli/semantic-diff-caller-impact/test_semantic_diff_caller_impact.py)
set_tests_properties(kova_kov1910_semantic_diff_caller_impact PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2030_obs_business_trace_isolation
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/cli/obs-business-trace-isolation/test_obs_business_trace_isolation.py)
set_tests_properties(kova_kov2030_obs_business_trace_isolation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2038_numeric_trap_obs_degradation
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/cli/numeric-trap-obs-degradation/test_numeric_trap_obs_degradation.py)
set_tests_properties(kova_kov2038_numeric_trap_obs_degradation PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov1907_concurrent_retry_shrink
    COMMAND "${Python3_EXECUTABLE}" -B
        tests/cli/concurrent-retry-shrink/test_concurrent_retry_shrink.py)
set_tests_properties(kova_kov1907_concurrent_retry_shrink PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_kov2010_conditional_borrow_views
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2010_conditional_borrow_views.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov2010_conditional_borrow_views PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 240)

add_test(NAME kova_kov2010_conditional_borrow_views_conformance
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2010_conditional_borrow_views_test.kova")
set_tests_properties(kova_kov2010_conditional_borrow_views_conformance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2041_numeric
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests.cli.test_kov2041_numeric)
set_tests_properties(kova_kov2041_numeric PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)
add_test(NAME kova_derive_expansion_provenance
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2057/provenance.py"
        "${_keel_public_exe}")
set_tests_properties(kova_derive_expansion_provenance PROPERTIES
    TIMEOUT 300 ENVIRONMENT "${_keel_depfile_test_environment}")

add_test(NAME kova_kov2049_text_view_borrow
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov2049_text_view_borrow.py")
set_tests_properties(kova_kov2049_text_view_borrow PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 300)

add_test(NAME kova_verify_z3_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_verify_z3.py)
set_tests_properties(kova_verify_z3_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_verify_v2_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_verify_v2.py)
set_tests_properties(kova_verify_v2_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 240)

add_test(NAME kova_verify_honesty_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_verify_honesty.py)
set_tests_properties(kova_verify_honesty_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_ratchet_e1905_tests
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_ratchet_e1905.py "${_keel_public_exe}" --governance-only)
add_test(NAME kova_kov1691_e5_neg
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v test_kov1691_receipt_closure.TestE5Neg)
add_test(NAME kova_kov1691_consumer_matrix
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v test_kov1691_receipt_closure.TestConsumerMatrix)
set_tests_properties(kova_ratchet_e1905_tests kova_kov1691_e5_neg kova_kov1691_consumer_matrix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli"
    TIMEOUT 300)

add_test(NAME kova_verify_trust_replay_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_verify_trust_replay.py)
set_tests_properties(kova_verify_trust_replay_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 240)

add_test(NAME kova_verify_ghost_erasure_kov1871
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_verify_ghost_erasure_kov1871.py)
set_tests_properties(kova_verify_ghost_erasure_kov1871 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_TEST_LLVM_BIN=${LLVM_TOOLS_BINARY_DIR};${_keel_native_test_runtime_env}"
    TIMEOUT 300)

keel_source_path(_kova_kov1699_snapshot_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/kov_1699_string_snapshot_test")
add_test(NAME kova_kov1699_string_snapshot_conformance COMMAND "${_keel_public_exe}" test --sanitize=mem
    "${_kova_kov1699_snapshot_test}")
set_tests_properties(kova_kov1699_string_snapshot_conformance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov1699_string_snapshot_vs_borrowed_view
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1699_string_snapshot_vs_borrowed_view.py)
set_tests_properties(kova_kov1699_string_snapshot_vs_borrowed_view PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_sim_bounded_conc_cancel_unit COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_units/sim/bounded_conc_cancel_test.kova"
    --sanitize=mem)
set_tests_properties(kova_sim_bounded_conc_cancel_unit PROPERTIES TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}")

add_test(NAME kova_comptime_check_extensions
    COMMAND "${Python3_EXECUTABLE}" -m unittest -v tests.cli.test_comptime_check_extensions
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_comptime_check_extensions PROPERTIES
    TIMEOUT 240
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}")

add_test(NAME kova_btree_ord_migration_unit COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_units/collections/btree_ord_migration_test.kova")
set_tests_properties(kova_btree_ord_migration_unit PROPERTIES TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}")

add_test(NAME kova_btree_ord_migration COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_SOURCE_DIR}/tests/kov2059/btree_ord_negative.py" "${_keel_public_exe}")
set_tests_properties(kova_btree_ord_migration PROPERTIES TIMEOUT 300 ENVIRONMENT "${_keel_library_conformance_env}")

add_test(NAME kova_kov1969_http_deadline_retry
    COMMAND "${_keel_public_exe}" test "${CMAKE_CURRENT_SOURCE_DIR}/tests/http/kov1969_deadline_retry_budget_test.kova" --opt=0)
set_tests_properties(kova_kov1969_http_deadline_retry PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_FRONTEND_CACHE=0;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_noncopy_slice_views
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_noncopy_slice_views.py)
set_tests_properties(kova_noncopy_slice_views PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov2037_std_counts
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2037_std_counts.py)
set_tests_properties(kova_kov2037_std_counts PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2047_utf8_boundaries
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2047_utf8_boundaries.py)
set_tests_properties(kova_kov2047_utf8_boundaries PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2058_eq_hash_collections
    COMMAND "${_keel_public_exe}" test "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_units/collections/kov2058_eq_hash_test.kova")
add_test(NAME kova_kov2058_hash_key_contracts
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2058_hash_key_contracts.py)
set(_kov2058_legacy_compiler "")
if(KEEL_BOOTSTRAP_FROM_SEED AND _keel_bootstrap_needs_key_adapters)
    set(_kov2058_legacy_compiler "${_keel_seed_exe}")
elseif(KOVA_BOOTSTRAP AND _keel_bootstrap_needs_key_adapters)
    set(_kov2058_legacy_compiler "${KOVA_BOOTSTRAP}")
endif()
add_test(NAME kova_kov2058_bootstrap_key_probe
    COMMAND "${CMAKE_COMMAND}" "-DSOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
        "-DCURRENT_COMPILER=${_keel_public_exe}" "-DLEGACY_COMPILER=${_kov2058_legacy_compiler}"
        -P "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/check_bootstrap_key_probe.cmake")
set_tests_properties(kova_kov2058_bootstrap_key_probe PROPERTIES TIMEOUT 75
    ENVIRONMENT "${_keel_library_conformance_env}")
set_tests_properties(kova_kov2058_eq_hash_collections kova_kov2058_hash_key_contracts PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2048_string
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2048_string.py)
set_tests_properties(kova_kov2048_string PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov1971_first_party_pilot
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1971_first_party_pilot.py)
set_tests_properties(kova_kov1971_first_party_pilot PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_uninit_arith_fastmath
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_uninit_arith_fastmath.py)
set_tests_properties(kova_uninit_arith_fastmath PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_share_generics_numeric
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_share_generics.ShareGenerics.test_shared_generic_fp_is_strict)
set_tests_properties(kova_share_generics_numeric PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_fast_dot_measure
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_fast_dot_measure.py)
set_tests_properties(kova_fast_dot_measure PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_prod_profile_to_sim_kov1890
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_prod_profile_to_sim_kov1890.py)
set_tests_properties(kova_prod_profile_to_sim_kov1890 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov1966_channel COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/outcomes/test_kov1966.py")
set_tests_properties(kova_kov1966_channel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov1897_channel COMMAND "${_keel_public_exe}" test tests/conformance/kov1897_channel.kova)
set_tests_properties(kova_kov1897_channel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov1897_outcomes COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/outcomes/test_kov1897.py")

add_test(NAME kova_kov1899_retry COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/outcomes/test_kov1899.py")

add_test(NAME kova_kov1900_budget COMMAND "${_keel_public_exe}" test tests/conformance/kov1900_budget.kova)
set_tests_properties(kova_kov1900_budget PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov1902_cleanup_progress COMMAND "${_keel_public_exe}" test tests/conformance/kov1902_cleanup_progress.kova --sanitize=mem)
set_tests_properties(kova_kov1902_cleanup_progress PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};${_keel_library_conformance_env};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov1917_combined_stress COMMAND "${_keel_public_exe}" test tests/conformance/kov1917_combined_stress.kova --sanitize=mem)
set_tests_properties(kova_kov1917_combined_stress PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};${_keel_library_conformance_env};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov2021_combined_budget COMMAND "${_keel_public_exe}" test tests/conformance/kov2021_combined_budget.kova --sanitize=mem)
set_tests_properties(kova_kov2021_combined_budget PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};${_keel_library_conformance_env};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_rfc0052_progress_and_budgets_cli COMMAND "${Python3_EXECUTABLE}" -B
    -m unittest -v tests/cli/test_rfc0052_progress_and_budgets.py)
set_tests_properties(kova_rfc0052_progress_and_budgets_cli PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov1903_evidence COMMAND "${Python3_EXECUTABLE}" -B
    -m unittest -v tests/cli/test_kov1903_evidence.py)
set_tests_properties(kova_kov1903_evidence PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 240)

add_test(NAME kova_kov1906_verify_obs_conflict COMMAND "${Python3_EXECUTABLE}" -B
    -m unittest -v tests/cli/test_kov1906_verify_obs_conflict.py)
set_tests_properties(kova_kov1906_verify_obs_conflict PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_p1_65_samples
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_joint_acceptance.py" -v Samples)
set_tests_properties(kova_p1_65_samples PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};${_keel_native_test_runtime_env}"
    TIMEOUT 300)

add_test(NAME kova_p1_66_joint_acceptance
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_joint_acceptance.py" -v Joint)
set_tests_properties(kova_p1_66_joint_acceptance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_ACCEPTANCE_DELTA=${CMAKE_CURRENT_BINARY_DIR}/p1_66_delta.json"
    TIMEOUT 300)

foreach(_pack2_suite IN ITEMS
    default_uninit
    numeric_signoff
    openness_patterns
    text_signoff
    traits_collections)
    add_test(NAME kova_pack2_${_pack2_suite}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v
            tests/cli/test_pack2_${_pack2_suite}.py)
    set_tests_properties(kova_pack2_${_pack2_suite} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli"
        TIMEOUT 300)
endforeach()

add_test(NAME kova_herd7_m1_inventory
    COMMAND "${Python3_EXECUTABLE}" -B tools/baselines/herd7-aarch64/matrix.py)
set_tests_properties(kova_herd7_m1_inventory PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 240)

add_test(NAME kova_shared_evidence_interop_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_shared_evidence_interop.py)
set_tests_properties(kova_shared_evidence_interop_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env}"
    TIMEOUT 240)
foreach(_obs_unit IN ITEMS
    obs_causal_identity_test
    obs_control_plane_test
    obs_event_ring_test
    obs_watch_capture_test
    obs_why_diff_evidence_test)
    keel_source_path(_obs_unit_src "${CMAKE_CURRENT_SOURCE_DIR}/tests/std_units/obs/${_obs_unit}")
    add_test(NAME kova_${_obs_unit} COMMAND "${_keel_public_exe}" test
        "${_obs_unit_src}" --sanitize=mem)
    set_tests_properties(kova_${_obs_unit} PROPERTIES TIMEOUT 120
        ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}")
endforeach()

add_test(NAME kova_obs_why_diff_cli_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kova_obs_why_diff.py)
set_tests_properties(kova_obs_why_diff_cli_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_obs_cost_comparison_harness
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kova_obs_cost_comparison.py" -v)
set_tests_properties(kova_obs_cost_comparison_harness PROPERTIES TIMEOUT 300
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}")

add_test(NAME kova_kov1978_nested_invariant_coverage COMMAND "${Python3_EXECUTABLE}" -B
    -m unittest -v tests/cli/test_kov1978_nested_invariant_coverage.py)
set_tests_properties(kova_kov1978_nested_invariant_coverage PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

# Giant-P1-Pack3: five cohesive CLI suites covering KOV-2094..KOV-2150.
foreach(_pack3_suite IN ITEMS positional iteration closures manager mvs)
    add_test(NAME kova_p1_pack3_${_pack3_suite}_test
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_pack3_${_pack3_suite}.py)
    set_tests_properties(kova_p1_pack3_${_pack3_suite}_test PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_FRONTEND_CACHE=1"
        TIMEOUT 20)
endforeach()
