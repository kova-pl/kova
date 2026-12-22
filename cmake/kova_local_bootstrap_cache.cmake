# Local-only bootstrap acceleration. Never put the automatically selected path in
# the CMake cache: every configure must probe the current executable again.
option(KOVA_AUTO_BOOTSTRAP_CACHE "Auto-discover, probe, and refresh a local cached self-hosted bootstrap compiler for faster local builds" ON)
option(KOVA_AUTO_BOOTSTRAP_CACHE_ALLOW_CI "Allow the local bootstrap cache in CI" OFF)
set(KOVA_LOCAL_BOOTSTRAP_CACHE_PATH "" CACHE FILEPATH "Optional override path for the local cached bootstrap compiler binary")

set(_keel_local_bootstrap_cache_enabled FALSE)
if(KOVA_AUTO_BOOTSTRAP_CACHE AND NOT KOVA_STATIC_TOOLCHAIN AND NOT CMAKE_CROSSCOMPILING
   AND (NOT DEFINED ENV{CI} OR KOVA_AUTO_BOOTSTRAP_CACHE_ALLOW_CI))
    set(_keel_local_bootstrap_cache_enabled TRUE)
    if(KOVA_LOCAL_BOOTSTRAP_CACHE_PATH)
        set(_keel_local_bootstrap_cache_file "${KOVA_LOCAL_BOOTSTRAP_CACHE_PATH}")
    elseif(DEFINED ENV{KOVA_LOCAL_BOOTSTRAP_CACHE} AND NOT "$ENV{KOVA_LOCAL_BOOTSTRAP_CACHE}" STREQUAL "")
        set(_keel_local_bootstrap_cache_file "$ENV{KOVA_LOCAL_BOOTSTRAP_CACHE}")
    else()
        string(TOLOWER "${CMAKE_HOST_SYSTEM_NAME}" _keel_cache_os)
        string(TOLOWER "${CMAKE_HOST_SYSTEM_PROCESSOR}" _keel_cache_arch)
        if(_keel_cache_arch MATCHES "^(aarch64|arm64)$")
            set(_keel_cache_arch arm64)
        elseif(_keel_cache_arch MATCHES "^(x86_64|amd64|x64)$")
            set(_keel_cache_arch x86_64)
        endif()
        if(DEFINED ENV{KEEL_GLOBAL_CACHE_DIR} AND NOT "$ENV{KEEL_GLOBAL_CACHE_DIR}" STREQUAL "")
            set(_keel_cache_root "$ENV{KEEL_GLOBAL_CACHE_DIR}")
        elseif(CMAKE_HOST_WIN32 AND DEFINED ENV{LOCALAPPDATA} AND NOT "$ENV{LOCALAPPDATA}" STREQUAL "")
            set(_keel_cache_root "$ENV{LOCALAPPDATA}/kova/cache")
        else()
            set(_keel_cache_root "$ENV{HOME}/.cache/kova")
        endif()
        set(_keel_local_bootstrap_cache_file "${_keel_cache_root}/bootstrap/${_keel_cache_os}-${_keel_cache_arch}/kova${CMAKE_EXECUTABLE_SUFFIX}")
    endif()
    if(NOT KOVA_PREBUILT_COMPILER AND NOT KOVA_BOOTSTRAP AND NOT KEEL_PREBUILT_STAGE1_COMPILER
       AND NOT (DEFINED KEEL_BOOTSTRAP_FROM_SEED AND KEEL_BOOTSTRAP_FROM_SEED))
        if(NOT EXISTS "${_keel_local_bootstrap_cache_file}" OR IS_DIRECTORY "${_keel_local_bootstrap_cache_file}")
            message(STATUS "Kova local bootstrap cache missing: ${_keel_local_bootstrap_cache_file} — falling back to kova-seed cold-start")
        else()
            # Runtime annotation privileges follow the compiler's executable
            # distribution, even when KEEL_SOURCE_ROOT selects the checkout.
            # Stage a copy for the probe and build without changing the shared cache.
            set(_keel_local_bootstrap_directory "${CMAKE_CURRENT_BINARY_DIR}/local-bootstrap")
            set(_keel_local_bootstrap_exe "${_keel_local_bootstrap_directory}/kova${CMAKE_EXECUTABLE_SUFFIX}")
            file(MAKE_DIRECTORY "${_keel_local_bootstrap_directory}")
            file(COPY_FILE "${_keel_local_bootstrap_cache_file}" "${_keel_local_bootstrap_exe}"
                ONLY_IF_DIFFERENT RESULT _keel_probe_result)
            if(_keel_probe_result STREQUAL "0")
                file(CHMOD "${_keel_local_bootstrap_exe}" PERMISSIONS
                    OWNER_READ OWNER_WRITE OWNER_EXECUTE GROUP_READ GROUP_EXECUTE WORLD_READ WORLD_EXECUTE)
                execute_process(COMMAND "${_keel_local_bootstrap_exe}" --version
                    RESULT_VARIABLE _keel_probe_result OUTPUT_QUIET ERROR_QUIET TIMEOUT 5)
            endif()
            if(_keel_probe_result STREQUAL "0")
                execute_process(COMMAND "${CMAKE_COMMAND}" -E env
                    "KEEL_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
                    "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std" "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
                    "${_keel_local_bootstrap_exe}" check --syntax-only "${CMAKE_CURRENT_SOURCE_DIR}/compiler/kova_s1.kova"
                    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
                    RESULT_VARIABLE _keel_probe_result OUTPUT_QUIET ERROR_QUIET TIMEOUT 15)
            endif()
            if(_keel_probe_result STREQUAL "0" AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sync/wait_core_exports.kova")
                execute_process(COMMAND "${CMAKE_COMMAND}" -E env
                    "KEEL_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
                    "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std" "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
                    "${_keel_local_bootstrap_exe}" check "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sync/wait_core_exports.kova"
                    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
                    RESULT_VARIABLE _keel_probe_result OUTPUT_QUIET ERROR_QUIET TIMEOUT 10)
            endif()
            if(_keel_probe_result STREQUAL "0")
                get_filename_component(_keel_local_bootstrap_prefix
                    "${_keel_local_bootstrap_cache_file}" DIRECTORY)
                if(NOT EXISTS "${_keel_local_bootstrap_prefix}/lib/libkova_rt_core.a")
                    set(_keel_probe_result 1)
                    message(STATUS "Kova local bootstrap cache probe failed: runtime core archive is missing")
                endif()
            endif()
            if(_keel_probe_result STREQUAL "0")
                set(KOVA_PREBUILT_COMPILER "${_keel_local_bootstrap_exe}")
                set(KOVA_BOOTSTRAP "${_keel_local_bootstrap_exe}")
                set(KEEL_BOOTSTRAP_FROM_SEED OFF)
                message(STATUS "Kova local bootstrap cache HIT: ${_keel_local_bootstrap_cache_file} (probe passed; skipping kova-seed cold-start)")
            else()
                message(STATUS "Kova local bootstrap cache probe failed (exit=${_keel_probe_result}) — falling back to kova-seed cold-start")
            endif()
        endif()
    endif()
endif()
