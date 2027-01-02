# Self-hosted Proof-Carrying Optimization (PCO) dogfooding & verified-facts gate.
#
# Wires Kova's Z3-verified `compiler/v2/verify_cores/*.kova` facts bundle
# (`kova.verify.facts.v1`) into self-hosted compiler builds with fail-closed
# source SHA-256 verification and cold-seed / Stage-0 bootstrap safety guards.
#
# Safety guarantees:
#   1. When KOVA_SELF_USE_VERIFIED_FACTS=OFF, this module is a complete no-op.
#   2. Cold-seed (KEEL_BOOTSTRAP_FROM_SEED=ON) and Stage-0 (KOVA_BOOTSTRAP)
#      edges NEVER receive --use-verified-facts or --obs-check-mode flags
#      (KOVA_SELF_PCO_STAGE0_FLAGS is unconditionally empty).
#   3. Canonical sorted JSON with repo-relative POSIX paths preserves
#      Stage-2 == Stage-3 determinism across build trees and hosts.
include_guard(GLOBAL)

set(KOVA_SELF_USE_VERIFIED_FACTS "AUTO" CACHE STRING
    "Feed verified compiler_v2_verify_cores PCO facts into self-hosted builds (AUTO|ON|OFF)")
set_property(CACHE KOVA_SELF_USE_VERIFIED_FACTS PROPERTY STRINGS AUTO ON OFF)

set(KOVA_SELF_OBS_CHECK_MODE "canary" CACHE STRING
    "OBS check mode for self-hosted PCO builds (canary|elide|checked|shadow|off)")
set_property(CACHE KOVA_SELF_OBS_CHECK_MODE PROPERTY STRINGS canary elide checked shadow off)

option(KOVA_SELF_PCO_STRICT
    "Fail CMake configure if KOVA_SELF_VERIFIED_FACTS_FILE is missing or stale even in AUTO mode"
    OFF)

if(NOT DEFINED KOVA_SELF_PCO_SOURCE_ROOT OR "${KOVA_SELF_PCO_SOURCE_ROOT}" STREQUAL "")
    get_filename_component(_kova_self_pco_default_root "${CMAKE_CURRENT_LIST_DIR}/.." ABSOLUTE)
    set(KOVA_SELF_PCO_SOURCE_ROOT "${_kova_self_pco_default_root}")
endif()

