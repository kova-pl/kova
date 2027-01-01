# Opt in with -DCMAKE_PROJECT_kova_INCLUDE=<absolute path>/KovaSelfPGO.cmake.
# Resolve the normal compiler and its runtime only after their definitions.
# Ordinary non-PGO Release builds are unaffected when KOVA_SELF_PGO=OFF,
# KOVA_SELF_PGO_STAGE=OFF, and KOVA_SELF_THINLTO=OFF.
include_guard(GLOBAL)

option(KOVA_SELF_PGO
    "Enable end-to-end self-hosted KPGO + ThinLTO qualification targets" OFF)
option(KOVA_SELF_THINLTO
    "Enable ThinLTO compiler build variants (B and D)" OFF)
set(KOVA_SELF_PGO_STAGE "OFF"
    CACHE STRING "Self-hosted KPGO stage: OFF|GEN|USE")
set_property(CACHE KOVA_SELF_PGO_STAGE PROPERTY STRINGS OFF GEN USE)
set(KOVA_SELF_PGO_PROFDATA ""
    CACHE FILEPATH "Merged KPGO profile path (defaults to canonical <build>/self-pgo/merged/compiler.kpgo)")
set(KOVA_SELF_PGO_CORPUS ""
    CACHE FILEPATH "Optional training corpus manifest JSON (defaults to generated 6-lane corpus)")
set(KOVA_SELF_PGO_HOLDOUT ""
    CACHE FILEPATH "Optional independent holdout manifest JSON (defaults to generated H1-H8 suite)")
set(KOVA_SELF_PGO_ROUNDS "15"
    CACHE STRING "Measured qualification rounds per variant and holdout")
set(KOVA_SELF_PGO_WARMUPS "3"
    CACHE STRING "Discarded warm-up rounds per variant and holdout")
set(KOVA_SELF_PGO_MIN_HOT_MASS "90"
    CACHE STRING "Required matched entry hot-mass percentage (0..100)")
set(KOVA_SELF_PGO_LLVM_PROFDATA ""
    CACHE FILEPATH "Optional path to llvm-profdata executable for .profraw/.profdata merging")

function(_kova_self_pgo_detect_triple out_var)
    if(CMAKE_C_COMPILER_TARGET)
        set(_triple "${CMAKE_C_COMPILER_TARGET}")
    elseif(CMAKE_CXX_COMPILER_TARGET)
        set(_triple "${CMAKE_CXX_COMPILER_TARGET}")
    else()
        string(TOLOWER "${CMAKE_SYSTEM_PROCESSOR}" _arch)
        if(_arch MATCHES "^(amd64|x86_64)$")
            set(_arch "x86_64")
        elseif(_arch MATCHES "^(arm64|aarch64)$")
            set(_arch "aarch64")
        endif()
        if(APPLE)
            set(_triple "${_arch}-apple-darwin")
        elseif(WIN32)
            if(MSVC)
                set(_triple "${_arch}-pc-windows-msvc")
            else()
                set(_triple "${_arch}-w64-windows-gnu")
            endif()
        elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            set(_abi "gnu")
            if(KOVA_MUSL_SYSROOT OR (DEFINED KOVA_STATIC_TOOLCHAIN AND KOVA_STATIC_TOOLCHAIN))
                set(_abi "musl")
            else()
                execute_process(
                    COMMAND ldd --version
                    OUTPUT_VARIABLE _ldd_out
                    ERROR_VARIABLE _ldd_err
                    OUTPUT_STRIP_TRAILING_WHITESPACE
                    ERROR_STRIP_TRAILING_WHITESPACE
                    RESULT_VARIABLE _ldd_rc)
                string(TOLOWER "${_ldd_out} ${_ldd_err}" _ldd_combined)
                if(_ldd_combined MATCHES "musl")
                    set(_abi "musl")
                endif()
            endif()
            set(_triple "${_arch}-unknown-linux-${_abi}")
        else()
            string(TOLOWER "${CMAKE_SYSTEM_NAME}" _os)
            set(_triple "${_arch}-unknown-${_os}")
        endif()
    endif()
    set(${out_var} "${_triple}" PARENT_SCOPE)
endfunction()

function(_kova_self_pgo_llvm_major out_var)
    if(DEFINED LLVM_VERSION_MAJOR AND NOT "${LLVM_VERSION_MAJOR}" STREQUAL "")
        set(_major "${LLVM_VERSION_MAJOR}")
    elseif(DEFINED LLVM_PACKAGE_VERSION AND LLVM_PACKAGE_VERSION MATCHES "^([0-9]+)\\.")
        set(_major "${CMAKE_MATCH_1}")
    else()
        set(_major "unknown")
    endif()
    set(${out_var} "${_major}" PARENT_SCOPE)
endfunction()

