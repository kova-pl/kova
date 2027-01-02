# Self-hosted Proof-Carrying Optimization (PCO) dogfooding & formal-verification
# attestation gate.
#
# Architecture (aligned with FV-053 native PCO):
#   1. `cmake/verified_facts/compiler_v2_verify_cores.facts.json` is a cross-OS,
#      target-agnostic formal-verification attestation manifest binding all 8
#      `compiler/v2/verify_cores/*.kova` kernels (753/753 Z3-proved goals) via
#      exact per-file SHA-256 and tamper-evident `bundle_digest`.
#   2. When active and NOT cold-seed (`KEEL_BOOTSTRAP_FROM_SEED=ON`), building
#      `kova` automatically runs `kova_self_pco_verify_facts` (fast offline
#      source-SHA-256 proof attestation gate; zero Z3 latency on every build,
#      preserving 100% Stage-2 == Stage-3 determinism).
#   3. Real native PCO check elision & optimization-evidence verification runs
#      via `--use-verified-facts=live` (NEVER the deprecated ignored JSON sidecar
#      flag!) on `kova_self_pco_build` + `kova_self_pco_evidence`, cryptographically
#      verifying `${_pco_bin}.kova.opt-evidence.json` (BLAKE3 `artifact_digest` +
#      `manifest_digest`).
#   4. Cold-seed (`KEEL_BOOTSTRAP_FROM_SEED=ON`) and Stage-0 (`KOVA_BOOTSTRAP`)
#      bootstrap edges NEVER receive PCO flags (`KOVA_SELF_PCO_STAGE0_FLAGS=""`).
include_guard(GLOBAL)

set(KOVA_SELF_USE_VERIFIED_FACTS "AUTO" CACHE STRING
    "Enable self-hosted formal verification attestation & live PCO dogfooding (AUTO|ON|OFF)")
set_property(CACHE KOVA_SELF_USE_VERIFIED_FACTS PROPERTY STRINGS AUTO ON OFF)

set(KOVA_SELF_OBS_CHECK_MODE "off" CACHE STRING
    "Optional OBS check mode target for live self-PCO (off|canary|elide|checked|shadow); off preserves .kova.opt-evidence.json")
set_property(CACHE KOVA_SELF_OBS_CHECK_MODE PROPERTY STRINGS off canary elide checked shadow)

option(KOVA_SELF_PCO_STRICT
    "Fail CMake configure if KOVA_SELF_VERIFIED_FACTS_FILE is missing or stale even in AUTO mode"
    OFF)

option(KOVA_SELF_PCO_LIVE
    "Opt in to running live --use-verified-facts=live self-PCO build verification"
    OFF)

if(NOT DEFINED KOVA_SELF_PCO_SOURCE_ROOT OR "${KOVA_SELF_PCO_SOURCE_ROOT}" STREQUAL "")
    get_filename_component(_kova_self_pco_default_root "${CMAKE_CURRENT_LIST_DIR}/.." ABSOLUTE)
    set(KOVA_SELF_PCO_SOURCE_ROOT "${_kova_self_pco_default_root}")
endif()

set(KOVA_SELF_VERIFIED_FACTS_FILE
    "${KOVA_SELF_PCO_SOURCE_ROOT}/cmake/verified_facts/compiler_v2_verify_cores.facts.json"
    CACHE FILEPATH
    "Canonical cross-OS source-hash-bound kova.verify.facts.v1 attestation manifest for compiler/v2/verify_cores")

set(KOVA_SELF_PCO_CORES_DIR
    "${KOVA_SELF_PCO_SOURCE_ROOT}/compiler/v2/verify_cores"
    CACHE PATH
    "Directory of Z3-verified pure compiler kernels bound to KOVA_SELF_VERIFIED_FACTS_FILE")