set(KOVA_SELF_VERIFIED_FACTS_FILE
    "${KOVA_SELF_PCO_SOURCE_ROOT}/cmake/verified_facts/compiler_v2_verify_cores.facts.json"
    CACHE FILEPATH
    "Canonical source-hash-bound kova.verify.facts.v1 bundle for compiler/v2/verify_cores")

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
    if(NOT _obs_mode MATCHES "^(canary|elide|checked|shadow|off)$")
        message(FATAL_ERROR
            "Invalid KOVA_SELF_OBS_CHECK_MODE='${KOVA_SELF_OBS_CHECK_MODE}'; expected canary, elide, checked, shadow, or off")
    endif()

    # Stage-0 / cold-seed bootstrap edges MUST NEVER receive PCO flags.
    set(KOVA_SELF_PCO_STAGE0_FLAGS "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_ACTIVE OFF PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_VERIFIED OFF PARENT_SCOPE)
    set(KOVA_SELF_PCO_BUILD_FLAGS "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_REASON "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_SOURCE_SHA256 "" PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_COUNT "0" PARENT_SCOPE)
    set(KOVA_SELF_PCO_GOALS_PROVED "0" PARENT_SCOPE)

    set(_stage0_guard OFF)
    if((DEFINED KEEL_BOOTSTRAP_FROM_SEED AND KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_PREBUILT_STAGE1_COMPILER) OR
       (DEFINED KOVA_BOOTSTRAP AND NOT "${KOVA_BOOTSTRAP}" STREQUAL ""))
        set(_stage0_guard ON)
    endif()
    set(KOVA_SELF_PCO_STAGE0_GUARD "${_stage0_guard}" PARENT_SCOPE)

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

    set(_python "")
    if(DEFINED Python3_EXECUTABLE AND NOT "${Python3_EXECUTABLE}" STREQUAL "")
        set(_python "${Python3_EXECUTABLE}")
    else()
        find_program(_python NAMES python3 python)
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
                "verified facts bundle failed fail-closed validation (${KOVA_SELF_VERIFIED_FACTS_FILE}): ${_detail}")
        endif()
        message(WARNING
            "KOVA_SELF_USE_VERIFIED_FACTS=AUTO: disabling self-hosted PCO because "
            "${KOVA_SELF_VERIFIED_FACTS_FILE} failed validation (source drift or missing bundle). "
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

    set(_flags "--use-verified-facts=${KOVA_SELF_VERIFIED_FACTS_FILE}")
    if(NOT _obs_mode STREQUAL "off")
        list(APPEND _flags "--obs-check-mode=${_obs_mode}")
    endif()

    set(KOVA_SELF_PCO_ACTIVE ON PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_VERIFIED ON PARENT_SCOPE)
    set(KOVA_SELF_PCO_BUILD_FLAGS "${_flags}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_REASON "verified" PARENT_SCOPE)
    set(KOVA_SELF_PCO_SOURCE_SHA256 "${_src_sha}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_FACTS_COUNT "${_facts_cnt}" PARENT_SCOPE)
    set(KOVA_SELF_PCO_GOALS_PROVED "${_goals_proved}" PARENT_SCOPE)

    string(SUBSTRING "${_src_sha}" 0 12 _sha_short)
    message(STATUS
        "Kova self-hosted PCO enabled (mode=${_mode}, obs_check_mode=${_obs_mode}, "
        "stage0_guard=${_stage0_guard}, facts=${_facts_cnt}, goals=${_goals_proved}/${_goals_total}, "
        "source_sha256=${_sha_short})")
endfunction()

function(kova_self_pco_register_targets)
    if(CMAKE_SCRIPT_MODE_FILE)
        return()
    endif()
    if(NOT TARGET kova OR (DEFINED _keel_compiler_only AND _keel_compiler_only) OR CMAKE_CROSSCOMPILING)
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
        COMMAND "${Python3_EXECUTABLE}" -B "${_gen_script}"
            --root "${KOVA_SELF_PCO_SOURCE_ROOT}"
            --cores-dir "${KOVA_SELF_PCO_CORES_DIR}"
            --kova "${_tool_compiler}"
            --out "${KOVA_SELF_VERIFIED_FACTS_FILE}"
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Regenerating verified PCO facts bundle for compiler/v2/verify_cores"
        VERBATIM)
    add_dependencies(kova_self_pco_regen_facts ${_tool_dep})

    if(NOT KOVA_SELF_PCO_ACTIVE)
        return()
    endif()

    add_custom_command(
        OUTPUT "${_verify_stamp}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_pco_dir}"
        COMMAND "${Python3_EXECUTABLE}" -B "${_gen_script}"
            --root "${KOVA_SELF_PCO_SOURCE_ROOT}"
            --cores-dir "${KOVA_SELF_PCO_CORES_DIR}"
            --verify "${KOVA_SELF_VERIFIED_FACTS_FILE}"
        COMMAND "${CMAKE_COMMAND}" -E touch "${_verify_stamp}"
        DEPENDS "${_gen_script}" "${KOVA_SELF_VERIFIED_FACTS_FILE}" ${_core_files}
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Verifying compiler_v2_verify_cores PCO facts bundle SHA-256 binding"
        VERBATIM)
    add_custom_target(kova_self_pco_verify_facts DEPENDS "${_verify_stamp}")

    set(_pco_bin "${_pco_dir}/kova-pco${CMAKE_EXECUTABLE_SUFFIX}")
    set(_pco_log "${_pco_dir}/kova-pco-build.log")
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

    add_custom_command(
        OUTPUT "${_pco_bin}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_pco_dir}"
        COMMAND ${_pco_build_env} "${_tool_compiler}" build "${_pco_entry}"
            --self-link --release ${KOVA_SELF_PCO_BUILD_FLAGS} --prove-stats
            -o "${_pco_bin}"
        DEPENDS "${_verify_stamp}" "${KOVA_SELF_VERIFIED_FACTS_FILE}"
            ${_tool_dep} ${_keel_stage1_sources}
        WORKING_DIRECTORY "${_pco_work_dir}"
        JOB_POOL keel_stage1_compile
        COMMENT "Building self-hosted kova with verified PCO facts (${KOVA_SELF_OBS_CHECK_MODE})"
        VERBATIM)
    add_custom_target(kova_self_pco_build DEPENDS "${_pco_bin}")
    add_dependencies(kova_self_pco_build kova_self_pco_verify_facts ${_tool_dep})

    # Verify optimization_evidence sidecar emitted during self-hosted build.
    string(TOLOWER "${KOVA_SELF_OBS_CHECK_MODE}" _obs_mode_lc)
    set(_evidence_stamp "${_pco_dir}/optimization_evidence_verified.stamp")
    if(_obs_mode_lc STREQUAL "off")
        set(_evidence_target_bin "${_pco_bin}")
        set(_evidence_file "${_pco_bin}.kova.opt-evidence.json")
        set(_evidence_dep "${_pco_bin}")
    else()
        set(_evidence_target_bin "${_keel_public_exe}")
        set(_evidence_file "${_keel_public_exe}.kova.opt-evidence.json")
        set(_evidence_dep "${_pco_bin}" "${_keel_public_exe}")
    endif()
    add_custom_command(
        OUTPUT "${_evidence_stamp}"
        COMMAND "${Python3_EXECUTABLE}" -B "${_gen_script}"
            --verify-evidence "${_evidence_file}"
            --binary "${_evidence_target_bin}"
        COMMAND "${CMAKE_COMMAND}" -E touch "${_evidence_stamp}"
        DEPENDS ${_evidence_dep} "${_gen_script}"
        WORKING_DIRECTORY "${KOVA_SELF_PCO_SOURCE_ROOT}"
        COMMENT "Verifying self-hosted kova.optimization-evidence.v1 manifest"
        VERBATIM)
    add_custom_target(kova_self_pco_evidence DEPENDS "${_evidence_stamp}")
    add_dependencies(kova_self_pco_evidence kova_self_pco_build)

    if(COMMAND add_test AND EXISTS "${KOVA_SELF_PCO_SOURCE_ROOT}/tests/tooling/test_v5_self_pco_dogfood.py")
        add_test(NAME kova_v5_self_pco_dogfood
            COMMAND "${CMAKE_COMMAND}" -E env
                "KOVA_BIN=${_tool_compiler}"
                "KOVA_SOURCE_ROOT=${KOVA_SELF_PCO_SOURCE_ROOT}"
                "KOVA_STD_DIR=${KOVA_SELF_PCO_SOURCE_ROOT}/std"
                "${Python3_EXECUTABLE}" -B -m unittest -v
                "${KOVA_SELF_PCO_SOURCE_ROOT}/tests/tooling/test_v5_self_pco_dogfood.py")
        set_tests_properties(kova_v5_self_pco_dogfood PROPERTIES
            TIMEOUT 300
            LABELS "verify;pco;tooling")
    endif()
endfunction()

kova_self_pco_resolve()
kova_self_pco_register_targets()