function(_kova_self_pgo_git_sha out_var)
    set(_sha "unknown")
    find_package(Git QUIET)
    if(GIT_FOUND)
        execute_process(
            COMMAND "${GIT_EXECUTABLE}" rev-parse HEAD
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            OUTPUT_VARIABLE _raw_sha
            OUTPUT_STRIP_TRAILING_WHITESPACE
            ERROR_QUIET
            RESULT_VARIABLE _git_rc)
        string(LENGTH "${_raw_sha}" _sha_len)
        if(_git_rc EQUAL 0 AND _sha_len EQUAL 40 AND _raw_sha MATCHES "^[0-9a-fA-F]+$")
            string(TOLOWER "${_raw_sha}" _sha)
        endif()
    endif()
    set(${out_var} "${_sha}" PARENT_SCOPE)
endfunction()

function(_kova_self_pgo_write_variant_receipt_script script_path)
    file(WRITE "${script_path}" [=[
# Build-time variant receipt writer that captures real compiler/linker log
# telemetry and match-report JSON instead of fabricating counts.
foreach(_req OUT_FILE VARIANT BINARY BUILD_LOG THINLTO PROFILE_PATH MATCH_REPORT SOURCE_SHA TARGET_TRIPLE LLVM_MAJOR)
    if(NOT DEFINED ${_req})
        message(FATAL_ERROR "Missing required variable ${_req}")
    endif()
endforeach()

if(NOT EXISTS "${BINARY}")
    message(FATAL_ERROR "Variant ${VARIANT} binary missing: ${BINARY}")
endif()
file(SHA256 "${BINARY}" _bin_sha)
file(SIZE "${BINARY}" _bin_size)

set(_log_sha "")
set(_thinlto_shards 0)
set(_log_strip_warn "false")
set(_log_pgo_applied "false")
if(NOT "${BUILD_LOG}" STREQUAL "" AND EXISTS "${BUILD_LOG}")
    file(SHA256 "${BUILD_LOG}" _log_sha)
    file(READ "${BUILD_LOG}" _log_text)
    string(REGEX MATCHALL "thinlto_shards=([0-9]+)" _shard_kv "${_log_text}")
    if(_shard_kv)
        list(GET _shard_kv -1 _last_kv)
        string(REGEX REPLACE ".*=([0-9]+)" "\\1" _thinlto_shards "${_last_kv}")
    endif()
    if(_log_text MATCHES "does not apply v2 code generation")
        set(_log_strip_warn "true")
    endif()
    if(_log_text MATCHES "(kpgo_applied=true|applied kpgo|pgo_applied=1|pgo-use applied)")
        set(_log_pgo_applied "true")
    endif()
endif()

set(_prof_sha "")
set(_applied_profile "false")
set(_matched_sites 0)
if(NOT "${PROFILE_PATH}" STREQUAL "")
    if(NOT EXISTS "${PROFILE_PATH}")
        message(FATAL_ERROR "Variant ${VARIANT} requires profile ${PROFILE_PATH}")
    endif()
    file(SHA256 "${PROFILE_PATH}" _prof_sha)
    if("${_log_strip_warn}" STREQUAL "false" AND "${_log_pgo_applied}" STREQUAL "true")
        set(_applied_profile "true")
    endif()
    if(NOT "${MATCH_REPORT}" STREQUAL "" AND EXISTS "${MATCH_REPORT}")
        file(READ "${MATCH_REPORT}" _match_text)
        if(_match_text MATCHES "\"matched_edges\"[ \t\r\n]*:[ \t\r\n]*([0-9]+)")
            set(_matched_sites "${CMAKE_MATCH_1}")
        elseif(_match_text MATCHES "\"matched_entries\"[ \t\r\n]*:[ \t\r\n]*([0-9]+)")
            set(_matched_sites "${CMAKE_MATCH_1}")
        endif()
    endif()
endif()

set(_thin_bool "false")
if(THINLTO)
    set(_thin_bool "true")
endif()

string(REPLACE "\\" "\\\\" _esc_bin "${BINARY}")
string(REPLACE "\"" "\\\"" _esc_bin "${_esc_bin}")
string(REPLACE "\\" "\\\\" _esc_prof "${PROFILE_PATH}")
string(REPLACE "\"" "\\\"" _esc_prof "${_esc_prof}")
string(REPLACE "\\" "\\\\" _esc_log "${BUILD_LOG}")
string(REPLACE "\"" "\\\"" _esc_log "${_esc_log}")

get_filename_component(_out_dir "${OUT_FILE}" DIRECTORY)
file(MAKE_DIRECTORY "${_out_dir}")
file(WRITE "${OUT_FILE}" "{\n"
    "  \"schema\": 1,\n"
    "  \"variant\": \"${VARIANT}\",\n"
    "  \"binary\": \"${_esc_bin}\",\n"
    "  \"binary_sha256\": \"${_bin_sha}\",\n"
    "  \"binary_size_bytes\": ${_bin_size},\n"
    "  \"build_log\": \"${_esc_log}\",\n"
    "  \"build_log_path\": \"${_esc_log}\",\n"
    "  \"build_log_sha256\": \"${_log_sha}\",\n"
    "  \"thinlto\": ${_thin_bool},\n"
    "  \"thinlto_shards\": ${_thinlto_shards},\n"
    "  \"applied_profile\": ${_applied_profile},\n"
    "  \"matched_sites\": ${_matched_sites},\n"
    "  \"profile_path\": \"${_esc_prof}\",\n"
    "  \"profile_sha256\": \"${_prof_sha}\",\n"
    "  \"compiler_git_sha\": \"${SOURCE_SHA}\",\n"
    "  \"target_triple\": \"${TARGET_TRIPLE}\",\n"
    "  \"llvm_major\": \"${LLVM_MAJOR}\"\n"
    "}\n")
]=])
endfunction()