function(kova_self_pco_resolve)
    string(TOUPPER "${KOVA_SELF_USE_VERIFIED_FACTS}" _mode)
    if(NOT _mode MATCHES "^(AUTO|ON|OFF)$")
        message(FATAL_ERROR
            "Invalid KOVA_SELF_USE_VERIFIED_FACTS='${KOVA_SELF_USE_VERIFIED_FACTS}'; expected AUTO, ON, or OFF")
    endif()

    string(TOLOWER "${KOVA_SELF_OBS_CHECK_MODE}" _obs_mode)
    if(NOT _obs_mode MATCHES "^(off|canary|elide|checked|shadow)$")
        message(FATAL_ERROR
            "Invalid KOVA_SELF_OBS_CHECK_MODE='${KOVA_SELF_OBS_CHECK_MODE}'; expected off, canary, elide, checked, or shadow")
    endif()

    # Stage-0 / cold-seed bootstrap edges MUST NEVER receive PCO flags.
    set(KOVA_SELF_PCO_STAGE0_FLAGS "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_ACTIVE OFF PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_VERIFIED OFF PARENT_SCOPE)
    set(KOVA_SELF_PCO_BUILD_FLAGS "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_OBS_FLAGS "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_REASON "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_SOURCE_SHA256 "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_COUNT "0" PARENT_SCOPE)
    set(KOVA_SELF_PCO_GOALS_PROVED "0" PARENT_SCOPE)
    set(KOVA_SELF_PCO_PYTHON "" PARENT_SCOPE)

    set(_cold_seed OFF)
    if(DEFINED KEEL_BOOTSTRAP_FROM_SEED AND KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
        set(_cold_seed ON)
    endif()
    set(_stage0_guard OFF)
    if(_cold_seed OR (DEFINED KOVA_BOOTSTRAP AND NOT "${KOVA_BOOTSTRAP}" STREQUAL ""))
        set(_stage0_guard ON)
    endif()
    set(KOVA_SELF_PCO_COLD_SEED "${_cold_seed}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_STAGE0_GUARD "${_stage0_guard}" PARENT_SCOPE)

    set(_python "")
    if(DEFINED Python3_EXECUTABLE AND NOT "${Python3_EXECUTABLE}" STREQUAL "")
        set(_python "${Python3_EXECUTABLE}")
    else()
        find_program(_python NAMES python3 python)
    endif()
    if(_python)
        set(KOVA_SELF_PCO_PYTHON "${_python}" PARENT_SCOPE)
    endif()

    if(_mode STREQUAL "OFF")
        set(KOVA_SELF_PCO_REASON "disabled" PARENT_SCOPE)
        return()
    endif()

    if(DEFINED _keel_compiler_only AND _keel_compiler_only)
        set(KOVA_SELF_PCO_REASON "compiler_only_skipped" PARENT_SCOPE)
        return()
    endif()

    if(DEFINED CMAKE_CROSSCOMPILING AND CMAKE_CROSSCOMPILING)
        set(KOVA_SELF_PCO_REASON "crosscompiling_skipped" PARENT_SCOPE)
        return()
    endif()

    set(_gen_script "${KOVA_SELF_PCO_SOURCE_ROOT}/scripts/gen_compiler_verified_facts.py")
    if(NOT EXISTS "${_gen_script}")
        if(_mode STREQUAL "ON" OR KOVA_SELF_PCO_STRICT)
            message(FATAL_ERROR "Missing self-PCO verifier script: ${_gen_script}")
        endif()
        message(WARNING "KOVA_SELF_USE_VERIFIED_FACTS=AUTO: missing ${_gen_script}; disabling self-PCO")
        set(KOVA_SELF_PCO_REASON "missing_verifier_script" PARENT_SCOPE)
        return()
    endif()

    if(NOT _python)
        if(_mode STREQUAL "ON" OR KOVA_SELF_PCO_STRICT)
            message(FATAL_ERROR "Python3 is required to verify KOVA_SELF_VERIFIED_FACTS_FILE")
        endif()
        message(WARNING "KOVA_SELF_USE_VERIFIED_FACTS=AUTO: Python3 not found; disabling self-PCO")
        set(KOVA_SELF_PCO_REASON "missing_python" PARENT_SCOPE)
        return()
    endif()

    file(GLOB _core_files "${KOVA_SELF_PCO_CORES_DIR}/*.kova")
    list(SORT _core_files)
    if(NOT CMAKE_SCRIPT_MODE_FILE)
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
            "${_gen_script}" "${KOVA_SELF_VERIFIED_FACTS_FILE}" ${_core_files})
    endif()

    execute_process(
        COMMAND "${_python}" -B "${_gen_script}"
            --root "${KOVA_SELF_PCO_SOURCE_ROOT}"
            --cores-dir "${KOVA_SELF_PCO_CORES_DIR}"
            --verify "${KOVA_SELF_VERIFIED_FACTS_FILE}"
            --json
        RESULT_VARIABLE _verify_rc
        OUTPUT_VARIABLE _verify_out
        ERROR_VARIABLE _verify_err
        OUTPUT_STRIP_TRAILING_WHITESPACE
        ERROR_STRIP_TRAILING_WHITESPACE)

    if(NOT _verify_rc EQUAL 0)
        set(_detail "${_verify_out}")
        if("${_detail}" STREQUAL "")
            set(_detail "${_verify_err}")
        endif()
        if(_mode STREQUAL "ON" OR KOVA_SELF_PCO_STRICT)
            message(FATAL_ERROR
                "KOVA_SELF_USE_VERIFIED_FACTS=${_mode} (strict=${KOVA_SELF_PCO_STRICT}): "
                "verified facts attestation failed fail-closed validation (${KOVA_SELF_VERIFIED_FACTS_FILE}): ${_detail}")
        endif()
        message(WARNING
            "KOVA_SELF_USE_VERIFIED_FACTS=AUTO: disabling self-hosted PCO because "
            "${KOVA_SELF_VERIFIED_FACTS_FILE} failed validation (source drift or missing manifest). "
            "Regenerate with: python3 scripts/gen_compiler_verified_facts.py")
        set(KOVA_SELF_PCO_REASON "stale_or_invalid_facts" PARENT_SCOPE)
        return()
    endif()

    set(_src_sha "")
    set(_facts_cnt "0")
    set(_goals_proved "0")
    set(_goals_total "0")
    if(NOT "${_verify_out}" STREQUAL "")
        string(JSON _src_sha ERROR_VARIABLE _jerr1 GET "${_verify_out}" source_root_sha256)
        string(JSON _facts_cnt ERROR_VARIABLE _jerr2 GET "${_verify_out}" pco_facts)
        string(JSON _goals_proved ERROR_VARIABLE _jerr3 GET "${_verify_out}" goals_proved_total)
        string(JSON _goals_total ERROR_VARIABLE _jerr4 GET "${_verify_out}" goals_total)
    endif()

    # Use live native FV-053 PCO (never deprecated --use-verified-facts=<path.json>)
    # and keep --obs-check-mode separate so kova_self_pco_build always emits
    # cryptographically bound .kova.opt-evidence.json.
    set(_flags "--use-verified-facts=live")
    set(_obs_flags "")
    if(NOT _obs_mode STREQUAL "off")
        set(_obs_flags "--obs-check-mode=${_obs_mode}")
    endif()

    set(KOVA_SELF_PCO_ACTIVE ON PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_VERIFIED ON PARENT_SCOPE)
    set(KOVA_SELF_PCO_BUILD_FLAGS "${_flags}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_OBS_FLAGS "${_obs_flags}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_REASON "verified" PARENT_SCOPE)
    set(KOVA_SELF_PCO_SOURCE_SHA256 "${_src_sha}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_COUNT "${_facts_cnt}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_GOALS_PROVED "${_goals_proved}" PARENT_SCOPE)

    set(_sha_short "unknown")
    string(LENGTH "${_src_sha}" _sha_len)
    if(NOT _jerr1 AND _sha_len GREATER_EQUAL 12)
        string(SUBSTRING "${_src_sha}" 0 12 _sha_short)
    endif()
    message(STATUS
        "Kova self-hosted PCO enabled (mode=${_mode}, obs_check_mode=${_obs_mode}, "
        "cold_seed=${_cold_seed}, stage0_guard=${_stage0_guard}, live=${KOVA_SELF_PCO_LIVE}, "
        "facts=${_facts_cnt}, goals=${_goals_proved}/${_goals_total}, source_sha256=${_sha_short})")
endfunction()

function(kova_self_pco_register_targets)
    if(CMAKE_SCRIPT_MODE_FILE)
        return()
    endif()
    if(NOT TARGET kova OR (DEFINED _keel_compiler_only AND _keel_compiler_only) OR CMAKE_CROSSCOMPILING)
        return()
    endif()

    set(_python "${KOVA_SELF_PCO_PYTHON}")
    if("${_python}" STREQUAL "" AND DEFINED Python3_EXECUTABLE)
        set(_python "${Python3_EXECUTABLE}")
    endif()
    if("${_python}" STREQUAL "")
        return()
    endif()

    set(_gen_script "${KOVA_SELF_PCO_SOURCE_ROOT}/scripts/gen_compiler_verified_facts.py")
    set(_pco_dir "${CMAKE_CURRENT_BINARY_DIR}/self-pco")
    set(_verify_stamp "${_pco_dir}/facts_verified.stamp")
    file(GLOB _core_files CONFIGURE_DEPENDS "${KOVA_SELF_PCO_CORES_DIR}/*.kova")
    list(SORT _core_files)

    set(_tool_compiler "${_keel_public_alias}")
    set(_tool_dep kova)
    if(DEFINED KEEL_PREBUILT_STAGE1_COMPILER AND NOT "${KEEL_PREBUILT_STAGE1_COMPILER}" STREQUAL "")
        set(_tool_compiler "${KEEL_PREBUILT_STAGE1_COMPILER}")
        set(_tool_dep "${_tool_compiler}")
    endif()

    add_custom_target(kova_self_pco_regen_facts
        COMMAND "${_python}" -B "${_gen_script}"
            --root "${KOVA_SELF_PCO_SOURCE_ROOT}"
            --cores-dir "${KOVA_SELF_PCO_CORES_DIR}"
            --kova "${_tool_compiler}"
            --out "${KOVA_SELF_VERIFIED_FACTS_FILE}"
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Regenerating verified PCO attestation manifest for compiler/v2/verify_cores"
        VERBATIM)
    if(TARGET kova AND NOT (DEFINED KEEL_PREBUILT_STAGE1_COMPILER AND NOT "${KEEL_PREBUILT_STAGE1_COMPILER}" STREQUAL ""))
        add_dependencies(kova_self_pco_regen_facts kova)
    endif()

    # Always register the CTest dogfood gate when not explicitly OFF so AUTO
    # degradation on stale sources is never silently hidden from ctest.
    string(TOUPPER "${KOVA_SELF_USE_VERIFIED_FACTS}" _mode_uc)
    if(NOT _mode_uc STREQUAL "OFF" AND COMMAND add_test
       AND EXISTS "${KOVA_SELF_PCO_SOURCE_ROOT}/tests/tooling/test_v5_self_pco_dogfood.py")
        add_test(NAME kova_v5_self_pco_dogfood
            COMMAND "${CMAKE_COMMAND}" -E env
                "KOVA_BIN=${_tool_compiler}"
                "KOVA_SOURCE_ROOT=${KOVA_SELF_PCO_SOURCE_ROOT}"
                "KOVA_STD_DIR=${KOVA_SELF_PCO_SOURCE_ROOT}/std"
                "CMAKE_COMMAND=${CMAKE_COMMAND}"
                "${_python}" -B -m unittest -v
                "${KOVA_SELF_PCO_SOURCE_ROOT}/tests/tooling/test_v5_self_pco_dogfood.py")
        set_tests_properties(kova_v5_self_pco_dogfood PROPERTIES
            TIMEOUT 300
            LABELS "verify;pco;tooling")
    endif()

    if(NOT KOVA_SELF_PCO_ACTIVE)
        return()
    endif()

    add_custom_command(
        OUTPUT "${_verify_stamp}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_pco_dir}"
        COMMAND "${_python}" -B "${_gen_script}"
            --root "${KOVA_SELF_PCO_SOURCE_ROOT}"
            --cores-dir "${KOVA_SELF_PCO_CORES_DIR}"
            --verify "${KOVA_SELF_VERIFIED_FACTS_FILE}"
        COMMAND "${CMAKE_COMMAND}" -E touch "${_verify_stamp}"
        DEPENDS "${_gen_script}" "${KOVA_SELF_VERIFIED_FACTS_FILE}" ${_core_files}
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Verifying compiler_v2_verify_cores proof attestation SHA-256 binding"
        VERBATIM)
    add_custom_target(kova_self_pco_verify_facts DEPENDS "${_verify_stamp}")

    # Hook the fast offline source-bound proof-attestation check onto real `kova`
    # builds (skipped during cold-seed bootstrap to keep Stage-0 untouched).
    if(NOT KOVA_SELF_PCO_COLD_SEED)
        add_dependencies(kova kova_self_pco_verify_facts)
    endif()

    set(_pco_bin "${_pco_dir}/kova-pco${CMAKE_EXECUTABLE_SUFFIX}")
    set(_pco_evidence "${_pco_bin}.kova.opt-evidence.json")
    set(_pco_build_env ${_keel_stage1_bootstrap_env} ${_kova_public_env}
        "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KOVA_NO_CACHE=1")
    set(_pco_work_dir "${_kova_query_root}")
    if("${_pco_work_dir}" STREQUAL "")
        set(_pco_work_dir "${CMAKE_CURRENT_SOURCE_DIR}")
    endif()
    set(_pco_entry "${_keel_stage1_entry}")
    if("${_pco_entry}" STREQUAL "")
        set(_pco_entry "compiler/kova_s1.kova")
    endif()

    set(_pco_common_deps
        "${_verify_stamp}"
        "${KOVA_SELF_VERIFIED_FACTS_FILE}"
        ${_tool_dep}
        "${_keel_backend_rsp}"
        ${_keel_bootstrap_source_deps}
        ${_kova_public_deps}
        ${_kova_query_outputs}
        ${_keel_stage1_dll}
        ${_keel_public_dll})
    if(TARGET keel_stage1_backend)
        list(APPEND _pco_common_deps keel_stage1_backend)
    endif()
    if(TARGET kova_llvm_bridge_shared)
        list(APPEND _pco_common_deps kova_llvm_bridge_shared)
    endif()

    # Real FV-053 live PCO self-build: uses --use-verified-facts=live without
    # --obs-check-mode so ${_pco_bin}.kova.opt-evidence.json is always emitted.
    add_custom_command(
        OUTPUT "${_pco_bin}" "${_pco_evidence}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_pco_dir}"
        COMMAND ${_pco_build_env} "${_tool_compiler}" build "${_pco_entry}"
            --self-link --release ${KOVA_SELF_PCO_BUILD_FLAGS} --prove-stats
            -o "${_pco_bin}"
        DEPENDS ${_pco_common_deps}
        WORKING_DIRECTORY "${_pco_work_dir}"
        JOB_POOL keel_stage1_compile
        COMMENT "Building self-hosted kova with live FV-053 PCO (--use-verified-facts=live)"
        VERBATIM)
    add_custom_target(kova_self_pco_build DEPENDS "${_pco_bin}" "${_pco_evidence}")
    add_dependencies(kova_self_pco_build kova_self_pco_verify_facts)
    if(TARGET kova AND NOT (DEFINED KEEL_PREBUILT_STAGE1_COMPILER AND NOT "${KEEL_PREBUILT_STAGE1_COMPILER}" STREQUAL ""))
        add_dependencies(kova_self_pco_build kova)
    endif()

    # ALWAYS cryptographically verify ${_pco_bin}.kova.opt-evidence.json itself
    # against ${_pco_bin} (BLAKE3 artifact_digest + manifest_digest).
    set(_evidence_stamp "${_pco_dir}/optimization_evidence_verified.stamp")
    add_custom_command(
        OUTPUT "${_evidence_stamp}"
        COMMAND "${_python}" -B "${_gen_script}"
            --verify-evidence "${_pco_evidence}"
            --binary "${_pco_bin}"
        COMMAND "${CMAKE_COMMAND}" -E touch "${_evidence_stamp}"
        DEPENDS "${_pco_bin}" "${_pco_evidence}" "${_gen_script}"
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Verifying kova-pco kova.optimization-evidence.v1 manifest and BLAKE3 digests"
        VERBATIM)
    if(KOVA_SELF_PCO_LIVE AND NOT KOVA_SELF_PCO_COLD_SEED)
        add_custom_target(kova_self_pco_evidence ALL DEPENDS "${_evidence_stamp}")
    else()
        add_custom_target(kova_self_pco_evidence DEPENDS "${_evidence_stamp}")
    endif()
    add_dependencies(kova_self_pco_evidence kova_self_pco_build)

    # Optional OBS check mode (canary|elide|checked|shadow) build target when requested,
    # kept separate from kova_self_pco_build so it never suppresses .kova.opt-evidence.json.
    if(NOT "${KOVA_SELF_PCO_OBS_FLAGS}" STREQUAL "")
        string(TOLOWER "${KOVA_SELF_OBS_CHECK_MODE}" _obs_mode_lc)
        set(_pco_obs_bin "${_pco_dir}/kova-pco-${_obs_mode_lc}${CMAKE_EXECUTABLE_SUFFIX}")
        add_custom_command(
            OUTPUT "${_pco_obs_bin}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${_pco_dir}"
            COMMAND ${_pco_build_env} "${_tool_compiler}" build "${_pco_entry}"
                --self-link --release ${KOVA_SELF_PCO_BUILD_FLAGS} ${KOVA_SELF_PCO_OBS_FLAGS} --prove-stats
                -o "${_pco_obs_bin}"
            DEPENDS ${_pco_common_deps}
            WORKING_DIRECTORY "${_pco_work_dir}"
            JOB_POOL keel_stage1_compile
            COMMENT "Building self-hosted kova with live PCO + --obs-check-mode=${_obs_mode_lc}"
            VERBATIM)
        add_custom_target(kova_self_pco_obs_build DEPENDS "${_pco_obs_bin}")
        add_dependencies(kova_self_pco_obs_build kova_self_pco_verify_facts)
        if(TARGET kova AND NOT (DEFINED KEEL_PREBUILT_STAGE1_COMPILER AND NOT "${KEEL_PREBUILT_STAGE1_COMPILER}" STREQUAL ""))
            add_dependencies(kova_self_pco_obs_build kova)
        endif()
    endif()
endfunction()

if(CMAKE_SCRIPT_MODE_FILE)
    kova_self_pco_resolve()
endif()
