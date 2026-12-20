function(keel_source_path result stem)
    set(${result} "${stem}.kova" PARENT_SCOPE)
endfunction()

# Stage-1 compiler bootstrap
file(GLOB_RECURSE _keel_stage1_sources CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/*.kova")
keel_source_path(_keel_stage1_entry "compiler/kova_s1")
keel_source_path(_keel_obsd_entry "compiler/obsd_main")
list(FILTER _keel_stage1_sources EXCLUDE REGEX "/compiler/tests/")
file(GLOB_RECURSE _keel_std_sources CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/std/*.kova")
# A separate Tier 0 input list keeps release policy and battery source changes
# out of bootstrap. The two compression modules implement the snapshot codec.
set(_keel_tier0_manifest "${CMAKE_CURRENT_SOURCE_DIR}/cmake/std_bootstrap_tier0.txt")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_tier0_manifest}")
file(STRINGS "${_keel_tier0_manifest}" _keel_tier0_paths)
set(_keel_tier0_sources)
foreach(path IN LISTS _keel_tier0_paths)
    set(path "${CMAKE_CURRENT_SOURCE_DIR}/${path}")
    if(IS_DIRECTORY "${path}")
        file(GLOB_RECURSE sources CONFIGURE_DEPENDS
            "${path}/*.kova" "${path}/*.bmeta" "${path}/*.comptime")
        list(APPEND _keel_tier0_sources ${sources})
    else()
        list(APPEND _keel_tier0_sources "${path}")
    endif()
endforeach()
file(GLOB_RECURSE _keel_shared_core_sources CONFIGURE_DEPENDS "core/*.kova")
file(GLOB_RECURSE _kova_rt_sources CONFIGURE_DEPENDS
    "runtime/*.kova" "runtime/*.bmeta" "runtime/*.comptime")
file(GLOB_RECURSE _keel_extension_sources CONFIGURE_DEPENDS "x/*.kova")
# A removed source drops out of DEPENDS, so track changes to the list itself.
set(_keel_stage1_source_manifest "${CMAKE_CURRENT_BINARY_DIR}/keel_stage1_sources.txt")
list(JOIN _keel_stage1_sources "\n" _keel_stage1_source_list)
file(CONFIGURE OUTPUT "${_keel_stage1_source_manifest}" CONTENT "@_keel_stage1_source_list@\n" @ONLY)
set(_keel_tier0_source_list "${CMAKE_CURRENT_BINARY_DIR}/kova_tier0_sources.txt")
list(JOIN _keel_tier0_sources "\n" _keel_tier0_sources_text)
file(CONFIGURE OUTPUT "${_keel_tier0_source_list}" CONTENT "@_keel_tier0_sources_text@\n" @ONLY)
set(_keel_bootstrap_source_deps ${_keel_stage1_sources} ${_keel_tier0_sources}
    ${_keel_shared_core_sources} "${_keel_stage1_source_manifest}"
    "${_keel_tier0_manifest}" "${_keel_tier0_source_list}")
set(_keel_backend_rsp "${CMAKE_CURRENT_BINARY_DIR}/keel_backend_libs.rsp")
if(KEEL_BOOTSTRAP_BACKEND_RSP)
    set(_keel_backend_rsp "${KEEL_BOOTSTRAP_BACKEND_RSP}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_backend_rsp}")
    file(STRINGS "${_keel_backend_rsp}" _keel_unexpanded_link_entries REGEX "\\$<" LIMIT_COUNT 1)
    if(NOT "${_keel_unexpanded_link_entries}" STREQUAL "")
        message(FATAL_ERROR "Unexpanded generator expression in ${_keel_backend_rsp}")
    endif()
    if(KOVA_STATIC_TOOLCHAIN)
        set(_keel_rsp_validator "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py")
        execute_process(
            COMMAND "${Python3_EXECUTABLE}" "${_keel_rsp_validator}" --validate-static-response "${_keel_backend_rsp}"
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            RESULT_VARIABLE _keel_rsp_status OUTPUT_VARIABLE _keel_rsp_files ERROR_VARIABLE _keel_rsp_error
            OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_STRIP_TRAILING_WHITESPACE)
        if(NOT _keel_rsp_status STREQUAL "0")
            message(FATAL_ERROR "${_keel_rsp_error}")
        endif()
        string(REPLACE "\n" ";" _keel_rsp_files "${_keel_rsp_files}")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_rsp_validator}" ${_keel_rsp_files})
    endif()
    # The backend reads one optionally quoted linker argument per line.
    file(STRINGS "${_keel_backend_rsp}" _keel_backend_entries ENCODING UTF-8)
    set(_keel_skip_backend_entry OFF)
    foreach(_entry IN LISTS _keel_backend_entries)
        if(_entry STREQUAL "" OR _entry STREQUAL "\"\"")
            continue()
        endif()
        if(_entry MATCHES "^\"")
            separate_arguments(_argument UNIX_COMMAND "${_entry}")
            list(GET _argument 0 _entry)
        endif()
        if(_keel_skip_backend_entry)
            set(_keel_skip_backend_entry OFF)
        elseif(_entry MATCHES "^(-l|-L|-F|--library-path|-rpath|-rpath-link|-framework|-weak_framework)$")
            set(_keel_skip_backend_entry ON)
        elseif(NOT _entry MATCHES "^-" AND NOT (WIN32 AND _entry MATCHES "^/[A-Za-z][A-Za-z0-9_-]*(:|$)"))
            # Resolve relative paths from the bootstrap command's working directory.
            get_filename_component(_path "${_entry}" ABSOLUTE BASE_DIR "${CMAKE_CURRENT_SOURCE_DIR}")
            string(TOLOWER "${_entry}" _entry_lower)
            # Keep file dependencies even when restored after configure. On Windows,
            # a bare .lib name can come from the linker search path. Use an explicit
            # path to track a local .lib that is absent at configure time.
            if(NOT IS_DIRECTORY "${_path}" AND
               (EXISTS "${_path}" OR _entry MATCHES "[/\\\\]" OR
                (_entry_lower MATCHES "\\.(a|lib|o|obj|so(\\.[0-9]+)*|dylib|tbd|dll)$" AND
                 NOT (WIN32 AND _entry_lower MATCHES "\\.lib$"))))
                list(APPEND _keel_prebuilt_backend_inputs "${_path}")
            endif()
        endif()
    endforeach()
endif()
set(_keel_stage1_bootstrap_env
    "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}"
    "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}")
# Preserve the configure-time KEEL_GLOBAL_CACHE_DIR for builds run from another
# environment. When unset at configure time, cmake -E env inherits it at build time.
if(DEFINED ENV{KEEL_GLOBAL_CACHE_DIR})
    string(REPLACE ";" "\\;" _keel_global_cache_dir "$ENV{KEEL_GLOBAL_CACHE_DIR}")
    list(APPEND _keel_stage1_bootstrap_env "KEEL_GLOBAL_CACHE_DIR=${_keel_global_cache_dir}")
endif()
if(KEEL_CACHE_STAGE1_OBJECTS OR KEEL_PREBUILT_STAGE1_COMPILER OR
   (KOVA_PREBUILT_COMPILER AND NOT KEEL_BOOTSTRAP_BACKEND_RSP))
    # Use this build's compact and crypto archives alongside the new bridge.
    list(APPEND _keel_stage1_bootstrap_env "KEEL_RT_LIB=$<TARGET_FILE:keel_rt>")
endif()
if(KOVA_STATIC_TOOLCHAIN AND KOVA_MUSL_SYSROOT)
    list(APPEND _keel_stage1_bootstrap_env "KOVA_STATIC_TOOLCHAIN_SYSROOT=${KOVA_MUSL_SYSROOT}/lib")
endif()
set(_keel_seed_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-seed-bin")
set(_keel_seed_exe "${_keel_seed_dir}/kova-seed${CMAKE_EXECUTABLE_SUFFIX}")

if(KEEL_PREBUILT_STAGE1_COMPILER)
    message(STATUS "Using cached Stage-1 compiler: ${KEEL_PREBUILT_STAGE1_COMPILER}")
    list(APPEND _keel_stage1_bootstrap_env
        "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std" "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")
elseif(KOVA_BOOTSTRAP)
    if(NOT EXISTS "${KOVA_BOOTSTRAP}")
        message(FATAL_ERROR "KOVA_BOOTSTRAP does not point to an existing file: ${KOVA_BOOTSTRAP}")
    endif()
    set(_keel_stage1_bootstrap_command "${KOVA_BOOTSTRAP}")
    if(KOVA_BOOTSTRAP MATCHES "\\.py$")
        list(PREPEND _keel_stage1_bootstrap_command "${Python3_EXECUTABLE}")
    endif()
    set(_keel_stage1_bootstrap_dep "${KOVA_BOOTSTRAP}")
    message(STATUS "Bootstrapping Stage-1 with prebuilt kova: ${KOVA_BOOTSTRAP}")
else()
    if(NOT EXISTS "${KEEL_BOOTSTRAP_SEED}")
        message(FATAL_ERROR "KEEL_BOOTSTRAP_SEED does not point to an existing file: ${KEEL_BOOTSTRAP_SEED}")
    endif()
    set(_keel_stage1_bootstrap_command "${_keel_seed_exe}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        keel_stage_shared_bridge(_keel_seed_dll "${_keel_seed_dir}")
    endif()
    set(_keel_stage1_bootstrap_dep "${_keel_seed_exe}")
    # The checked-in seed predates multicall. Its bridge uses the boot helper
    # until the first compiler built from current sources can dispatch itself.
    set(_keel_seed_worker_env "KOVA_LLVM_BRIDGE_WORKER_EXE=$<TARGET_FILE:kova-seed-boot>")
    if(KOVA_STATIC_TOOLCHAIN AND KOVA_MUSL_SYSROOT)
        list(APPEND _keel_seed_worker_env "KOVA_BOOTSTRAP_LEGACY_SYSROOT=${KOVA_MUSL_SYSROOT}/lib")
    endif()
    message(STATUS "Bootstrapping Stage-1 from LLVM bitcode: ${KEEL_BOOTSTRAP_SEED}")
endif()

set(_keel_stage1_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-bin")
set(_keel_stage1_exe "${_keel_stage1_dir}/kova${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_runtime_compiler "${_keel_stage1_exe}")
set(_keel_bootstrap_link_rsp "${_keel_backend_rsp}")
if(NOT _keel_compiler_only AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    set(_keel_runtime_compiler "${_keel_stage1_dir}/kova-bootstrap${CMAKE_EXECUTABLE_SUFFIX}")
    set(_keel_bootstrap_link_rsp "${CMAKE_CURRENT_BINARY_DIR}/keel_bootstrap_libs.rsp")
endif()
set(_keel_public_alias "${CMAKE_CURRENT_BINARY_DIR}/kova${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_public_exe "${_keel_public_alias}")
set(_keel_public_copy_dep "${_keel_stage1_exe}")
set(_keel_compiler_only_bridge_install "")
if(_keel_compiler_only)
    keel_find_prebuilt_shared_bridge_runtime(
        _keel_compiler_only_bridge_source ${_keel_prebuilt_backend_inputs})
    if(_keel_compiler_only_bridge_source)
        get_filename_component(
            _keel_compiler_only_bridge_name "${_keel_compiler_only_bridge_source}" NAME)
        get_filename_component(_keel_public_dir "${_keel_public_exe}" DIRECTORY)
        set(_keel_compiler_only_bridge_dirs
            "${CMAKE_CURRENT_BINARY_DIR}" "${_keel_stage1_dir}" "${_keel_public_dir}")
        list(REMOVE_DUPLICATES _keel_compiler_only_bridge_dirs)
        set(_keel_compiler_only_bridge_files "")
        foreach(directory IN LISTS _keel_compiler_only_bridge_dirs)
            keel_stage_prebuilt_shared_bridge(
                bridge_file "${_keel_compiler_only_bridge_source}" "${directory}")
            list(APPEND _keel_compiler_only_bridge_files "${bridge_file}")
        endforeach()
        set(_keel_compiler_only_bridge_install
            "${_keel_stage1_dir}/${_keel_compiler_only_bridge_name}")
        add_custom_target(keel_stage_compiler_only_shared_bridge
            DEPENDS ${_keel_compiler_only_bridge_files})
    endif()
elseif(KEEL_SHARED_LLVM_BRIDGE)
    keel_stage_shared_bridge(_keel_stage1_dll "${_keel_stage1_dir}")
endif()
if((KOVA_USE_EXACT_DEPFILE OR KOVA_COMPILER_OBS_LITE) AND NOT _keel_compiler_only)
    # Ninja reserves the root-level kova node for the phony target on Unix.
    # Give self-hosted edges a tracked compiler file in a separate directory.
    set(_keel_public_dir "${CMAKE_CURRENT_BINARY_DIR}/self-hosted-bin")
    set(_keel_public_exe "${_keel_public_dir}/kova${CMAKE_EXECUTABLE_SUFFIX}")
    set(_keel_public_copy_dep "${_keel_public_exe}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        keel_stage_shared_bridge(_keel_public_dll "${_keel_public_dir}")
    endif()
endif()

function(keel_depfile_args depfile)
    set(depfile_arg "" PARENT_SCOPE)
    set(depfile_keyword "" PARENT_SCOPE)
    if(KOVA_USE_EXACT_DEPFILE)
        set(depfile_arg --emit-depfile "${depfile}" PARENT_SCOPE)
        set(depfile_keyword DEPFILE "${depfile}" PARENT_SCOPE)
    endif()
endfunction()

function(keel_source_membership_hash result)
    set(paths)
    foreach(path IN LISTS ARGN)
        if(NOT path MATCHES "\\.(kova|keel)$")
            continue()
        endif()
        file(RELATIVE_PATH relative "${CMAKE_CURRENT_SOURCE_DIR}" "${path}")
        list(APPEND paths "${relative}")
    endforeach()
    list(SORT paths)
    list(REMOVE_DUPLICATES paths)
    string(REPLACE ";" "\n" contents "${paths}")
    set(contents "${contents}\n")
    string(SHA256 hash "${contents}")
    set(${result} "${hash}" PARENT_SCOPE)
endfunction()

set(_keel_rewrite_depfile "${CMAKE_CURRENT_SOURCE_DIR}/cmake/rewrite_kova_depfile.py")
set(_keel_stage_source_membership_args)
set(_keel_bootstrap_depfile_arg)
set(_keel_bootstrap_depfile_keyword)
set(_keel_bootstrap_rewrite)
set(_keel_stage1_source_deps ${_keel_bootstrap_source_deps} ${_kova_rt_sources})
if(KOVA_USE_EXACT_DEPFILE)
    # Track source additions and removals even when all current prerequisites
    # in the import closure still exist.
    keel_source_membership_hash(_keel_stage_source_membership_hash
        ${_keel_stage1_sources} ${_keel_tier0_sources} ${_keel_shared_core_sources}
        ${_kova_rt_sources})
    set(_keel_stage_source_membership_args --membership-hash "${_keel_stage_source_membership_hash}")
    keel_source_membership_hash(_keel_harness_source_membership_hash
        ${_keel_stage1_sources} ${_keel_std_sources} ${_keel_shared_core_sources}
        ${_kova_rt_sources} ${_keel_extension_sources})
    set(_keel_harness_source_membership_args --membership-hash "${_keel_harness_source_membership_hash}")
    # The checked-in seed and compatibility wrappers may predate --emit-depfile.
    if(KOVA_BOOTSTRAP AND NOT KEEL_PREBUILT_STAGE1_COMPILER AND NOT KOVA_BOOTSTRAP MATCHES "\\.py$")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${KOVA_BOOTSTRAP}")
        execute_process(COMMAND "${KOVA_BOOTSTRAP}" --help
            RESULT_VARIABLE _keel_bootstrap_help_status OUTPUT_VARIABLE _keel_bootstrap_help
            ERROR_QUIET TIMEOUT 5)
        if(_keel_bootstrap_help_status STREQUAL "0" AND _keel_bootstrap_help MATCHES "--emit-depfile")
            set(_keel_bootstrap_exact_depfile ON)
            set(_keel_stage1_source_deps "${_keel_stage1_entry}" "${_keel_rewrite_depfile}")
            keel_depfile_args("${_keel_stage1_exe}.d")
            set(_keel_bootstrap_depfile_arg ${depfile_arg})
            set(_keel_bootstrap_depfile_keyword ${depfile_keyword})
            set(_keel_bootstrap_rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
                ${_keel_stage_source_membership_args} "${_keel_stage1_exe}.d" "${_keel_stage1_exe}")
        endif()
    endif()
endif()

if(NOT _keel_compiler_only AND _keel_musl_triple)
    # Select the statically bound TLS object before the general runtime archive.
    if(_keel_static_aws_lc)
        set(_keel_crypto_license AWS-LC.txt)
        set(_keel_packaged_crypto_license AWS-LC.txt)
        file(REMOVE "${CMAKE_CURRENT_BINARY_DIR}/OpenSSL-LICENSE.txt")
    else()
        set(_keel_crypto_license OpenSSL.txt)
        set(_keel_packaged_crypto_license OpenSSL-LICENSE.txt)
        file(REMOVE "${CMAKE_CURRENT_BINARY_DIR}/AWS-LC.txt")
    endif()
    configure_file("${_keel_static_sdk_root}/share/licenses/${_keel_crypto_license}"
        "${_keel_packaged_crypto_license}" COPYONLY)
    install(FILES "${CMAKE_CURRENT_BINARY_DIR}/${_keel_packaged_crypto_license}" DESTINATION share/licenses)
    add_library(keel_rt_tls_static STATIC runtime/native/rt_tls_dyn.c runtime/native/rt_tls_sansio.c runtime/native/rt_tls_os_roots.c)
    target_include_directories(keel_rt_tls_static PRIVATE runtime/abi/include)
    target_compile_definitions(keel_rt_tls_static PRIVATE _GNU_SOURCE)
    if(_keel_static_aws_lc)
        target_compile_definitions(keel_rt_tls_static PRIVATE KEEL_TLS_STATIC_AWS_LC)
        target_include_directories(keel_rt_tls_static SYSTEM PRIVATE "${_keel_static_sdk_include}")
    else()
        target_compile_definitions(keel_rt_tls_static PRIVATE KEEL_TLS_STATIC_OPENSSL)
    endif()
    target_compile_options(keel_rt_tls_static PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden
        ${_keel_rt_atomic_flags})
    keel_enable_warnings(keel_rt_tls_static)
    target_link_libraries(keel_rt_tls_static PUBLIC "${_keel_static_ssl}" "${_keel_static_crypto}")
    set(_keel_static_tls_target keel_rt_tls_static)
    set(_keel_static_tls_inputs "$<TARGET_FILE:keel_rt_tls_static>" "${_keel_static_ssl}" "${_keel_static_crypto}")
    foreach(_lib IN LISTS _keel_static_tls_inputs)
        list(APPEND _keel_obsd_tls_args "--link-lib=${_lib}")
    endforeach()
endif()

set(_kova_native_debug_os_roots
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/debug/c_abi_exports.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/os/c_abi_exports.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/host/os_c_abi_exports.kova")
set(_kova_native_debug_os_launch)

if(NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    # The old bitcode seed predates the Kova wait exports. Its private link
    # inputs also satisfy COFF's eager resolution in the LLVM worker.
    add_library(keel_seed_wait_stubs OBJECT
        bootstrap/seed_wait_stubs.c bootstrap/seed_carrier_wait_stubs.c
        bootstrap/seed_udp_stubs.c)
    target_include_directories(keel_seed_wait_stubs PRIVATE runtime/abi/include)
    set(_keel_seed_causal_inputs)
    if(NOT KEEL_PREBUILT_RUNTIME_DIR OR KEEL_BOOTSTRAP_FROM_SEED OR NOT KEEL_PREBUILT_STAGE1_COMPILER)
        add_library(keel_seed_causal_stubs OBJECT bootstrap/seed_causal_stubs.c)
        target_include_directories(keel_seed_causal_stubs PRIVATE runtime/abi/include runtime/native)
        set(_keel_seed_causal_inputs "$<TARGET_OBJECTS:keel_seed_causal_stubs>")
    endif()
    set(_keel_seed_cold_inputs)
    set(_keel_seed_mem_inputs)
    set(_keel_seed_cancel_inputs)
    set(_keel_seed_sched_inputs)
    set(_keel_seed_debug_os_inputs)
    set(_keel_seed_io_inputs)
    set(_keel_seed_fs_cache_inputs)
    if(NOT KEEL_PREBUILT_RUNTIME_DIR OR KEEL_BOOTSTRAP_FROM_SEED OR NOT KEEL_PREBUILT_STAGE1_COMPILER)
        add_library(keel_seed_cold_stubs OBJECT bootstrap/seed_cold_stubs.c)
        target_include_directories(keel_seed_cold_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_cold_inputs "$<TARGET_OBJECTS:keel_seed_cold_stubs>")
        add_library(keel_seed_mem_stubs OBJECT bootstrap/seed_mem_stubs.c)
        target_include_directories(keel_seed_mem_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_mem_inputs "$<TARGET_OBJECTS:keel_seed_mem_stubs>")
        add_library(keel_seed_cancel_stubs OBJECT bootstrap/seed_cancel_stubs.c)
        target_include_directories(keel_seed_cancel_stubs PRIVATE runtime/abi/include runtime/native)
        set(_keel_seed_cancel_inputs "$<TARGET_OBJECTS:keel_seed_cancel_stubs>")
        add_library(keel_seed_sched_stubs OBJECT bootstrap/seed_sched_stubs.c)
        target_include_directories(keel_seed_sched_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_sched_inputs "$<TARGET_OBJECTS:keel_seed_sched_stubs>")
        add_library(keel_seed_io_stubs OBJECT bootstrap/seed_io_stubs.c)
        target_include_directories(keel_seed_io_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_io_inputs "$<TARGET_OBJECTS:keel_seed_io_stubs>")
        # Both the portable seed and the pinned SDK predate the current rt.*
        # modules. Use private shims until the new compiler can emit their ABIs.
        add_library(keel_seed_debug_os_stubs OBJECT bootstrap/seed_debug_os_stubs.c)
        target_include_directories(keel_seed_debug_os_stubs PRIVATE runtime/abi/include runtime/native)
        set(_keel_seed_debug_os_inputs "$<TARGET_OBJECTS:keel_seed_debug_os_stubs>")
        add_library(keel_seed_fs_cache_stubs OBJECT bootstrap/seed_fs_cache_stubs.c)
        target_include_directories(keel_seed_fs_cache_stubs PRIVATE runtime/abi/include runtime/native)
        set(_keel_seed_fs_cache_inputs "$<TARGET_OBJECTS:keel_seed_fs_cache_stubs>")
    endif()
    if(NOT _keel_runtime_compiler STREQUAL _keel_stage1_exe)
        if(NOT KEEL_PREBUILT_RUNTIME_DIR OR KEEL_BOOTSTRAP_FROM_SEED OR NOT KEEL_PREBUILT_STAGE1_COMPILER)
            add_library(keel_seed_net_stubs OBJECT runtime/native/kova_pal_net.c)
            target_compile_definitions(keel_seed_net_stubs PRIVATE KOVA_BOOTSTRAP_NET_STUBS)
            target_include_directories(keel_seed_net_stubs PRIVATE runtime/abi/include)
            set(_keel_seed_net_inputs "$<TARGET_OBJECTS:keel_seed_net_stubs>")
        endif()
        # The portable seed imports the capability ABI before it can emit the Kova core.
        add_library(keel_bootstrap_wait_core STATIC
            $<TARGET_OBJECTS:keel_seed_wait_stubs>
            ${_keel_seed_causal_inputs}
            ${_keel_seed_cold_inputs}
            ${_keel_seed_mem_inputs}
            ${_keel_seed_cancel_inputs}
            ${_keel_seed_net_inputs}
            ${_keel_seed_sched_inputs}
            ${_keel_seed_io_inputs}
            ${_keel_seed_debug_os_inputs}
            bootstrap/seed_core_compat.c
            bootstrap/seed_sim_stubs.c
            ${_keel_seed_fs_cache_inputs}
            ${_kova_seed_type_sources})
        target_include_directories(keel_bootstrap_wait_core PRIVATE runtime/abi/include)
        target_compile_options(keel_bootstrap_wait_core PRIVATE ${_keel_rt_atomic_flags})
        if(MSVC)
            target_compile_options(keel_bootstrap_wait_core PRIVATE /experimental:c11atomics)
        endif()
    endif()
    add_executable(kova-seed-boot bootstrap/boot_from_bc.c $<TARGET_OBJECTS:keel_seed_wait_stubs>
        ${_keel_seed_causal_inputs} ${_keel_seed_cold_inputs} ${_keel_seed_mem_inputs}
        ${_keel_seed_cancel_inputs} ${_keel_seed_sched_inputs} ${_keel_seed_io_inputs}
        ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs})
    target_link_libraries(kova-seed-boot PRIVATE ${_keel_static_tls_target} keel_llvm_bridge keel_rt)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        target_sources(kova-seed-boot PRIVATE bootstrap/seed_flight_compat.c)
        if(TARGET keel_bootstrap_wait_core)
            target_sources(keel_bootstrap_wait_core PRIVATE bootstrap/seed_flight_compat.c)
        endif()
    endif()
    if(TARGET keel_bootstrap_wait_core)
        target_link_libraries(kova-seed-boot PRIVATE keel_bootstrap_wait_core)
    else()
        # Cached Stage-1 skips the bootstrap archive, but keel_rt still needs its core ABI.
        target_sources(kova-seed-boot PRIVATE bootstrap/seed_core_compat.c bootstrap/seed_sim_stubs.c)
        target_include_directories(kova-seed-boot PRIVATE runtime/abi/include)
        target_compile_options(kova-seed-boot PRIVATE ${_keel_rt_atomic_flags})
    endif()
    if(NOT KOVA_STATIC_TOOLCHAIN)
        if(APPLE)
            if(KEEL_LAZY_LLVM_BRIDGE)
                target_link_options(kova-seed-boot PRIVATE -Wl,-dead_strip -Wl,-dead_strip_dylibs)
            else()
                target_link_options(kova-seed-boot PRIVATE -Wl,-dead_strip)
            endif()
        elseif(UNIX)
            target_link_options(kova-seed-boot PRIVATE -Wl,--gc-sections)
        endif()
    endif()
    if(WIN32)
        # COFF bootstrap extracts only the two UDS compatibility functions.
        # The observation VM lives in a separate member used after Stage-1.
        target_link_libraries(kova-seed-boot PRIVATE keel_rt_obs_uds)
        if(MSVC)
            # This helper also runs LLVM codegen for the portable seed.
            target_link_options(kova-seed-boot PRIVATE /STACK:33554432)
        endif()
    endif()
    keel_enable_warnings(kova-seed-boot)
    keel_apply_host_link_options(kova-seed-boot)

    if(KEEL_PREBUILT_STAGE1_COMPILER)
        # gen_backend_rsp.py reads the generated link line. It only needs the
        # linker inputs to exist when Stage-1 itself is already available.
        set_property(TARGET kova-seed-boot PROPERTY EXCLUDE_FROM_ALL TRUE)
        set(_keel_backend_link_deps keel_llvm_bridge keel_rt ${_keel_static_tls_target}
            "${CMAKE_CURRENT_BINARY_DIR}/CMakeCache.txt" "${CMAKE_CURRENT_LIST_FILE}")
        if(TARGET keel_rt_obs_uds)
            list(APPEND _keel_backend_link_deps keel_rt_obs_uds)
        endif()
    else()
        set(_keel_backend_link_deps kova-seed-boot)
    endif()

    set(_keel_gen_rsp_linkage_args "")
    if(KOVA_STATIC_TOOLCHAIN)
        list(APPEND _keel_gen_rsp_linkage_args
            --static-toolchain
            "--llvm-lib-dir=${LLVM_LIBRARY_DIRS}"
            "--musl-sysroot=${KOVA_MUSL_SYSROOT}")
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        list(APPEND _keel_gen_rsp_linkage_args --shared-bridge)
        if(_keel_bridge_rpath_dir)
            list(APPEND _keel_gen_rsp_linkage_args "--bridge-dir=${_keel_bridge_rpath_dir}")
        endif()
    endif()
    if(TARGET keel_bootstrap_wait_core)
        list(APPEND _keel_gen_rsp_linkage_args "--bootstrap-archive=$<TARGET_FILE:keel_bootstrap_wait_core>")
        list(APPEND _keel_backend_link_deps keel_bootstrap_wait_core)
        set(_keel_bootstrap_rsp_output "${_keel_bootstrap_link_rsp}")
    endif()
    add_custom_command(
        OUTPUT "${_keel_backend_rsp}" ${_keel_bootstrap_rsp_output}
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_BINARY_DIR}" "${CMAKE_C_COMPILER}"
                "--msvc-runtime=${_keel_msvc_runtime}"
                ${_keel_gen_rsp_linkage_args}
        DEPENDS ${_keel_backend_link_deps} ${_keel_static_tls_inputs}
            keel_rt_compact keel_crypto_rt scripts/gen_backend_rsp.py
        VERBATIM
        COMMENT "Extracting linker inputs from kova-seed-boot"
    )
endif()

if(KEEL_CACHE_STAGE1_OBJECTS OR TARGET keel_bootstrap_wait_core
   OR (KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_PREBUILT_STAGE1_COMPILER))
    set(_keel_seed_link_before "")
    set(_keel_seed_link_after "")
    if(APPLE)
        if(_keel_macos_sdk)
            list(APPEND _keel_seed_link_before -syslibroot "${_keel_macos_sdk}")
        endif()
        if(KEEL_LAZY_LLVM_BRIDGE)
            list(APPEND _keel_seed_link_before -dead_strip -dead_strip_dylibs -stack_size 0x2000000)
        else()
            list(APPEND _keel_seed_link_before -dead_strip -stack_size 0x2000000)
        endif()
        list(APPEND _keel_seed_link_after -lSystem)
    elseif(WIN32)
        list(APPEND _keel_seed_link_before /subsystem:console /OPT:REF /STACK:33554432)
        set(_keel_seed_lib_dirs "$ENV{LIB}")
        foreach(_lib_dir IN LISTS _keel_seed_lib_dirs)
            list(APPEND _keel_seed_link_before "/libpath:${_lib_dir}")
        endforeach()
        # Keep this list quoted in commands so CMake evaluates the expressions
        # before COMMAND_EXPAND_LISTS splits the resulting linker arguments.
        list(APPEND _keel_seed_link_after
            "$<IF:${_keel_win_crt_static},libcmt,msvcrt>${_keel_win_crt_suffix}.lib"
            "$<${_keel_win_crt_static}:lib>vcruntime${_keel_win_crt_suffix}.lib"
            "$<${_keel_win_crt_static}:lib>ucrt${_keel_win_crt_suffix}.lib"
            legacy_stdio_definitions.lib kernel32.lib ws2_32.lib bcrypt.lib synchronization.lib)
    else()
        if(KOVA_STATIC_TOOLCHAIN)
            set(_keel_seed_crt_dir "${KOVA_MUSL_SYSROOT}/lib")
            set(_keel_crt1.o "${_keel_seed_crt_dir}/crt1.o")
            set(_keel_crti.o "${_keel_seed_crt_dir}/crti.o")
            set(_keel_crtn.o "${_keel_seed_crt_dir}/crtn.o")
            list(APPEND _keel_seed_link_before -Bstatic --no-dynamic-linker --eh-frame-hdr --gc-sections
                -z stack-size=33554432 "${_keel_crt1.o}" "${_keel_crti.o}")
            list(APPEND _keel_seed_link_after "-L${_keel_seed_crt_dir}" -lc "${_keel_crtn.o}")
        else()
            foreach(_crt IN ITEMS Scrt1.o crti.o crtn.o)
                execute_process(COMMAND "${CMAKE_C_COMPILER}" "-print-file-name=${_crt}"
                    OUTPUT_VARIABLE "_keel_${_crt}" OUTPUT_STRIP_TRAILING_WHITESPACE
                    COMMAND_ERROR_IS_FATAL ANY)
                if(NOT EXISTS "${_keel_${_crt}}")
                    message(FATAL_ERROR "Cannot locate ${_crt} for the native seed linker")
                endif()
            endforeach()
            get_filename_component(_keel_seed_crt_dir "${_keel_Scrt1.o}" DIRECTORY)
            if(CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
                set(_keel_seed_loader /lib/ld-linux-aarch64.so.1)
            else()
                set(_keel_seed_loader /lib64/ld-linux-x86-64.so.2)
            endif()
            list(APPEND _keel_seed_link_before -pie --eh-frame-hdr --gc-sections
                -dynamic-linker "${_keel_seed_loader}" "${_keel_Scrt1.o}" "${_keel_crti.o}")
            list(APPEND _keel_seed_link_after "-L${_keel_seed_crt_dir}" -ldl -lc "${_keel_crtn.o}")
        endif()
    endif()
endif()

if(KEEL_CACHE_STAGE1_OBJECTS)
    # The harness and scalar compiler can run together once kova is linked.
    set_property(GLOBAL APPEND PROPERTY JOB_POOLS keel_stage1_compile=2)
else()
    # Bound peak RAM for ordinary local builds.
    set_property(GLOBAL APPEND PROPERTY JOB_POOLS keel_stage1_compile=1)
endif()
if(KEEL_CACHE_STAGE1_OBJECTS OR TARGET keel_bootstrap_wait_core)
    if(KEEL_PREBUILT_STAGE1_OBJECTS)
        file(GLOB _keel_restored_stage1_object LIST_DIRECTORIES FALSE CONFIGURE_DEPENDS
            "${KEEL_PREBUILT_STAGE1_OBJECTS}/kova.o")
        if(_keel_restored_stage1_object)
            set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_restored_stage1_object}")
            file(SHA256 "${_keel_restored_stage1_object}" _keel_restored_stage1_digest)
            set(_keel_restored_stage1_stamp "${CMAKE_CURRENT_BINARY_DIR}/stage1-object.sha256")
            file(CONFIGURE OUTPUT "${_keel_restored_stage1_stamp}"
                CONTENT "${_keel_restored_stage1_digest}\n" @ONLY)
        endif()
    endif()
    set(_keel_stage1_compile_deps ${_keel_bootstrap_source_deps} ${_kova_rt_sources}
        "${CMAKE_CURRENT_LIST_FILE}")
    set(_keel_ci_cache_helper "${CMAKE_CURRENT_SOURCE_DIR}/scripts/ci_cache_helper.py")

    function(keel_link_stage1 output name)
        cmake_parse_arguments(STAGE1 "OPTIMIZED;CGU_ARCHIVE;BOOTSTRAP_OBJECT;LINK_RUNTIME_CORE"
            "STAGED_SOURCES;BACKEND_RSP;RELINK_OBJECT"
            "ENV;COMPILE;PREPARE;LINK_INPUTS;DEPENDS" ${ARGN})
        if(NOT STAGE1_BACKEND_RSP)
            set(STAGE1_BACKEND_RSP "${_keel_backend_rsp}")
        endif()
        set(stats "${Python3_EXECUTABLE}" "${_keel_ci_cache_helper}" cache-stats --artifact "${name}")
        set(prelink "")
        get_filename_component(directory "${output}" DIRECTORY)
        if(STAGE1_CGU_ARCHIVE)
            set(filename "${name}.a")
            set(object "${directory}/${filename}")
            if(APPLE)
                set(link_objects -force_load "${object}")
            elseif(WIN32)
                set(link_objects "/WHOLEARCHIVE:${object}")
            else()
                set(link_objects --whole-archive "${object}" --no-whole-archive)
            endif()
        else()
            set(filename "${name}.o")
            set(object "${directory}/${filename}")
            if(STAGE1_RELINK_OBJECT)
                set(object "${STAGE1_RELINK_OBJECT}")
            endif()
            set(link_objects "${object}")
        endif()
        set(link_mode "")
        if(STAGE1_BOOTSTRAP_OBJECT)
            # Preserve the cache artifact name. The checked-in seed and older
            # SDKs emit a single object even when archive retention is requested.
            # Select whole-archive linking from the actual output format.
            set(link_mode --bootstrap-link-input "${object}")
        endif()
        set(input_stamp "")
        if(name STREQUAL "kova")
            set(input "${_keel_restored_stage1_object}")
            set(input_stamp "${_keel_restored_stage1_stamp}")
        elseif(KEEL_PREBUILT_STAGE1_OBJECTS AND EXISTS "${KEEL_PREBUILT_STAGE1_OBJECTS}/${filename}")
            set(input "${KEEL_PREBUILT_STAGE1_OBJECTS}/${filename}")
        else()
            set(input "")
        endif()
        if(STAGE1_RELINK_OBJECT)
            set(prelink --prelink-hit)
        elseif(input)
            set(prelink --prelink-hit)
            add_custom_command(OUTPUT "${object}"
                COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
                COMMAND "${CMAKE_COMMAND}" -E copy "${input}" "${object}"
                DEPENDS "${input}" ${input_stamp}
                VERBATIM
                COMMENT "Restoring Stage-1 object ${name}")
        else()
            set(prepare "")
            if(STAGE1_PREPARE)
                set(prepare COMMAND ${STAGE1_PREPARE})
            endif()
            set(temporary "${directory}/compile-${name}${CMAKE_EXECUTABLE_SUFFIX}")
            set(compile_deps ${_keel_stage1_compile_deps})
            set(membership_args ${_keel_stage_source_membership_args})
            if(STAGE1_STAGED_SOURCES)
                list(APPEND compile_deps ${_keel_std_sources} ${_keel_extension_sources})
                set(membership_args ${_keel_harness_source_membership_args})
            endif()
            set(depfile_arg)
            set(depfile_keyword)
            set(rewrite)
            list(GET STAGE1_COMPILE 0 compiler)
            if(KOVA_USE_EXACT_DEPFILE AND (compiler STREQUAL _keel_public_exe OR _keel_bootstrap_exact_depfile))
                keel_depfile_args("${object}.d")
                set(compile_deps "${CMAKE_CURRENT_LIST_FILE}" "${_keel_rewrite_depfile}"
                    "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs})
                if(compiler STREQUAL _keel_public_exe)
                    list(APPEND compile_deps kova_rt_core)
                else()
                    list(APPEND compile_deps "${_keel_stage1_entry}")
                endif()
                set(rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
                    ${membership_args} "${object}.d" "${object}")
                if(STAGE1_STAGED_SOURCES)
                    list(APPEND rewrite --staged "${STAGE1_STAGED_SOURCES}" ${_keel_stage1_test_fixtures})
                endif()
            endif()
            add_custom_command(OUTPUT "${object}"
                COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
                ${prepare}
                COMMAND ${_keel_stage1_bootstrap_env} ${STAGE1_ENV}
                    ${stats} --action compile -- ${STAGE1_COMPILE} -o "${temporary}" "--keep-obj=${object}"
                    ${depfile_arg}
                ${rewrite}
                COMMAND "${CMAKE_COMMAND}" -E rm -f "${temporary}"
                DEPENDS ${compile_deps} ${STAGE1_DEPENDS} "${_keel_ci_cache_helper}"
                ${depfile_keyword}
                WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
                JOB_POOL keel_stage1_compile
                COMMAND_EXPAND_LISTS
                VERBATIM
                COMMENT "Compiling Stage-1 object ${name}")
        endif()
        set(compact "")
        if(STAGE1_OPTIMIZED)
            set(compact "$<$<NOT:$<CONFIG:Debug>>:$<TARGET_FILE:keel_rt_compact>>")
        endif()
        set(runtime_core_args "")
        set(runtime_core_dep "")
        if(STAGE1_LINK_RUNTIME_CORE)
            # The response file supplies the first keel_rt scan. Scan it again
            # for native references introduced by kova_rt_core on ELF.
            set(runtime_core_args "$<TARGET_FILE:kova_rt_core>")
            if(NOT APPLE AND NOT WIN32)
                list(APPEND runtime_core_args "$<TARGET_FILE:keel_rt>")
            endif()
            set(runtime_core_dep kova_rt_core)
        endif()
        add_custom_command(OUTPUT "${output}"
            COMMAND ${_keel_stage1_bootstrap_env} ${stats} --action link ${prelink} ${link_mode} --
                "$<TARGET_FILE:kova-seed-boot>" --link-object "${output}"
                ${_keel_seed_link_before} ${link_objects} ${compact} ${STAGE1_LINK_INPUTS} "@${STAGE1_BACKEND_RSP}"
                ${runtime_core_args} "$<TARGET_FILE:keel_crypto_rt>" "${_keel_seed_link_after}"
            DEPENDS "${object}" kova-seed-boot "${STAGE1_BACKEND_RSP}" keel_rt_compact keel_crypto_rt
                ${runtime_core_dep} ${STAGE1_LINK_INPUTS} "${_keel_ci_cache_helper}"
            COMMAND_EXPAND_LISTS
            VERBATIM
            COMMENT "Linking Stage-1 executable ${name}")
    endfunction()
endif()

if(KEEL_PREBUILT_STAGE1_COMPILER)
    keel_stage_cached_file("${KEEL_PREBUILT_STAGE1_COMPILER}" "${_keel_stage1_exe}")
else()
set(_keel_stage1_debug_opt --opt=0)
if(NOT KEEL_BOOTSTRAP_BACKEND_RSP OR (_keel_compiler_only AND NOT KOVA_BOOTSTRAP MATCHES "\\.py$"))
    # The compiler-only path gets the backend and runtime from its response
    # file. Build only the private compatibility archive for the staged code.
    if(_keel_compiler_only)
        enable_language(C)
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
            set(_keel_rt_atomic_flags -mno-outline-atomics)
        endif()
    endif()
    set(_keel_seed_context_source "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_context_compat.c")
    add_library(keel_seed_context_compat STATIC "${_keel_seed_context_source}")
    set_target_properties(keel_seed_context_compat PROPERTIES C_STANDARD 11 C_STANDARD_REQUIRED ON)
    target_include_directories(keel_seed_context_compat PRIVATE runtime/abi/include)
    target_compile_options(keel_seed_context_compat PRIVATE ${_keel_rt_atomic_flags})
    if(MSVC)
        target_compile_options(keel_seed_context_compat PRIVATE /experimental:c11atomics)
    endif()
    keel_enable_warnings(keel_seed_context_compat)
    set(_keel_seed_context_lib "$<TARGET_FILE:keel_seed_context_compat>")
    set(_keel_seed_context_option "--link-lib=${_keel_seed_context_lib}")
endif()
set(_keel_bootstrap_std_dir "${CMAKE_CURRENT_SOURCE_DIR}/std")
set(_keel_bootstrap_source_root "${CMAKE_CURRENT_SOURCE_DIR}")
set(_keel_bootstrap_entry "${_keel_stage1_entry}")
set(_keel_bootstrap_std_dep)
set(_kova_bootstrap_compiler_version)
if(KOVA_BOOTSTRAP AND NOT KEEL_BOOTSTRAP_FROM_SEED AND NOT KOVA_BOOTSTRAP MATCHES "\\.py$"
   AND EXISTS "${KOVA_BOOTSTRAP}")
    execute_process(COMMAND "${KOVA_BOOTSTRAP}" --version
        OUTPUT_VARIABLE _kova_bootstrap_version_output
        ERROR_QUIET)
    string(REGEX MATCH "[0-9]+\\.[0-9]+\\.[0-9]+" _kova_bootstrap_compiler_version
        "${_kova_bootstrap_version_output}")
endif()
if(NOT KOVA_BOOTSTRAP MATCHES "\\.py$"
   AND NOT (KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_GREATER_EQUAL "0.5.0")
   AND NOT (_kova_bootstrap_compiler_version VERSION_GREATER_EQUAL "0.5.0"))
    # The bootstrap compilers only need the shared memory managers in std.mem.
    # Stage the subset supported by their provider contracts and loader.
    set(_keel_bootstrap_inputs "${CMAKE_CURRENT_BINARY_DIR}/stage0-sources")
    set(_keel_bootstrap_prepare_args)
    set(_keel_bootstrap_seed_outputs)
    if(KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_LESS "0.5.0")
        list(APPEND _keel_bootstrap_prepare_args --portable-seed)
        list(APPEND _keel_bootstrap_seed_outputs "${_keel_bootstrap_inputs}/core/atomic.kova")
    else()
        # Keep outputs separate when reconfiguring between bootstrap modes.
        set(_keel_bootstrap_inputs "${CMAKE_CURRENT_BINARY_DIR}/stage0-sources-native")
    endif()
    # Stage-0 resolves rt.* from KEEL_INSTALLED_ROOT when it contains std/.
    set(_keel_bootstrap_source_root "${_keel_bootstrap_inputs}")
    set(_keel_bootstrap_std_dir "${_keel_bootstrap_inputs}/std")
    set(_keel_bootstrap_entry "${_keel_bootstrap_inputs}/${_keel_stage1_entry}")
    keel_source_path(_keel_bootstrap_mem "${CMAKE_CURRENT_SOURCE_DIR}/std/mem/mem")
    get_filename_component(_keel_bootstrap_mem_name "${_keel_bootstrap_mem}" NAME)
    set(_keel_bootstrap_std_dep "${_keel_bootstrap_std_dir}/mem/${_keel_bootstrap_mem_name}")
    add_custom_command(
        OUTPUT "${_keel_bootstrap_std_dep}"
        BYPRODUCTS ${_keel_bootstrap_seed_outputs}
                   "${_keel_bootstrap_inputs}/runtime/atomic.kova"
                   "${_keel_bootstrap_inputs}/rt/atomic.kova"
                   "${_keel_bootstrap_entry}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/cmake/prepare_stage0_std.py"
                "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_bootstrap_inputs}"
                "${_keel_bootstrap_mem_name}" ${_keel_bootstrap_prepare_args}
        # Native staging replaces the whole directory (including bin/kova)
        # but copy2 preserves mem.kova's old mtime. Refresh the primary
        # output so Ninja restat cannot prune re-staging and compilation.
        COMMAND "${CMAKE_COMMAND}" -E touch_nocreate "${_keel_bootstrap_std_dep}"
        DEPENDS ${_keel_bootstrap_source_deps} ${_kova_rt_sources}
                cmake/prepare_stage0_std.py cmake/seed_fetch.py cmake/stage0_std.zip bootstrap/stage0_atomic.kova
        VERBATIM
        COMMENT "Preparing the Stage-0 standard library")
    if(KOVA_BOOTSTRAP)
        # Retired bundled annotations are accepted only inside the running
        # compiler's distribution, which must contain the staged sources.
        set(_keel_bootstrap_bin "${_keel_bootstrap_inputs}/bin")
        set(_keel_staged_bootstrap "${_keel_bootstrap_bin}/kova${CMAKE_EXECUTABLE_SUFFIX}")
        get_filename_component(_keel_original_bootstrap_dir "${KOVA_BOOTSTRAP}" DIRECTORY)
        set(_keel_bootstrap_bridge
            "${_keel_original_bootstrap_dir}/${CMAKE_SHARED_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
        if(EXISTS "${_keel_original_bootstrap_dir}/libkova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
            set(_keel_bootstrap_bridge "${_keel_original_bootstrap_dir}/libkova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
        endif()
        set(_keel_bootstrap_bridge_command)
        set(_keel_bootstrap_bridge_output)
        set(_keel_bootstrap_bridge_dep)
        if(EXISTS "${_keel_bootstrap_bridge}")
            get_filename_component(_keel_bootstrap_bridge_name "${_keel_bootstrap_bridge}" NAME)
            set(_keel_bootstrap_bridge_output "${_keel_bootstrap_bin}/${_keel_bootstrap_bridge_name}")
            set(_keel_bootstrap_bridge_command COMMAND "${CMAKE_COMMAND}" -E copy
                "${_keel_bootstrap_bridge}" "${_keel_bootstrap_bridge_output}")
            set(_keel_bootstrap_bridge_dep "${_keel_bootstrap_bridge}")
        endif()
        add_custom_command(OUTPUT "${_keel_staged_bootstrap}" ${_keel_bootstrap_bridge_output}
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_bootstrap_bin}"
            COMMAND "${CMAKE_COMMAND}" -E copy "${KOVA_BOOTSTRAP}" "${_keel_staged_bootstrap}"
            ${_keel_bootstrap_bridge_command}
            DEPENDS "${KOVA_BOOTSTRAP}" "${_keel_bootstrap_std_dep}" ${_keel_bootstrap_bridge_dep}
            VERBATIM
            COMMENT "Staging the prebuilt compiler with its bootstrap sources")
        set(_keel_stage1_bootstrap_command "${_keel_staged_bootstrap}")
        list(APPEND _keel_stage1_bootstrap_dep "${_keel_staged_bootstrap}" ${_keel_bootstrap_bridge_output})
    endif()
endif()
set(_keel_bootstrap_std_env
    "KEEL_INSTALLED_ROOT=${_keel_bootstrap_source_root}"
    "KOVA_STD_DIR=${_keel_bootstrap_std_dir}" "KEEL_STD_DIR=${_keel_bootstrap_std_dir}")
if(NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    list(APPEND _keel_bootstrap_std_env "KEEL_RT_LIB=$<TARGET_FILE:keel_rt>")
endif()
if(KEEL_BOOTSTRAP_FROM_SEED)
    if(UNIX)
        # The portable seed emits suspension attributes after debug metadata.
        # O2 omits that metadata until the current compiler takes over.
        set(_keel_stage1_debug_opt --opt=2)
    endif()
    set(_keel_seed_obj "${_keel_seed_dir}/seed.o")
    set(_keel_verified_seed "${_keel_seed_dir}/verified-seed.bc")
    add_custom_command(
        OUTPUT "${_keel_seed_exe}"
        BYPRODUCTS "${_keel_seed_obj}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_seed_dir}"
        COMMAND "${Python3_EXECUTABLE}" "${_kova_seed_fetcher}" --manifest "${KOVA_BOOTSTRAP_SEED_MANIFEST}"
                --verify-file "${KEEL_BOOTSTRAP_SEED}" --output "${_keel_verified_seed}"
        # O2 stack-slot coloring keeps the seed compiler within worker-stack bounds
        # across platforms and speeds up cold-seed bootstrap.
        COMMAND "$<TARGET_FILE:kova-seed-boot>" "${_keel_verified_seed}" "${_keel_seed_exe}" "${_keel_seed_obj}"
                --opt=2 --
                ${_keel_seed_link_before} "${_keel_seed_obj}" $<TARGET_OBJECTS:keel_seed_wait_stubs>
                ${_keel_seed_mem_inputs} ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs}
                "${_keel_seed_context_lib}"
                "@${_keel_bootstrap_link_rsp}" "${_keel_seed_link_after}"
        DEPENDS kova-seed-boot "${_keel_seed_context_lib}" $<TARGET_OBJECTS:keel_seed_wait_stubs>
                ${_keel_seed_mem_inputs} ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs}
                "${KEEL_BOOTSTRAP_SEED}" "${KOVA_BOOTSTRAP_SEED_MANIFEST}" "${_kova_seed_fetcher}"
                "${_keel_bootstrap_link_rsp}" ${_keel_seed_dll}
        COMMAND_EXPAND_LISTS
        VERBATIM
        COMMENT "Materializing Stage-1 from portable LLVM bitcode"
    )
    set(_keel_stage1_bootstrap_message "Bootstrapping self-hosted kova from the Stage-1 seed")
else()
    set(_keel_stage1_bootstrap_message "Bootstrapping the self-hosted kova")
endif()
if(KEEL_CACHE_STAGE1_OBJECTS OR TARGET keel_bootstrap_wait_core)
    keel_link_stage1("${_keel_runtime_compiler}" kova OPTIMIZED BOOTSTRAP_OBJECT
        BACKEND_RSP "${_keel_bootstrap_link_rsp}"
        ENV
            ${_keel_bootstrap_std_env}
            "KEEL_BACKEND_RSP=${_keel_bootstrap_link_rsp}"
            "KEEL_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
            "$<$<CONFIG:Debug>:KEEL_CGU_JOBS=1>"
            "KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1" ${_keel_seed_worker_env}
        COMPILE ${_keel_stage1_bootstrap_command} build "${_keel_bootstrap_entry}"
            --self-link ${_keel_seed_context_option}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
        LINK_INPUTS ${_keel_seed_context_lib} ${_keel_seed_fs_cache_inputs}
            "$<$<PLATFORM_ID:Windows>:${_keel_seed_sched_inputs}>"
        DEPENDS ${_keel_stage1_bootstrap_dep} "${_keel_bootstrap_link_rsp}" ${_keel_stage1_dll}
                ${_keel_bootstrap_std_dep} ${_keel_seed_context_lib})
else()
add_custom_command(
    OUTPUT "${_keel_stage1_exe}"
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
    # Installed Stage-0 compilers default to their packaged std and prefer KOVA_STD_DIR.
    COMMAND ${_keel_stage1_bootstrap_env}
            ${_keel_bootstrap_std_env}
            "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
            ${_keel_seed_worker_env}
            ${_keel_stage1_bootstrap_command}
            build "${_keel_bootstrap_entry}"
            -o "${_keel_stage1_exe}"
            --self-link ${_keel_seed_context_option}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
            ${_keel_bootstrap_depfile_arg}
    ${_keel_bootstrap_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_stage1_source_deps} ${_keel_stage1_bootstrap_dep} "${_keel_backend_rsp}"
            ${_keel_prebuilt_backend_inputs} ${_keel_stage1_dll} ${_keel_bootstrap_std_dep} ${_keel_seed_context_lib}
    ${_keel_bootstrap_depfile_keyword}
    VERBATIM
    COMMENT "${_keel_stage1_bootstrap_message}"
)
endif()
endif()
# Keep the tracked output in a subdirectory so the Ninja phony target can
# share the public executable's basename without generating legacy aliases.
set(_kova_obs_copy)
if(KOVA_COMPILER_OBS_LITE AND NOT _keel_compiler_only)
    # Stage 1 can be relinked from a cached object. Generate symbols at the
    # final self-link so the build ID and RVAs describe the public binary.
    set(_kova_obs_sym "${_keel_public_exe}.kova_sym")
    add_custom_command(OUTPUT "${_keel_public_exe}" "${_kova_obs_sym}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_public_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
                "${_keel_stage1_exe}" build "${_keel_stage1_entry}" --self-link --obs=lite
                "$<IF:$<CONFIG:Debug>,--opt=0,--release>" -o "${_keel_public_exe}"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll} ${_keel_public_dll}
                "${_keel_backend_rsp}" ${_keel_bootstrap_source_deps}
                keel_rt keel_rt_compact keel_crypto_rt kova_rt_core
        VERBATIM
        COMMENT "Building self-hosted kova with OBS lite")
    set(_kova_obs_copy COMMAND "${CMAKE_COMMAND}" -E copy_if_different
        "${_kova_obs_sym}" "${_keel_public_alias}.kova_sym")
elseif(KOVA_USE_EXACT_DEPFILE AND NOT _keel_compiler_only)
    add_custom_command(OUTPUT "${_keel_public_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_public_dir}"
        COMMAND "${CMAKE_COMMAND}" -E copy "${_keel_stage1_exe}" "${_keel_public_exe}"
        DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll} ${_keel_public_dll}
        VERBATIM)
endif()
add_custom_target(keel_stage1_executable DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll})
add_custom_target(kova ALL
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_public_copy_dep}" "${_keel_public_alias}"
    ${_kova_obs_copy}
    DEPENDS "${_keel_public_copy_dep}" ${_kova_obs_sym} ${_keel_stage1_dll} ${_keel_public_dll}
    VERBATIM
)
if(KEEL_LAZY_LLVM_BRIDGE AND TARGET kova_llvm_bridge)
    add_dependencies(keel_stage1_executable kova_llvm_bridge)
    add_dependencies(kova kova_llvm_bridge)
endif()
if(_keel_local_bootstrap_cache_enabled AND NOT DEFINED ENV{CI})
    add_custom_command(TARGET kova POST_BUILD
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/update_bootstrap_cache.py"
                --source "${_keel_public_alias}" --dest "${_keel_local_bootstrap_cache_file}"
                --source-root "${CMAKE_CURRENT_SOURCE_DIR}"
        VERBATIM)
endif()
if(TARGET keel_stage_compiler_only_shared_bridge)
    add_dependencies(kova keel_stage_compiler_only_shared_bridge)
endif()
if(KEEL_PREBUILT_STAGE1_COMPILER)
    add_custom_target(keel_stage1_backend DEPENDS "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs})
    add_dependencies(keel_stage1_backend keel_rt keel_rt_compact keel_crypto_rt keel_rt_obs_stub keel_rt_wasm)
    add_dependencies(kova keel_stage1_backend)
endif()
install(PROGRAMS "${_keel_stage1_exe}" DESTINATION bin)
if(_keel_compiler_only_bridge_install)
    install(FILES "${_keel_compiler_only_bridge_install}" DESTINATION bin)
elseif(KEEL_SHARED_LLVM_BRIDGE AND TARGET keel_llvm_bridge)
    install(FILES "$<TARGET_FILE:keel_llvm_bridge>" DESTINATION bin)
elseif(KEEL_LAZY_LLVM_BRIDGE AND TARGET kova_llvm_bridge)
    install(FILES "$<TARGET_FILE:kova_llvm_bridge>" DESTINATION bin)
endif()

# The public compiler reads this generated data at runtime. Keep the std
# battery inputs on the packaging target, outside the Stage-1 compile edge.
set(_kova_query_script "${CMAKE_CURRENT_SOURCE_DIR}/scripts/generate_std_query_index.py")
set(_kova_query_index "${CMAKE_CURRENT_BINARY_DIR}/index/std_query.index")
set(_kova_query_recipes "${CMAKE_CURRENT_BINARY_DIR}/index/std_query_recipes.index")
set(_kova_query_examples "${CMAKE_CURRENT_BINARY_DIR}/index/std_query_examples.kova")
set(_kova_query_inputs ${_keel_std_sources} ${_keel_extension_sources})
list(JOIN _kova_query_inputs "\n" _kova_query_sources)
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/kova_std_query_sources.txt"
    CONTENT "@_kova_query_sources@\n" @ONLY)
add_custom_command(OUTPUT "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}"
    COMMAND "${Python3_EXECUTABLE}" -B "${_kova_query_script}"
        --out "${_kova_query_index}" --doc-examples "${_kova_query_examples}"
    DEPENDS "${_kova_query_script}" ${_kova_query_inputs}
        scripts/std_visibility.py scripts/generate_std_capability_index.py scripts/audit_std_core_boundaries.py
        contracts/std_core_manifest.json compiler/kova_s1.kova compiler/query_fingerprints.kova
        "${CMAKE_CURRENT_BINARY_DIR}/kova_std_query_sources.txt"
    VERBATIM
    COMMENT "Generating the offline std query index and doc-tests")
add_custom_target(std-query-index DEPENDS "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}")
add_dependencies(kova std-query-index)
install(FILES "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}" DESTINATION index)

# The prebuilt compiler and response file provide the inputs for the same
# Stage-1 rules above without configuring the native toolchain.
if(_keel_compiler_only)
    return()
endif()

# Bootstrap DAG: native C archives + bridge -> seed helper / Stage-0 -> the
# compiler for Kova runtime objects -> kova_rt_core -> public kova.
# The native toolchain does a final Stage-1 link using the Kova archive. Stage-2/3 and user
# programs find the same archive beside keel_rt.
# A cached Stage-1/runtime supplies only the upstream inputs to the same DAG.
# Native subsystem export roots compile their imported Kova implementation
# into kova_rt_core. Observation has a separate native archive.
set(_keel_obs_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/c_abi_exports.kova")
file(GLOB _kova_rt_subsystem_candidates CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/*/c_abi_exports.kova")
list(REMOVE_ITEM _kova_rt_subsystem_candidates "${_keel_obs_exports}")
set(_kova_rt_subsystem_roots)
foreach(piece IN LISTS _kova_rt_subsystem_candidates)
    string(REGEX REPLACE "\\.(kova|keel)$" "" stem "${piece}")
    keel_source_path(selected "${stem}")
    list(APPEND _kova_rt_subsystem_roots "${selected}")
endforeach()
list(APPEND _kova_rt_subsystem_roots ${_kova_native_debug_os_roots}
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/host/cache_c_abi_exports.kova")
list(REMOVE_DUPLICATES _kova_rt_subsystem_roots)
list(APPEND _kova_rt_subsystem_roots ${_kova_native_core_roots})
list(APPEND _kova_rt_subsystem_roots ${_kova_native_err_roots})
list(APPEND _kova_rt_subsystem_roots "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/log_exports.kova")
# Keep the generated application entry reference in its own archive member.
list(APPEND _kova_rt_subsystem_roots
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/tls/tls_sansio.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/coro/stackless.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/coro/wait_op.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/dispatch.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/deque.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/park.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/timer.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/manager.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/os_scheduler.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/select_abi.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/resource_abi.kova")
if(KOVA_RT_PURE_TYPES)
    list(APPEND _kova_rt_subsystem_roots
        "${_kova_native_retry_counter}" "${_kova_pure_collections}" "${_kova_pure_bytes}" "${_kova_pure_json}")
endif()
keel_source_path(_kova_rt_wait_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sync/wait_core_exports")
keel_source_path(_kova_rt_island_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/island")
keel_source_path(_kova_rt_wasm_arena "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_wasm")
list(APPEND _kova_rt_subsystem_roots "${_kova_rt_island_exports}")
keel_source_path(_kova_rt_arena_core "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_core")
keel_source_path(_kova_rt_arena_island "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_island")
list(APPEND _kova_rt_subsystem_roots "${_kova_rt_arena_core}" "${_kova_rt_arena_island}"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/system_allocator.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/perf_counters.kova")
# The intermediate compiler linked with the seed FS stubs can only read
# files. Track all inputs for both observation and core objects in that case.
set(_kova_rt_exact_depfile ${KOVA_USE_EXACT_DEPFILE})
if(_keel_seed_fs_cache_inputs AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    set(_kova_rt_exact_depfile OFF)
endif()
# Exact depfiles name only the current import closure. Put a deterministic
# source-membership hash in each edge's command line so additions and removals
# invalidate it without relying on filesystem timestamp resolution.
set(_kova_rt_source_membership_args)
if(_kova_rt_exact_depfile)
    keel_source_membership_hash(_kova_rt_source_membership_hash
        ${_kova_rt_sources} ${_keel_shared_core_sources})
    set(_kova_rt_source_membership_args
        --membership-hash "${_kova_rt_source_membership_hash}")
endif()
set(_kova_rt_root "${CMAKE_CURRENT_SOURCE_DIR}/runtime")
set(_kova_rt_sync_opt --release)
if(NOT CMAKE_CONFIGURATION_TYPES AND CMAKE_BUILD_TYPE STREQUAL "Debug")
    set(_kova_rt_sync_opt --opt=0)
endif()
set(_kova_rt_target_args)
if(_keel_musl_triple)
    list(APPEND _kova_rt_target_args "--target=${_keel_musl_triple}")
elseif(APPLE)
    set(_kova_rt_macos_min "${CMAKE_OSX_DEPLOYMENT_TARGET}")
    if(NOT _kova_rt_macos_min)
        set(_kova_rt_macos_min "14.0")
    endif()
    if(KOVA_RT_PURE_TYPES)
        # Kova reads the second component for cfg unless it is a recognized
        # vendor. LLVM reads the versioned macOS component for deployment.
        list(APPEND _kova_rt_target_args "--target=${CMAKE_SYSTEM_PROCESSOR}-macos-macosx${_kova_rt_macos_min}")
    else()
        list(APPEND _kova_rt_target_args "--target=${CMAKE_SYSTEM_PROCESSOR}-apple-macosx${_kova_rt_macos_min}")
    endif()
endif()
# The standalone observation archive needs its Kova objects even when the
# native core archive comes from the cache.
set(_keel_obs_roots "${_keel_obs_exports}")
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    foreach(stem IN ITEMS flight_recorder flight_watchdog)
        list(APPEND _keel_obs_roots "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/${stem}.kova")
        list(APPEND _keel_flight_objects "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/obs_${stem}${CMAKE_C_OUTPUT_EXTENSION}")
    endforeach()
endif()
foreach(source IN LISTS _keel_obs_roots)
    get_filename_component(stem "${source}" NAME_WE)
    set(object "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/obs_${stem}${CMAKE_C_OUTPUT_EXTENSION}")
    set(source_deps ${_kova_rt_sources} ${_keel_shared_core_sources})
    set(rewrite)
    set(depfile_arg)
    set(depfile_keyword)
    if(_kova_rt_exact_depfile)
        set(source_deps "${source}" "${_keel_rewrite_depfile}")
        set(rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
            ${_kova_rt_source_membership_args} "${object}.d" "${object}")
        keel_depfile_args("${object}.d")
    endif()
    add_custom_command(OUTPUT "${object}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${CMAKE_CURRENT_BINARY_DIR}/kova_rt"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_runtime_compiler}" build "${source}"
            --emit-obj --export-only --release ${_kova_rt_target_args} -o "${object}" ${depfile_arg}
        ${rewrite}
        DEPENDS "${_keel_runtime_compiler}" "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
            ${_keel_stage1_dll} ${source_deps}
        ${depfile_keyword}
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        COMMENT "Compiling native Kova observation object ${stem}"
        VERBATIM)
    set_source_files_properties("${object}" PROPERTIES GENERATED TRUE EXTERNAL_OBJECT TRUE)
    # Imported observation archives already contain these objects. Linux
    # still needs the standalone flight objects for the core and its tests.
    if(NOT KEEL_PREBUILT_RUNTIME_DIR)
        target_sources(keel_rt_obs_stub PRIVATE "${object}")
    endif()
endforeach()
# Use relative paths and content digests so this stamp survives a checkout
# move and detects file additions, edits, and removals before using an archive.
set(_kova_rt_source_manifest "${CMAKE_CURRENT_BINARY_DIR}/kova_rt_core.inputs")
set(_kova_rt_inputs
    "${CMAKE_SYSTEM_NAME}/${CMAKE_SYSTEM_PROCESSOR}/${CMAKE_BUILD_TYPE}/${_kova_rt_sync_opt}/${_kova_rt_target_args}\n${KEEL_RUNTIME_CORE_PRODUCER_KEY}\n")
if(KOVA_RT_PURE_TYPES)
    set(_kova_rt_types_cache_option "KOVA_RT_PURE_TYPES=ON")
    string(APPEND _kova_rt_inputs "${_kova_rt_types_cache_option}\n")
endif()
string(APPEND _kova_rt_inputs "native-core=kova\n")
string(APPEND _kova_rt_inputs "native-obs=separate-archive-with-crc\n")
file(SHA256 "${CMAKE_CURRENT_LIST_FILE}" _kova_rt_recipe_digest)
string(APPEND _kova_rt_inputs "runtime-core-recipe=${_kova_rt_recipe_digest}\n")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${_kova_rt_sources})
foreach(source IN LISTS _kova_rt_sources)
    file(RELATIVE_PATH relative "${CMAKE_CURRENT_SOURCE_DIR}" "${source}")
    file(SHA256 "${source}" digest)
    string(APPEND _kova_rt_inputs "${digest} ${relative}\n")
endforeach()
file(CONFIGURE OUTPUT "${_kova_rt_source_manifest}" CONTENT "@_kova_rt_inputs@" @ONLY NEWLINE_STYLE UNIX)

# The seed and Stage-1 link native archives. Compile the freestanding Wasm
# packs after Stage-1 exists so the packs do not feed back into bootstrap.
if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    set(_kova_wasm_pieces "${_kova_rt_island_exports}"
        "${_kova_rt_wasm_arena}" ${_kova_wasm_err_roots})
    if(KOVA_RT_PURE_TYPES)
        list(APPEND _kova_wasm_pieces "${_kova_pure_micro}" "${_kova_pure_collections}"
             "${_kova_pure_bytes}" "${_kova_pure_json}")
    endif()
    foreach(arch IN ITEMS wasm32 wasm64)
        if(NOT KEEL_HAS_RUNTIME_${arch})
            continue()
        endif()
        foreach(variant IN ITEMS standalone pic)
            set(directory "${CMAKE_CURRENT_BINARY_DIR}/${arch}/${variant}")
            set(archive_mode standalone)
            set(variant_pieces ${_kova_wasm_pieces})
            if(variant STREQUAL "pic")
                set(archive_mode layered)
            else()
                list(APPEND variant_pieces "${CMAKE_CURRENT_SOURCE_DIR}/runtime/debug/sim_wasm.kova")
            endif()
            foreach(piece IN LISTS variant_pieces)
                get_filename_component(stem "${piece}" NAME_WE)
                add_custom_command(OUTPUT "${directory}/${stem}.o"
                    COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
                    COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_exe}" build "${piece}"
                        "--target=${arch}-unknown-unknown" --opt=z "--freestanding-archive=${archive_mode}"
                        --emit-obj -o "${directory}/${stem}.o"
                    DEPENDS "${_keel_stage1_exe}" "${_keel_backend_rsp}" ${_keel_stage1_dll}
                        "${piece}" ${_kova_rt_sources} "${_kova_rt_source_manifest}"
                    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
                    VERBATIM)
            endforeach()
        endforeach()
    endforeach()
endif()
add_dependencies(kova keel_rt_wasm)

set(_kova_rt_cached FALSE)
if(KEEL_PREBUILT_RUNTIME_CORE_DIR AND NOT CMAKE_CONFIGURATION_TYPES)
    set(_kova_rt_cached_archive "${KEEL_PREBUILT_RUNTIME_CORE_DIR}/libkova_rt_core.a")
    set(_kova_rt_cached_inputs "${KEEL_PREBUILT_RUNTIME_CORE_DIR}/kova_rt_core.inputs")
    if(EXISTS "${_kova_rt_cached_archive}" AND EXISTS "${_kova_rt_cached_inputs}")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_kova_rt_cached_inputs}")
        file(SHA256 "${_kova_rt_cached_inputs}" _kova_rt_expected_inputs)
        file(SHA256 "${_kova_rt_source_manifest}" _kova_rt_current_inputs)
        if(_kova_rt_current_inputs STREQUAL _kova_rt_expected_inputs)
            set(_kova_rt_cached TRUE)
        endif()
    endif()
elseif(_keel_development_config AND NOT KEEL_PREBUILT_RUNTIME_DIR AND _keel_llvm-bridge_cache_key)
    # The C PAL and its ABI headers are inputs to the Kova objects even
    # though the native archive keeps their object files separately.
    file(GLOB_RECURSE _kova_rt_cache_sources CONFIGURE_DEPENDS
        "${_kova_rt_root}/*.c" "${_kova_rt_root}/*.h" "${_kova_rt_root}/*.inc"
        "${_kova_rt_root}/*.def" "${_kova_rt_root}/*.S" "${_kova_rt_root}/*.ll")
    if(KEEL_PREBUILT_STAGE1_COMPILER)
        set(_kova_rt_producer_kind prebuilt-binary)
        set(_kova_rt_producer "${KEEL_PREBUILT_STAGE1_COMPILER}")
    elseif(_keel_restored_stage1_object)
        set(_kova_rt_producer_kind restored-object)
        set(_kova_rt_producer "${_keel_restored_stage1_object}")
    elseif(KEEL_BOOTSTRAP_FROM_SEED AND NOT KOVA_BOOTSTRAP)
        # The local producer is content-addressed by its portable seed,
        # compiler inputs and native link recipe. A user-supplied Stage-0
        # may load additional inputs that this build cannot fingerprint.
        set(_kova_rt_producer_kind portable-seed)
        set(_kova_rt_producer "${KEEL_BOOTSTRAP_SEED}" ${_keel_stage1_sources}
            ${_keel_tier0_sources} "${_keel_tier0_manifest}"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/prepare_stage0_std.py"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/seed_fetch.py"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/stage0_std.zip"
            "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage0_atomic.kova")
    endif()
    if(_kova_rt_producer AND "$ENV{KOVA_LLVM_BRIDGE_WORKER_EXE}" STREQUAL "")
        # Verify local static SDK inputs again on publication. The shared
        # bridge verifies its own inputs when published.
        if(NOT KEEL_SHARED_LLVM_BRIDGE)
            list(APPEND _kova_rt_producer ${_keel_bridge_sdk_inputs})
        endif()
        keel_toolchain_cache(runtime-core libkova_rt_core.a C
            INPUTS ${_kova_rt_cache_sources} ${_kova_rt_sources}
                ${_kova_rt_producer} ${KEEL_PREBUILT_LLVM_BRIDGE} "${CMAKE_CURRENT_LIST_FILE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/boot_from_bc.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_wait_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_udp_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_carrier_wait_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_causal_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_cold_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_mem_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_cancel_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_sched_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_io_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_fs_cache_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_debug_os_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_core_compat.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_sim_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_flight_compat.c"
                ${_keel_seed_context_source}
                "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_SOURCE_DIR}/scripts/ci_cache_helper.py"
            OPTIONS "${PROJECT_VERSION}" "${_kova_rt_producer_kind}" "${_keel_llvm-bridge_cache_key}"
                "${KEEL_CACHE_STAGE1_OBJECTS}" "${KOVA_BOOTSTRAP_CGU_COUNT}"
                ${_kova_rt_types_cache_option}
                ${_kova_rt_sync_opt} ${_kova_rt_target_args})
        if(_keel_runtime-core_cache_hit)
            set(_kova_rt_cached TRUE)
            set(_kova_rt_cached_archive "${_keel_runtime-core_cache_artifact}")
        endif()
    endif()
endif()
if(_kova_rt_cached)
    message(STATUS "Using cached Kova runtime archive")
    set(_kova_rt_archive "${CMAKE_CURRENT_BINARY_DIR}/libkova_rt_core.a")
    keel_stage_cached_file("${_kova_rt_cached_archive}" "${_kova_rt_archive}" ${_keel_runtime-core_cache_manifest})
    add_custom_target(keel_restore_kova_rt_core DEPENDS "${_kova_rt_archive}")
    add_library(kova_rt_core STATIC IMPORTED GLOBAL)
    set_target_properties(kova_rt_core PROPERTIES IMPORTED_LOCATION "${_kova_rt_archive}")
    add_dependencies(kova_rt_core keel_restore_kova_rt_core)
    install(FILES "${_kova_rt_archive}" DESTINATION lib)
else()
    set(_kova_rt_objects)
    foreach(piece IN ITEMS "${_kova_rt_wait_exports}" ${_kova_rt_subsystem_roots})
        file(RELATIVE_PATH piece_name "${_kova_rt_root}" "${piece}")
        string(REPLACE "/" "_" piece_name "${piece_name}")
        string(REGEX REPLACE "\\.(kova|keel)$" "" piece_name "${piece_name}")
        # Test the native wait hinge at -O0 in single-config Debug builds.
        # Keep runtime archive members position independent because the public
        # compiler can link them into --shared outputs on ELF and Mach-O.
        set(runtime_opt --shared --release)
        if(piece_name STREQUAL "sync_wait_core_exports" OR piece_name STREQUAL "sync_c_abi_exports")
            set(runtime_opt --shared ${_kova_rt_sync_opt})
        endif()
        set(runtime_target_args ${_kova_rt_target_args})
        set(runtime_launch)
        if(piece IN_LIST _kova_native_debug_os_roots)
            set(runtime_launch ${_kova_native_debug_os_launch})
        endif()
        # These roots use Kova's target_os predicates. Keep the OS component
        # visible to Kova and the versioned deployment component visible to LLVM.
        if(APPLE AND NOT KOVA_RT_PURE_TYPES AND
           (piece_name STREQUAL "err_task_causal" OR piece_name STREQUAL "sync_c_abi_exports" OR
            piece_name STREQUAL "coro_c_abi_exports" OR piece_name STREQUAL "coro_stackless" OR
            piece_name STREQUAL "sched_select_abi" OR piece_name STREQUAL "sched_resource_abi" OR
            piece_name STREQUAL "fs_c_abi_exports" OR piece_name STREQUAL "host_cache_c_abi_exports" OR
            piece_name STREQUAL "net_c_abi_exports" OR piece_name STREQUAL "http_c_abi_exports"))
            list(TRANSFORM runtime_target_args REPLACE "-apple-macosx" "-macos-macosx")
        endif()
        set(object "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/${piece_name}${CMAKE_C_OUTPUT_EXTENSION}")
        set(source_deps ${_kova_rt_sources} "${_kova_rt_source_manifest}" "${_keel_runtime-core_cache_manifest}")
        set(rewrite)
        set(depfile_arg)
        set(depfile_keyword)
        if(_kova_rt_exact_depfile)
            set(source_deps "${piece}" "${_keel_rewrite_depfile}" "${_keel_runtime-core_cache_manifest}")
            set(rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
                ${_kova_rt_source_membership_args} "${object}.d" "${object}")
            keel_depfile_args("${object}.d")
        endif()
        add_custom_command(OUTPUT "${object}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${CMAKE_CURRENT_BINARY_DIR}/kova_rt"
            COMMAND ${_keel_stage1_bootstrap_env} ${runtime_launch} "${_keel_runtime_compiler}" build "${piece}"
                    --emit-obj --export-only ${runtime_opt} ${runtime_target_args} -o "${object}" ${depfile_arg}
            ${rewrite}
            DEPENDS "${_keel_runtime_compiler}" "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
                ${_keel_stage1_dll} ${source_deps}
            ${depfile_keyword}
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            COMMENT "Compiling Kova runtime object ${piece_name}"
            VERBATIM)
        list(APPEND _kova_rt_objects "${object}")
    endforeach()
    set_source_files_properties(${_kova_rt_objects} PROPERTIES GENERATED TRUE EXTERNAL_OBJECT TRUE)
    add_library(kova_rt_core STATIC ${_kova_rt_objects} ${_keel_flight_objects})
    set_target_properties(kova_rt_core PROPERTIES LINKER_LANGUAGE C PREFIX "lib" SUFFIX ".a")
    if(_keel_runtime-core_cache_artifact)
        keel_publish_toolchain_cache(kova_rt_core runtime-core)
    endif()
    install(TARGETS kova_rt_core ARCHIVE DESTINATION lib)
endif()
if(TARGET keel_bootstrap_wait_core)
    # The relink reuses the object produced by the legacy bootstrap compiler.
    keel_link_stage1("${_keel_stage1_exe}" kova OPTIMIZED BOOTSTRAP_OBJECT LINK_RUNTIME_CORE
        RELINK_OBJECT "${_keel_stage1_dir}/kova.o"
        LINK_INPUTS ${_keel_seed_context_lib})
endif()
add_dependencies(kova kova_rt_core)

if(APPLE AND NOT KOVA_STATIC_TOOLCHAIN AND NOT KEEL_PREBUILT_RUNTIME_DIR
   AND TARGET keel_rt_core_objects AND TARGET keel_rt_sys_objects)
    # Build a shared runtime library alongside libkeel_rt.a so Debug builds
    # can link dynamically without scanning static runtime archives.
    # Recompile the C runtime objects without -fvisibility=hidden so the dylib
    # exports the runtime ABI, while static archives stay hidden for user dylibs.
    add_library(keel_rt_shared SHARED)
    foreach(objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(keel_rt_shared PRIVATE ${sources})
    endforeach()
    if(_keel_rt_arch_object)
        target_sources(keel_rt_shared PRIVATE "${_keel_rt_arch_object}")
    endif()
    target_include_directories(keel_rt_shared PRIVATE runtime/abi/include)
    target_compile_options(keel_rt_shared PRIVATE
        -ffunction-sections -fdata-sections -fexceptions ${_keel_rt_atomic_flags})
    if(NOT CMAKE_OSX_DEPLOYMENT_TARGET AND _keel_macos_program_min_version)
        target_compile_options(keel_rt_shared PRIVATE
            "-mmacosx-version-min=${_keel_macos_program_min_version}")
        target_link_options(keel_rt_shared PRIVATE
            "-mmacosx-version-min=${_keel_macos_program_min_version}")
    endif()
    set_target_properties(keel_rt_shared PROPERTIES
        OUTPUT_NAME keel_rt
        LINKER_LANGUAGE C
        LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}"
        INSTALL_NAME_DIR "@rpath"
        BUILD_WITH_INSTALL_RPATH ON
        POSITION_INDEPENDENT_CODE ON
    )
    target_link_options(keel_rt_shared PRIVATE
        "-Wl,-exported_symbol,_keel_*"
        "-Wl,-exported_symbol,_kova_*"
        "-Wl,-exported_symbol,_kovar_*"
        "-Wl,-dead_strip"
    )
    target_link_libraries(keel_rt_shared PRIVATE
        "-Wl,-force_load,$<TARGET_FILE:kova_rt_core>"
        ${_keel_rt_system_libraries}
        keel_crypto_rt
    )
    add_dependencies(keel_rt_shared kova_rt_core)
    # The force_load linker flag orders the build but does not track archive changes.
    set_property(TARGET keel_rt_shared APPEND PROPERTY LINK_DEPENDS "$<TARGET_FILE:kova_rt_core>")
    add_dependencies(kova keel_rt_shared)
    install(FILES "$<TARGET_FILE:keel_rt_shared>" DESTINATION lib)
endif()

# Build the native daemon on all supported compiler hosts. Its trusted UDS
# deployment mode is available where the POSIX obs transport is present.
if(UNIX OR WIN32)
    set(_keel_obsd_dir "${CMAKE_CURRENT_BINARY_DIR}/obsd-bin")
    set(_keel_obsd_exe "${_keel_obsd_dir}/kova-obsd${CMAKE_EXECUTABLE_SUFFIX}")
    set(KEEL_OBSD_EXECUTABLE "${CMAKE_CURRENT_BINARY_DIR}/kova-obsd${CMAKE_EXECUTABLE_SUFFIX}")
    add_custom_command(
        OUTPUT "${_keel_obsd_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_obsd_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_exe}" build "${_keel_obsd_entry}"
                "--link-lib=$<TARGET_FILE:keel_rt_obs_stub>" ${_keel_obsd_tls_args} -o "${_keel_obsd_exe}"
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS "${_keel_stage1_exe}" "${_keel_backend_rsp}" ${_keel_stage1_dll} ${_keel_bootstrap_source_deps}
            keel_rt keel_rt_compact keel_crypto_rt keel_rt_obs_stub kova_rt_core ${_keel_static_tls_inputs}
        VERBATIM
        COMMENT "Building the pure-Kova kova-obsd"
    )
    add_custom_target(kova-obsd ALL
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_obsd_exe}" "${KEEL_OBSD_EXECUTABLE}"
        DEPENDS "${_keel_obsd_exe}"
        VERBATIM
    )
    # Keep the historical build target spelling for benchmark callers.
    add_custom_target(keel-obsd)
    add_dependencies(keel-obsd kova-obsd)
    if(KEEL_PREBUILT_STAGE1_COMPILER)
        add_dependencies(kova-obsd kova)
    endif()
    install(PROGRAMS "${_keel_obsd_exe}" DESTINATION bin)
endif()

if(KOVA_BUILD_THIN_CLIENT AND CMAKE_C_COMPILER_LOADED)
    add_executable(kova_thin runtime/native/kova_thin_client.c)
    set_target_properties(kova_thin PROPERTIES
        OUTPUT_NAME kova-thin
        C_STANDARD 11
        C_STANDARD_REQUIRED ON
        C_EXTENSIONS OFF
    )
    if(MSVC)
        target_compile_options(kova_thin PRIVATE /W3 /utf-8)
    else()
        target_compile_options(kova_thin PRIVATE -Wall -Wextra -Werror -Wpedantic)
    endif()
    if(WIN32)
        target_compile_definitions(kova_thin PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX _CRT_SECURE_NO_WARNINGS)
        target_link_libraries(kova_thin PRIVATE ws2_32)
    endif()
    install(TARGETS kova_thin RUNTIME DESTINATION bin)
endif()

install(FILES "$<TARGET_FILE:keel_rt>" DESTINATION lib RENAME libkeel_rt.a)
install(FILES "$<TARGET_FILE:keel_crypto_rt>" DESTINATION lib RENAME libkeel_crypto_rt.a)
install(FILES "$<TARGET_FILE:keel_rt_compact>" DESTINATION lib RENAME libkeel_rt_compact.a)
install(FILES "$<TARGET_FILE:keel_rt_obs_stub>" DESTINATION lib RENAME libkeel_rt_obs_stub.a)
if(_keel_wasm_archives)
    install(FILES ${_keel_wasm_archives} DESTINATION lib)
endif()
install(DIRECTORY std/ DESTINATION std)
install(DIRECTORY runtime/wasm runtime/web DESTINATION runtime)
set(_kova_std_index_script "${CMAKE_CURRENT_SOURCE_DIR}/scripts/generate_std_capability_index.py")
set(_kova_std_policy "${CMAKE_CURRENT_SOURCE_DIR}/contracts/std_core_manifest.json")
set(_kova_std_index_dir "${CMAKE_CURRENT_BINARY_DIR}/index")
set(_kova_std_index "${_kova_std_index_dir}/std_capability_index.json")
set(_kova_std_index_files "${_kova_std_index_dir}/std_capability_files.txt")
list(JOIN _kova_query_inputs "\n" _kova_std_index_sources)
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/kova_std_index_sources.txt"
    CONTENT "@_kova_std_index_sources@\n" @ONLY)
add_custom_command(OUTPUT "${_kova_std_index}" "${_kova_std_index_files}"
    COMMAND "${Python3_EXECUTABLE}" "${_kova_std_index_script}" --out "${_kova_std_index_dir}"
    DEPENDS "${_kova_std_index_script}" "${_kova_std_policy}" ${_kova_query_inputs}
        scripts/std_visibility.py compiler/driver_std.kova
        scripts/audit_std_core_boundaries.py "${CMAKE_CURRENT_BINARY_DIR}/kova_std_index_sources.txt"
    VERBATIM
    COMMENT "Generating the offline std capability index")
add_custom_target(std-capability-index DEPENDS "${_kova_std_index}" "${_kova_std_index_files}")
add_dependencies(kova std-capability-index)
string(CONFIGURE [=[
    if(EXISTS "@_kova_std_index_files@")
        file(STRINGS "@_kova_std_index_files@" _index_files)
        foreach(_file IN LISTS _index_files)
            get_filename_component(_directory "${_file}" DIRECTORY)
            file(INSTALL DESTINATION "${CMAKE_INSTALL_PREFIX}/index/${_directory}"
                TYPE FILE FILES "@_kova_std_index_dir@/${_file}")
        endforeach()
    endif()
]=] _kova_std_index_install @ONLY)
install(CODE "${_kova_std_index_install}")

set(KOVA_STD_TARGETS "" CACHE STRING "Semicolon-separated target triples for std-precompile (default: host)")
set(_kova_std_targets ${KOVA_STD_TARGETS})
if(NOT _kova_std_targets)
    if(_keel_musl_triple)
        set(_kova_std_targets "${_keel_musl_triple}")
    elseif(APPLE)
        set(_kova_std_targets "${CMAKE_SYSTEM_PROCESSOR}-apple-darwin")
    elseif(CMAKE_C_COMPILER_TARGET)
        set(_kova_std_targets "${CMAKE_C_COMPILER_TARGET}")
    elseif(KEEL_WASM_CLANG)
        execute_process(COMMAND "${KEEL_WASM_CLANG}" -dumpmachine
            OUTPUT_VARIABLE _kova_std_targets OUTPUT_STRIP_TRAILING_WHITESPACE)
    endif()
endif()
set(_kova_std_sdk "${CMAKE_CURRENT_BINARY_DIR}/std-sdk")
set(_kova_std_precompile "${CMAKE_CURRENT_SOURCE_DIR}/scripts/precompile_std.py")
set(_kova_std_archives)
if(KEEL_WASM_AR AND KEEL_WASM_CLANG AND _kova_std_targets)
    list(REMOVE_DUPLICATES _kova_std_targets)
    foreach(triple IN LISTS _kova_std_targets)
        if(NOT triple MATCHES "^[A-Za-z0-9_]+(-[A-Za-z0-9_.]+)(-[A-Za-z0-9_.]+)+$")
            message(FATAL_ERROR "Invalid KOVA_STD_TARGETS triple: ${triple}")
        endif()
        set(archive "${_kova_std_sdk}/kova-std-${triple}.tar.gz")
        add_custom_command(OUTPUT "${archive}"
            BYPRODUCTS "${_kova_std_sdk}/std/cache/${triple}/packages.json"
            COMMAND "${Python3_EXECUTABLE}" "${_kova_std_precompile}"
                --out "${_kova_std_sdk}" --target "${triple}" --kova "${_keel_public_exe}"
                --ar "${KEEL_WASM_AR}" --clang "${KEEL_WASM_CLANG}" --index "${_kova_std_index_dir}"
            DEPENDS kova "${_keel_stage1_exe}" "${_kova_std_precompile}" "${_kova_std_index}" "${_kova_std_index_files}"
                ${_keel_std_sources} ${_keel_tier0_sources}
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            COMMENT "Precompiling std batteries for ${triple}"
            VERBATIM)
        list(APPEND _kova_std_archives "${archive}")
    endforeach()
    add_custom_target(std-precompile DEPENDS ${_kova_std_archives})
    install(DIRECTORY "${_kova_std_sdk}/std/cache/" DESTINATION std/cache OPTIONAL
        PATTERN ".*.lock" EXCLUDE)
endif()
install(DIRECTORY core/ DESTINATION core FILES_MATCHING PATTERN "*.kova")
install(FILES runtime/atomic.kova DESTINATION core)
install(DIRECTORY x/ DESTINATION x FILES_MATCHING PATTERN "*.kova")
install(DIRECTORY runtime/ DESTINATION runtime FILES_MATCHING PATTERN "*.kova" PATTERN "*.def")
install(DIRECTORY runtime/abi/include/keel/runtime DESTINATION include/keel)
install(FILES "${_kova_seed_bitcode}" "${_kova_seed_cbpir}"
    "${_kova_seed_manifest}" DESTINATION bootstrap)