function(_kova_self_pgo_write_fixed_point_script script_path)
    file(WRITE "${script_path}" [=[
# Build-time Stage-2/Stage-3 fixed-point check bound strictly to Variant D's SHA-256.
foreach(_req OUT_FILE CANDIDATE_BIN SOURCE_ROOT WORK_DIR SOURCE_ENTRY RT_LIB_ENV EXE_SUFFIX)
    if(NOT DEFINED ${_req})
        message(FATAL_ERROR "Missing required variable ${_req}")
    endif()
endforeach()

if(NOT EXISTS "${CANDIDATE_BIN}")
    message(FATAL_ERROR "Candidate D binary missing: ${CANDIDATE_BIN}")
endif()
file(SHA256 "${CANDIDATE_BIN}" _cand_sha)
file(MAKE_DIRECTORY "${WORK_DIR}")

set(_stage2 "${WORK_DIR}/kova_stage2${EXE_SUFFIX}")
set(_stage3 "${WORK_DIR}/kova_stage3${EXE_SUFFIX}")

execute_process(
    COMMAND "${CMAKE_COMMAND}" -E env "KOVA_DEBUG_STATIC_RT=1" "KOVA_DAEMON=0"
        "KOVA_CGU_JOBS=2" "KOVA_NO_CACHE=1" "${RT_LIB_ENV}"
        "${CANDIDATE_BIN}" build "${SOURCE_ENTRY}" --release -O3 --self-link -o "${_stage2}"
    WORKING_DIRECTORY "${SOURCE_ROOT}"
    RESULT_VARIABLE _s2_rc)
if(NOT _s2_rc EQUAL 0 OR NOT EXISTS "${_stage2}")
    message(FATAL_ERROR "Stage-2 build from Variant D failed (rc=${_s2_rc})")
endif()
file(SHA256 "${_stage2}" _s2_sha)

execute_process(
    COMMAND "${CMAKE_COMMAND}" -E env "KOVA_DEBUG_STATIC_RT=1" "KOVA_DAEMON=0"
        "KOVA_CGU_JOBS=2" "KOVA_NO_CACHE=1" "${RT_LIB_ENV}"
        "${_stage2}" build "${SOURCE_ENTRY}" --release -O3 --self-link -o "${_stage3}"
    WORKING_DIRECTORY "${SOURCE_ROOT}"
    RESULT_VARIABLE _s3_rc)
if(NOT _s3_rc EQUAL 0 OR NOT EXISTS "${_stage3}")
    message(FATAL_ERROR "Stage-3 build from Stage-2 failed (rc=${_s3_rc})")
endif()
file(SHA256 "${_stage3}" _s3_sha)

set(_verified "false")
if("${_s2_sha}" STREQUAL "${_s3_sha}")
    set(_verified "true")
endif()

string(REPLACE "\\" "\\\\" _esc_cand "${CANDIDATE_BIN}")
string(REPLACE "\"" "\\\"" _esc_cand "${_esc_cand}")
get_filename_component(_out_dir "${OUT_FILE}" DIRECTORY)
file(MAKE_DIRECTORY "${_out_dir}")
file(WRITE "${OUT_FILE}" "{\n"
    "  \"schema\": 1,\n"
    "  \"candidate_binary\": \"${_esc_cand}\",\n"
    "  \"candidate_sha256\": \"${_cand_sha}\",\n"
    "  \"stage2_sha256\": \"${_s2_sha}\",\n"
    "  \"stage3_sha256\": \"${_s3_sha}\",\n"
    "  \"fixed_point_verified\": ${_verified}\n"
    "}\n")
if(NOT "${_verified}" STREQUAL "true")
    message(FATAL_ERROR "Stage-2/3 fixed-point mismatch: s2=${_s2_sha} s3=${_s3_sha}")
endif()
]=])
endfunction()

function(kova_self_pgo_add_variant id thinlto profile match_report runtime_env base root source env
        deps target_name source_sha target_triple llvm_major receipt_script)
    set(_vdir "${root}/variants/${id}")
    set(_output "${_vdir}/kova${CMAKE_EXECUTABLE_SUFFIX}")
    set(_build_log "${_vdir}/build.log")
    set(_receipt "${_vdir}/receipt.json")
    set(_args build "${source}" --release -O3 --self-link)
    set(_profile_dep)
    if(NOT "${profile}" STREQUAL "")
        list(APPEND _args "--pgo-use=${profile}" "--pgo-layout=required")
        set(_profile_dep "${profile}")
    endif()
    set(_cmd_env ${env} "KOVA_THINLTO=${thinlto}")
    if(NOT "${runtime_env}" STREQUAL "")
        list(APPEND _cmd_env "${runtime_env}")
    endif()
    set(_cmd_deps "${base}" ${_keel_stage1_sources} ${_profile_dep} "${receipt_script}")
    if(NOT "${match_report}" STREQUAL "")
        list(APPEND _cmd_deps "${match_report}")
    endif()
    add_custom_command(
        OUTPUT "${_output}" "${_build_log}" "${_receipt}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_vdir}"
        COMMAND ${_cmd_env} "${base}" ${_args} -o "${_output}" > "${_build_log}" 2>&1
        COMMAND "${CMAKE_COMMAND}"
            "-DOUT_FILE=${_receipt}"
            "-DVARIANT=${id}"
            "-DBINARY=${_output}"
            "-DBUILD_LOG=${_build_log}"
            "-DTHINLTO=${thinlto}"
            "-DPROFILE_PATH=${profile}"
            "-DMATCH_REPORT=${match_report}"
            "-DSOURCE_SHA=${source_sha}"
            "-DTARGET_TRIPLE=${target_triple}"
            "-DLLVM_MAJOR=${llvm_major}"
            -P "${receipt_script}"
        DEPENDS ${_cmd_deps}
        WORKING_DIRECTORY "${_kova_query_root}"
        JOB_POOL keel_stage1_compile)
    add_custom_target("${target_name}" DEPENDS "${_output}" "${_build_log}" "${_receipt}")
    if(deps)
        add_dependencies("${target_name}" ${deps})
    endif()
endfunction()

function(_kova_self_pgo_append_if_defined out_list var_name)
    if(DEFINED ${var_name} AND NOT "${${var_name}}" STREQUAL "")
        list(APPEND ${out_list} "-D${var_name}=${${var_name}}")
        set(${out_list} "${${out_list}}" PARENT_SCOPE)
    endif()
endfunction()

function(kova_self_pgo)
    string(TOUPPER "${KOVA_SELF_PGO_STAGE}" _stage)
    if(NOT _stage MATCHES "^(OFF|GEN|USE)$")
        message(FATAL_ERROR
            "Invalid KOVA_SELF_PGO_STAGE='${KOVA_SELF_PGO_STAGE}'; expected OFF, GEN, or USE")
    endif()

    # Keep ordinary non-PGO Release builds completely untouched.
    if(NOT KOVA_SELF_PGO AND _stage STREQUAL "OFF" AND NOT KOVA_SELF_THINLTO)
        return()
    endif()

    if(CMAKE_CROSSCOMPILING)
        message(FATAL_ERROR "Self-PGO requires a native build with the KPGO collector")
    endif()

    if(_keel_compiler_only)
        get_filename_component(_sdk "${KEEL_BOOTSTRAP_BACKEND_RSP}" DIRECTORY)
        set(_rt_prefix "${CMAKE_STATIC_LIBRARY_PREFIX}")
        set(_rt_suffix "${CMAKE_STATIC_LIBRARY_SUFFIX}")
        if("${_rt_prefix}" STREQUAL "" AND NOT WIN32)
            set(_rt_prefix "lib")
        endif()
        if("${_rt_suffix}" STREQUAL "")
            if(WIN32 AND MSVC)
                set(_rt_suffix ".lib")
            else()
                set(_rt_suffix ".a")
            endif()
        endif()
        set(archive "${_rt_prefix}kova_rt${_rt_suffix}")
        set(runtime
            "${_sdk}/${_rt_prefix}kova_rt${_rt_suffix}"
            "${_sdk}/${_rt_prefix}kova_rt_core${_rt_suffix}"
            "${_sdk}/${_rt_prefix}kova_crypto_rt${_rt_suffix}")
        set(collector "${_sdk}/${_rt_prefix}kova_train${_rt_suffix}")
    else()
        set(runtime "$<TARGET_FILE:kova_rt>" "$<TARGET_FILE:kova_rt_core>" "$<TARGET_FILE:kova_crypto_rt>")
        set(collector "$<TARGET_FILE:kova_train>")
        set(archive "$<TARGET_FILE_NAME:kova_rt>")
    endif()

    set(root "${CMAKE_CURRENT_BINARY_DIR}/self-pgo")
    file(MAKE_DIRECTORY "${root}" "${root}/metadata" "${root}/merged"
        "${root}/trainer" "${root}/variants" "${root}/qualification")
    file(REAL_PATH "${root}" root)

    _kova_self_pgo_detect_triple(_target_triple)
    _kova_self_pgo_llvm_major(_llvm_major)
    _kova_self_pgo_git_sha(_source_sha)

    set(_receipt_script "${root}/write_variant_receipt.cmake")
    set(_fp_script "${root}/write_fixed_point_receipt.cmake")
    _kova_self_pgo_write_variant_receipt_script("${_receipt_script}")
    _kova_self_pgo_write_fixed_point_script("${_fp_script}")

    find_package(Python3 COMPONENTS Interpreter QUIET)
    set(_python "${Python3_EXECUTABLE}")
    if(NOT _python)
        find_program(_python python3 python)
    endif()

    set(_corpus_script "${CMAKE_CURRENT_SOURCE_DIR}/scripts/kpgo_training_corpus.py")
    set(_qual_script "${CMAKE_CURRENT_SOURCE_DIR}/scripts/run_kpgo_qual.py")
    set(_train "${root}/trainer/kova${CMAKE_EXECUTABLE_SUFFIX}")

    # Single canonical merged-profile, match-report & provenance location.
    set(_merged_dir "${root}/merged")
    set(_merged "${_merged_dir}/compiler.kpgo")
    set(_match_report "${_merged_dir}/match_report.json")
    set(_provenance "${_merged_dir}/kpgo_provenance.json")
    set(_lane_manifest "${root}/corpus/lane_manifest.json")
    set(_fp_receipt "${root}/qualification/fixed_point_receipt.json")
    set(_base "${_keel_public_alias}")
    set(_source compiler/kova_s1.kova)
    list(GET runtime 0 _normal_runtime)

    set(_use_profile "${_merged}")
    if(NOT "${KOVA_SELF_PGO_PROFDATA}" STREQUAL "")
        get_filename_component(_requested_profile "${KOVA_SELF_PGO_PROFDATA}" ABSOLUTE)
        set(_use_profile "${_requested_profile}")
        if(_stage STREQUAL "USE" AND NOT EXISTS "${_use_profile}")
            message(FATAL_ERROR
                "KOVA_SELF_PGO_PROFDATA does not exist for KOVA_SELF_PGO_STAGE=USE: ${_use_profile}")
        endif()
    endif()

    set(_static_rt "KOVA_DEBUG_STATIC_RT=1")
    set(_base_env ${_keel_stage1_bootstrap_env} ${_kova_public_env} "${_static_rt}"
        "KOVA_DAEMON=0" "KOVA_CGU_JOBS=2" "KOVA_NO_CACHE=1")
    set(_rt_normal_env "KOVA_RT_LIB=${_normal_runtime}")

    # Protect ALL producer/bootstrap binaries from promotion overwrite.
    set(_forbid_overwrite_args --forbid-overwrite "${_base}" --forbid-overwrite "${_train}")
    foreach(_prod_var _keel_stage1_exe KOVA_BOOTSTRAP KEEL_PREBUILT_STAGE1_COMPILER)
        if(DEFINED ${_prod_var} AND NOT "${${_prod_var}}" STREQUAL "")
            list(APPEND _forbid_overwrite_args --forbid-overwrite "${${_prod_var}}")
        endif()
    endforeach()

    file(WRITE "${root}/metadata/source.json"
        "{\n  \"schema\": 1,\n  \"compiler_git_sha\": \"${_source_sha}\",\n  \"source_sha\": \"${_source_sha}\"\n}\n")
    file(WRITE "${root}/metadata/toolchain.json"
        "{\n  \"schema\": 1,\n  \"target_triple\": \"${_target_triple}\",\n  \"llvm_major\": \"${_llvm_major}\",\n  \"system_name\": \"${CMAKE_SYSTEM_NAME}\",\n  \"system_processor\": \"${CMAKE_SYSTEM_PROCESSOR}\",\n  \"c_compiler_id\": \"${CMAKE_C_COMPILER_ID}\",\n  \"generator\": \"${CMAKE_GENERATOR}\"\n}\n")

    set(_enable_gen OFF)
    set(_enable_use OFF)
    set(_enable_thin_variants OFF)
    if(KOVA_SELF_PGO)
        set(_enable_gen ON)
        set(_enable_use ON)
        set(_enable_thin_variants "${KOVA_SELF_THINLTO}")
    elseif(_stage STREQUAL "GEN")
        set(_enable_gen ON)
        set(_enable_thin_variants "${KOVA_SELF_THINLTO}")
    elseif(_stage STREQUAL "USE")
        set(_enable_use ON)
        set(_enable_thin_variants "${KOVA_SELF_THINLTO}")
    elseif(KOVA_SELF_THINLTO)
        set(_enable_thin_variants ON)
    endif()

    set(_verify_deps)
    set(_variant_list "A")
    kova_self_pgo_add_variant(A 0 "" "" "${_rt_normal_env}" "${_base}" "${root}" "${_source}"
        "${_base_env}" "kova" "kova_pgo_baseline_a"
        "${_source_sha}" "${_target_triple}" "${_llvm_major}" "${_receipt_script}")
    list(APPEND _verify_deps kova_pgo_baseline_a)

    if(_enable_thin_variants)
        kova_self_pgo_add_variant(B 1 "" "" "${_rt_normal_env}" "${_base}" "${root}" "${_source}"
            "${_base_env}" "kova" "kova_pgo_baseline_b"
            "${_source_sha}" "${_target_triple}" "${_llvm_major}" "${_receipt_script}")
        list(APPEND _verify_deps kova_pgo_baseline_b)
        list(APPEND _variant_list "B")
    endif()

    set(_runtime_common_cfg
        "-DCMAKE_BUILD_TYPE=Release"
        "-DKEEL_PREBUILT_STAGE1_COMPILER=${_base}"
        "-DCMAKE_PROJECT_kova_INCLUDE="
        "-DKOVA_SELF_PGO=OFF"
        "-DKOVA_SELF_PGO_STAGE=OFF"
        "-DKOVA_SELF_THINLTO=OFF")
    foreach(_fwd_var
            LLVM_DIR LLD_DIR
            CMAKE_TOOLCHAIN_FILE
            CMAKE_C_COMPILER CMAKE_CXX_COMPILER
            CMAKE_C_COMPILER_TARGET CMAKE_CXX_COMPILER_TARGET
            CMAKE_SYSROOT CMAKE_OSX_SYSROOT CMAKE_OSX_ARCHITECTURES
            CMAKE_MSVC_RUNTIME_LIBRARY
            VCPKG_TARGET_TRIPLET VCPKG_INSTALLED_DIR
            KOVA_MUSL_SYSROOT KOVA_STATIC_TOOLCHAIN KOVA_STATIC_TOOLCHAIN_SYSROOT
            KOVA_CRT_MODE KOVA_ALLOCATOR)
        _kova_self_pgo_append_if_defined(_runtime_common_cfg "${_fwd_var}")
    endforeach()

    if(_enable_gen)
        set(_rt_train_dir "${root}/runtime-train")
        set(_rt_train_env "KOVA_RT_LIB=${_rt_train_dir}/${archive}")
        add_custom_target(kova_pgo_runtime_train
            COMMAND "${CMAKE_COMMAND}" -S "${CMAKE_CURRENT_SOURCE_DIR}" -B "${_rt_train_dir}"
                -G "${CMAKE_GENERATOR}" ${_runtime_common_cfg}
                "-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY_RELEASE=${_rt_train_dir}"
                "-DKOVA_PGO_RUNTIME=train"
            COMMAND ${_keel_stage1_bootstrap_env} "${_static_rt}" "${_rt_normal_env}"
                "KOVA_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KOVA_CGU_JOBS=2" "KOVA_DAEMON=0"
                "${CMAKE_COMMAND}" --build "${_rt_train_dir}" --config Release --parallel 2
                --target kova_rt_core_train
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different ${runtime} "${_rt_train_dir}"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_runtime_train kova)

        add_custom_target(kova_pgo_train
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${root}/trainer"
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${collector}" "${_rt_train_dir}"
            COMMAND ${_base_env} "KOVA_THINLTO=0" "${_rt_train_env}"
                "${_base}" build "${_source}" --release -O3 --self-link
                --obs=train -o "${_train}"
            BYPRODUCTS "${_train}" WORKING_DIRECTORY "${_kova_query_root}"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_train kova_pgo_runtime_train)

        set(_profdata_args)
        if(NOT "${KOVA_SELF_PGO_LLVM_PROFDATA}" STREQUAL "")
            list(APPEND _profdata_args "--llvm-profdata" "${KOVA_SELF_PGO_LLVM_PROFDATA}")
        endif()

        if(NOT _python OR NOT EXISTS "${_corpus_script}")
            message(FATAL_ERROR
                "Python3 and scripts/kpgo_training_corpus.py are required for KOVA_SELF_PGO_STAGE=GEN")
        endif()

        set(_lane_targets)
        foreach(_lane stage1 b10_cold b10_edits daemon direct generics)
            set(_lane_flag "${_lane}")
            if(_lane STREQUAL "generics")
                set(_lane_flag "generics_verify")
            endif()
            add_custom_target("kova_pgo_collect_${_lane}"
                COMMAND "${_python}" -B "${_corpus_script}"
                    --kova "${_base}"
                    --trainer "${_train}"
                    --out-dir "${root}/corpus"
                    --merged-dir "${_merged_dir}"
                    --lanes "${_lane_flag}"
                    --split train
                    --no-merge
                    --target-triple "${_target_triple}"
                    --llvm-major "${_llvm_major}"
                    ${_profdata_args}
                BYPRODUCTS "${root}/corpus/receipts/${_lane_flag}.json"
                JOB_POOL keel_stage1_compile VERBATIM)
            add_dependencies("kova_pgo_collect_${_lane}" kova_pgo_train)
            list(APPEND _lane_targets "kova_pgo_collect_${_lane}")
        endforeach()

        add_custom_target(kova_pgo_collect
            DEPENDS ${_lane_targets}
            JOB_POOL keel_stage1_compile)

        # Merge strictly aggregates existing lane receipts into the canonical
        # ${_merged_dir}/compiler.kpgo and ${_merged_dir}/kpgo_provenance.json.
        add_custom_target(kova_pgo_merge
            COMMAND "${_python}" -B "${_corpus_script}"
                --kova "${_base}"
                --trainer "${_train}"
                --out-dir "${root}/corpus"
                --merged-dir "${_merged_dir}"
                --merge-only
                --split train
                --target-triple "${_target_triple}"
                --llvm-major "${_llvm_major}"
                ${_profdata_args}
            BYPRODUCTS "${_merged}" "${_provenance}" "${_lane_manifest}"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_merge kova_pgo_collect)

        # Emit real kova.kpgo-match.v2 JSON and apply its exact match counters into provenance.
        add_custom_command(
            OUTPUT "${_match_report}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${_merged_dir}"
            COMMAND ${_base_env} "${_base}" pgo inspect "${_merged}" --against "${_source}" --format=json > "${_match_report}"
            COMMAND "${_python}" -B "${_corpus_script}"
                --kova "${_base}"
                --out-dir "${root}/corpus"
                --merged-dir "${_merged_dir}"
                --apply-match-report "${_match_report}"
                --min-hot-mass "${KOVA_SELF_PGO_MIN_HOT_MASS}"
                --target-triple "${_target_triple}"
                --llvm-major "${_llvm_major}"
            DEPENDS "${_merged}"
            WORKING_DIRECTORY "${_kova_query_root}"
            JOB_POOL keel_stage1_compile)
        add_custom_target(kova_pgo_match DEPENDS "${_match_report}")
        add_dependencies(kova_pgo_match kova_pgo_merge)
    endif()

    if(_enable_use)
        set(_rt_use_dir "${root}/runtime-use")
        set(_rt_use_env "KOVA_RT_LIB=${_rt_use_dir}/${archive}")
        set(_rt_use_dep kova)
        if(_enable_gen)
            set(_rt_use_dep kova_pgo_match)
        endif()

        if(NOT _enable_gen AND NOT "${_use_profile}" STREQUAL "${_merged}")
            add_custom_target(kova_pgo_stage_profile
                COMMAND "${CMAKE_COMMAND}" -E make_directory "${_merged_dir}"
                COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_use_profile}" "${_merged}"
                BYPRODUCTS "${_merged}"
                JOB_POOL keel_stage1_compile VERBATIM)
            set(_active_profile "${_merged}")
            add_dependencies(kova_pgo_stage_profile kova)
            set(_rt_use_dep kova_pgo_stage_profile)
        else()
            set(_active_profile "${_merged}")
        endif()

        if(NOT _enable_gen)
            if(NOT _python OR NOT EXISTS "${_corpus_script}")
                message(FATAL_ERROR
                    "Python3 and scripts/kpgo_training_corpus.py are required for KOVA_SELF_PGO_STAGE=USE")
            endif()
            add_custom_command(
                OUTPUT "${_match_report}"
                COMMAND "${CMAKE_COMMAND}" -E make_directory "${_merged_dir}"
                COMMAND ${_base_env} "${_base}" pgo inspect "${_active_profile}" --against "${_source}" --format=json > "${_match_report}"
                COMMAND "${_python}" -B "${_corpus_script}"
                    --kova "${_base}"
                    --out-dir "${root}/corpus"
                    --merged-dir "${_merged_dir}"
                    --apply-match-report "${_match_report}"
                    --min-hot-mass "${KOVA_SELF_PGO_MIN_HOT_MASS}"
                    --target-triple "${_target_triple}"
                    --llvm-major "${_llvm_major}"
                DEPENDS "${_active_profile}"
                WORKING_DIRECTORY "${_kova_query_root}"
                JOB_POOL keel_stage1_compile)
            add_custom_target(kova_pgo_match DEPENDS "${_match_report}")
            add_dependencies(kova_pgo_match ${_rt_use_dep})
            set(_rt_use_dep kova_pgo_match)
        endif()

        add_custom_target(kova_pgo_runtime_use
            COMMAND "${CMAKE_COMMAND}" -S "${CMAKE_CURRENT_SOURCE_DIR}" -B "${_rt_use_dir}"
                -G "${CMAKE_GENERATOR}" ${_runtime_common_cfg}
                "-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY_RELEASE=${_rt_use_dir}"
                "-DKOVA_PGO_RUNTIME=use"
                "-DKOVA_PGO_RUNTIME_PROFILE=${_active_profile}"
            COMMAND ${_keel_stage1_bootstrap_env} "${_static_rt}" "${_rt_normal_env}"
                "KOVA_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KOVA_CGU_JOBS=2" "KOVA_DAEMON=0"
                "${CMAKE_COMMAND}" --build "${_rt_use_dir}" --config Release --parallel 2
                --target kova_rt_core_use
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different ${runtime} "${_rt_use_dir}"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_runtime_use ${_rt_use_dep})

        kova_self_pgo_add_variant(C 0 "${_active_profile}" "${_match_report}" "${_rt_use_env}" "${_base}" "${root}" "${_source}"
            "${_base_env}" "kova_pgo_runtime_use" "kova_pgo_opt_c"
            "${_source_sha}" "${_target_triple}" "${_llvm_major}" "${_receipt_script}")
        list(APPEND _verify_deps kova_pgo_opt_c)
        list(APPEND _variant_list "C")

        if(_enable_thin_variants)
            kova_self_pgo_add_variant(D 1 "${_active_profile}" "${_match_report}" "${_rt_use_env}" "${_base}" "${root}" "${_source}"
                "${_base_env}" "kova_pgo_runtime_use" "kova_pgo_opt_d"
                "${_source_sha}" "${_target_triple}" "${_llvm_major}" "${_receipt_script}")
            list(APPEND _verify_deps kova_pgo_opt_d)
            list(APPEND _variant_list "D")
            add_custom_target(kova_pgo_opt DEPENDS kova_pgo_opt_d)

            # Stage-2/Stage-3 fixed-point check bound strictly to Variant D's SHA-256.
            add_custom_target(kova_pgo_fixed_point
                COMMAND "${CMAKE_COMMAND}"
                    "-DOUT_FILE=${_fp_receipt}"
                    "-DCANDIDATE_BIN=${root}/variants/D/kova${CMAKE_EXECUTABLE_SUFFIX}"
                    "-DSOURCE_ROOT=${_kova_query_root}"
                    "-DWORK_DIR=${root}/qualification/fixed-point"
                    "-DSOURCE_ENTRY=${_source}"
                    "-DRT_LIB_ENV=${_rt_use_env}"
                    "-DEXE_SUFFIX=${CMAKE_EXECUTABLE_SUFFIX}"
                    -P "${_fp_script}"
                BYPRODUCTS "${_fp_receipt}"
                JOB_POOL keel_stage1_compile VERBATIM)
            add_dependencies(kova_pgo_fixed_point kova_pgo_opt_d)
        else()
            add_custom_target(kova_pgo_opt DEPENDS kova_pgo_opt_c)
        endif()
    endif()

    add_custom_target(kova_pgo_verify
        COMMAND "${CMAKE_COMMAND}" -E echo "Verified variants: ${_variant_list}"
        JOB_POOL keel_stage1_compile VERBATIM)
    if(_verify_deps)
        add_dependencies(kova_pgo_verify ${_verify_deps})
    endif()

    if(_python AND EXISTS "${_qual_script}")
        string(JOIN "," _variants_csv ${_variant_list})
        # Provenance & hot-mass validation are unconditionally mandatory.
        set(_qual_args
            --build-root "${root}"
            --variants "${_variants_csv}"
            --rounds "${KOVA_SELF_PGO_ROUNDS}"
            --warmups "${KOVA_SELF_PGO_WARMUPS}"
            --min-hot-mass "${KOVA_SELF_PGO_MIN_HOT_MASS}"
            --out-dir "${root}/qualification")
        if(NOT "${KOVA_SELF_PGO_LLVM_PROFDATA}" STREQUAL "")
            list(APPEND _qual_args --llvm-profdata "${KOVA_SELF_PGO_LLVM_PROFDATA}")
        endif()
        add_custom_target(kova_pgo_qualify
            COMMAND "${_python}" -B "${_qual_script}" ${_qual_args}
            BYPRODUCTS "${root}/qualification/decision.json" "${root}/qualification/summary.json"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_qualify kova_pgo_verify)
        if(_enable_use AND _enable_thin_variants)
            add_dependencies(kova_pgo_qualify kova_pgo_fixed_point)
        endif()

        add_custom_target(kova_pgo_promote
            COMMAND "${_python}" -B "${_qual_script}"
                --promote-from "${root}/qualification/decision.json"
                --out-dir "${root}/promoted"
                ${_forbid_overwrite_args}
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_promote kova_pgo_qualify)
    endif()
endfunction()

cmake_language(DEFER CALL kova_self_pgo)
