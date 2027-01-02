# verify_cmd: cmake -S . -B /tmp/kova-verify -G Ninja -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR=/opt/homebrew/opt/llvm/lib/cmake/llvm && cmake --build /tmp/kova-verify --target kova

function(keel_source_path result stem)
    set(${result} "${stem}.kova" PARENT_SCOPE)
endfunction()

# Stage-1 compiler bootstrap
file(GLOB_RECURSE _keel_stage1_sources CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/*.kova")
# These independent verification entry points must remain bootstrap inputs.
foreach(module IN ITEMS atomic_artifact evidence_graph herd7_m2 herd7_m3)
    if(NOT "${CMAKE_CURRENT_SOURCE_DIR}/compiler/verify/${module}.kova" IN_LIST _keel_stage1_sources)
        message(FATAL_ERROR "Missing verification module ${module}")
    endif()
endforeach()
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
file(GLOB_RECURSE _kova_rt_sources CONFIGURE_DEPENDS
    "runtime/*.kova" "runtime/*.bmeta" "runtime/*.comptime")
file(GLOB_RECURSE _keel_extension_sources CONFIGURE_DEPENDS "x/*.kova")
# Closed explicit allowlist of allocation-free L1 `packages/kova_isa/` primitives
# permitted inside the Stage-1 bootstrap closure (no L2 Vec buffers, no L3 exec_mem/linker).
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/KovaIsaBootstrapSources.cmake")
# A removed source drops out of DEPENDS, so track changes to the list itself.
set(_keel_stage1_source_manifest "${CMAKE_CURRENT_BINARY_DIR}/keel_stage1_sources.txt")
list(JOIN _keel_stage1_sources "\n" _keel_stage1_source_list)
file(CONFIGURE OUTPUT "${_keel_stage1_source_manifest}" CONTENT "@_keel_stage1_source_list@\n" @ONLY)
set(_keel_tier0_source_list "${CMAKE_CURRENT_BINARY_DIR}/kova_tier0_sources.txt")
list(JOIN _keel_tier0_sources "\n" _keel_tier0_sources_text)
file(CONFIGURE OUTPUT "${_keel_tier0_source_list}" CONTENT "@_keel_tier0_sources_text@\n" @ONLY)
set(_keel_bootstrap_source_deps ${_keel_stage1_sources} ${KOVA_ISA_L1_SOURCES} ${_keel_tier0_sources}
    "${_keel_stage1_source_manifest}"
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
    "${CMAKE_COMMAND}" -E env "KOVA_BACKEND_RSP=${_keel_backend_rsp}"
    "KEEL_BACKEND_RSP=${_keel_backend_rsp}"
    "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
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
    list(APPEND _keel_stage1_bootstrap_env
        "KOVA_RT_LIB=$<TARGET_FILE:kova_rt>")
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
option(KOVA_GENERATED_QUERY_FINGERPRINTS
    "Generate query-sources/compiler/query_fingerprints.kova in the build tree and self-link against it" ON)
set(_keel_public_alias "${CMAKE_CURRENT_BINARY_DIR}/kova${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_public_exe "${_keel_public_alias}")
set(_keel_public_copy_dep "${_keel_stage1_exe}")
set(_keel_compiler_only_bridge_install "")
if(KOVA_GENERATED_QUERY_FINGERPRINTS OR
   ((KOVA_USE_EXACT_DEPFILE OR KOVA_COMPILER_OBS_LITE OR KEEL_BOOTSTRAP_FROM_SEED) AND NOT _keel_compiler_only))
    # Ninja reserves the root-level kova node for the phony target on Unix.
    set(_keel_public_dir "${CMAKE_CURRENT_BINARY_DIR}/self-hosted-bin")
    set(_keel_public_exe "${_keel_public_dir}/kova${CMAKE_EXECUTABLE_SUFFIX}")
    set(_keel_public_copy_dep "${_keel_public_exe}")
endif()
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
if(KEEL_SHARED_LLVM_BRIDGE AND NOT _keel_compiler_only AND _keel_public_dir)
    keel_stage_shared_bridge(_keel_public_dll "${_keel_public_dir}")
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
        ${_keel_stage1_sources} ${KOVA_ISA_L1_SOURCES} ${_keel_tier0_sources} ${_keel_shared_core_sources}
        ${_kova_rt_sources})
    set(_keel_stage_source_membership_args --membership-hash "${_keel_stage_source_membership_hash}")
    keel_source_membership_hash(_keel_harness_source_membership_hash
        ${_keel_stage1_sources} ${KOVA_ISA_L1_SOURCES} ${_keel_std_sources} ${_keel_shared_core_sources}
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
    add_library(kova_rt_tls_static STATIC runtime/native/rt_tls_dyn.c runtime/native/rt_tls_schannel.c runtime/native/rt_tls_sansio.c runtime/native/rt_tls_os_roots.c)
    target_include_directories(kova_rt_tls_static PRIVATE runtime/abi/include)
    target_compile_definitions(kova_rt_tls_static PRIVATE _GNU_SOURCE)
    if(_keel_static_aws_lc)
        target_compile_definitions(kova_rt_tls_static PRIVATE KEEL_TLS_STATIC_AWS_LC)
        target_include_directories(kova_rt_tls_static SYSTEM PRIVATE "${_keel_static_sdk_include}")
    else()
        target_compile_definitions(kova_rt_tls_static PRIVATE KEEL_TLS_STATIC_OPENSSL)
    endif()
    target_compile_options(kova_rt_tls_static PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden
        ${_keel_rt_atomic_flags})
    keel_enable_warnings(kova_rt_tls_static)
    target_link_libraries(kova_rt_tls_static PUBLIC "${_keel_static_ssl}" "${_keel_static_crypto}")
    set(_keel_static_tls_target kova_rt_tls_static)
    set(_keel_static_tls_inputs "$<TARGET_FILE:kova_rt_tls_static>" "${_keel_static_ssl}" "${_keel_static_crypto}")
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
    set(_keel_seed_obs_inputs)
    if(NOT KEEL_PREBUILT_RUNTIME_DIR OR KEEL_BOOTSTRAP_FROM_SEED OR NOT KEEL_PREBUILT_STAGE1_COMPILER)
        add_library(keel_seed_causal_stubs OBJECT bootstrap/seed_causal_stubs.c)
        target_include_directories(keel_seed_causal_stubs PRIVATE runtime/abi/include runtime/native)
        set(_keel_seed_causal_inputs "$<TARGET_OBJECTS:keel_seed_causal_stubs>")
        add_library(keel_seed_obs_stubs OBJECT bootstrap/seed_obs_stubs.c)
        target_include_directories(keel_seed_obs_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_obs_inputs "$<TARGET_OBJECTS:keel_seed_obs_stubs>")
    endif()
    set(_keel_seed_cold_inputs)
    set(_keel_seed_mem_inputs)
    set(_keel_seed_types_inputs)
    set(_keel_seed_cancel_inputs)
    set(_keel_seed_sched_inputs)
    set(_keel_seed_debug_os_inputs)
    set(_keel_seed_io_inputs)
    set(_keel_seed_fs_cache_inputs)
    set(_keel_seed_llvm_bridge_inputs)
    if(NOT KEEL_PREBUILT_RUNTIME_DIR OR KEEL_BOOTSTRAP_FROM_SEED OR NOT KEEL_PREBUILT_STAGE1_COMPILER)
        add_library(keel_seed_cold_stubs OBJECT bootstrap/seed_cold_stubs.c)
        target_include_directories(keel_seed_cold_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_cold_inputs "$<TARGET_OBJECTS:keel_seed_cold_stubs>")
        add_library(keel_seed_mem_stubs OBJECT bootstrap/seed_mem_stubs.c)
        target_include_directories(keel_seed_mem_stubs PRIVATE runtime/abi/include)
        set(_keel_seed_mem_inputs "$<TARGET_OBJECTS:keel_seed_mem_stubs>")
        add_library(keel_seed_types_stubs OBJECT bootstrap/seed_types_stubs.c)
        target_include_directories(keel_seed_types_stubs PRIVATE runtime/abi/include)
        target_compile_options(keel_seed_types_stubs PRIVATE ${_keel_rt_atomic_flags})
        if(MSVC)
            target_compile_options(keel_seed_types_stubs PRIVATE /experimental:c11atomics)
        endif()
        set(_keel_seed_types_inputs "$<TARGET_OBJECTS:keel_seed_types_stubs>")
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
        add_library(keel_seed_llvm_bridge_compat OBJECT bootstrap/seed_llvm_bridge_compat.c)
        target_include_directories(keel_seed_llvm_bridge_compat PRIVATE compiler/backend/llvm/bridge)
        set(_keel_seed_llvm_bridge_inputs "$<TARGET_OBJECTS:keel_seed_llvm_bridge_compat>")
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
            ${_keel_seed_obs_inputs}
            ${_keel_seed_cold_inputs}
            ${_keel_seed_mem_inputs}
            ${_keel_seed_types_inputs}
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
    add_executable(kova-seed-boot bootstrap/boot_from_bc.c
        $<TARGET_OBJECTS:keel_seed_wait_stubs>
        ${_keel_seed_causal_inputs} ${_keel_seed_obs_inputs} ${_keel_seed_cold_inputs} ${_keel_seed_mem_inputs}
        ${_keel_seed_types_inputs} ${_keel_seed_cancel_inputs} ${_keel_seed_sched_inputs}
        ${_keel_seed_io_inputs} ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs})
    target_sources(kova-seed-boot PRIVATE bootstrap/seed_boot_vthread_stubs.c)
    target_link_libraries(kova-seed-boot PRIVATE ${_keel_static_tls_target} kova_llvm_bridge kova_rt)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        target_sources(kova-seed-boot PRIVATE bootstrap/seed_flight_compat.c)
        if(TARGET keel_bootstrap_wait_core)
            target_sources(keel_bootstrap_wait_core PRIVATE bootstrap/seed_flight_compat.c)
        endif()
    endif()
    if(TARGET keel_bootstrap_wait_core)
        target_sources(keel_bootstrap_wait_core PRIVATE
            bootstrap/seed_hooks/kova_sl_arm_comutex_uninterruptible.c
            bootstrap/seed_hooks/kova_sl_arm_semaphore_uninterruptible.c)
        target_link_libraries(kova-seed-boot PRIVATE keel_bootstrap_wait_core)
    else()
        # Cached Stage-1 skips the bootstrap archive, but kova_rt still needs its core ABI.
        target_sources(kova-seed-boot PRIVATE
            bootstrap/seed_hooks/kova_sl_arm_comutex_uninterruptible.c
            bootstrap/seed_hooks/kova_sl_arm_semaphore_uninterruptible.c
            bootstrap/seed_core_compat.c bootstrap/seed_sim_stubs.c)
        if(NOT _keel_seed_types_inputs)
            target_sources(kova-seed-boot PRIVATE bootstrap/seed_types_stubs.c)
            if(MSVC)
                target_compile_options(kova-seed-boot PRIVATE /experimental:c11atomics)
            endif()
        endif()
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
        target_link_libraries(kova-seed-boot PRIVATE kova_rt_obs_uds)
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
        set(_keel_backend_link_deps kova_llvm_bridge kova_rt ${_keel_static_tls_target}
            "${CMAKE_CURRENT_BINARY_DIR}/CMakeCache.txt" "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt")
        if(TARGET kova_rt_obs_uds)
            list(APPEND _keel_backend_link_deps kova_rt_obs_uds)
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
            kova_rt_compact kova_crypto_rt scripts/gen_backend_rsp.py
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
            legacy_stdio_definitions.lib kernel32.lib ws2_32.lib bcrypt.lib synchronization.lib
            advapi32.lib secur32.lib crypt32.lib user32.lib)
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
        "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt")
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
                set(compile_deps "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt" "${_keel_rewrite_depfile}"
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
            set(compact "$<$<NOT:$<CONFIG:Debug>>:$<TARGET_FILE:kova_rt_compact>>")
        endif()
        set(runtime_core_args "")
        set(runtime_core_dep "")
        if(STAGE1_LINK_RUNTIME_CORE)
            # The response file supplies the first kova_rt scan. Scan it again
            # for native references introduced by kova_rt_core on ELF.
            set(runtime_core_args "$<TARGET_FILE:kova_rt_core>")
            if(NOT APPLE AND NOT WIN32)
                list(APPEND runtime_core_args "$<TARGET_FILE:kova_rt>")
            endif()
            set(runtime_core_dep kova_rt_core)
        endif()
        add_custom_command(OUTPUT "${output}"
            COMMAND ${_keel_stage1_bootstrap_env} ${stats} --action link ${prelink} ${link_mode} --
                "$<TARGET_FILE:kova-seed-boot>" --link-object "${output}"
                ${_keel_seed_link_before} ${link_objects} ${compact} ${STAGE1_LINK_INPUTS} "@${STAGE1_BACKEND_RSP}"
                ${runtime_core_args} "$<TARGET_FILE:kova_crypto_rt>" "${_keel_seed_link_after}"
            DEPENDS "${object}" kova-seed-boot "${STAGE1_BACKEND_RSP}" kova_rt_compact kova_crypto_rt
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
    set(_keel_seed_context_sources
        "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_context_compat.c")
    add_library(keel_seed_context_compat STATIC ${_keel_seed_context_sources})
    set_target_properties(keel_seed_context_compat PROPERTIES C_STANDARD 11 C_STANDARD_REQUIRED ON)
    target_include_directories(keel_seed_context_compat PRIVATE runtime/abi/include)
    target_compile_options(keel_seed_context_compat PRIVATE ${_keel_rt_atomic_flags})
    if(MSVC)
        target_compile_options(keel_seed_context_compat PRIVATE /experimental:c11atomics)
    endif()
    keel_enable_warnings(keel_seed_context_compat)
    set(_keel_seed_context_lib "$<TARGET_FILE:keel_seed_context_compat>")
    set(_keel_seed_context_option "--link-lib=${_keel_seed_context_lib}")

    set(_keel_seed_rt_core_source "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_rt_core_compat.c")
    add_library(keel_seed_rt_core_compat STATIC "${_keel_seed_rt_core_source}")
    target_include_directories(keel_seed_rt_core_compat PRIVATE runtime/abi/include)
    set_target_properties(keel_seed_rt_core_compat PROPERTIES C_STANDARD 11 C_STANDARD_REQUIRED ON)
    target_compile_options(keel_seed_rt_core_compat PRIVATE ${_keel_rt_atomic_flags})
    if(MSVC)
        target_compile_options(keel_seed_rt_core_compat PRIVATE /experimental:c11atomics)
    endif()
    keel_enable_warnings(keel_seed_rt_core_compat)
    set(_keel_seed_rt_core_lib "$<TARGET_FILE:keel_seed_rt_core_compat>")
    set(_keel_seed_rt_core_option "--link-lib=${_keel_seed_rt_core_lib}")
endif()
set(_keel_bootstrap_std_dir "${CMAKE_CURRENT_SOURCE_DIR}/std")
set(_keel_bootstrap_source_root "${CMAKE_CURRENT_SOURCE_DIR}")
set(_keel_bootstrap_entry "${_keel_stage1_entry}")
set(_keel_bootstrap_std_dep)
set(_kova_bootstrap_compiler_version)
set(_keel_bootstrap_needs_key_adapters OFF)
if(KOVA_BOOTSTRAP AND NOT KEEL_BOOTSTRAP_FROM_SEED AND NOT KOVA_BOOTSTRAP MATCHES "\\.py$"
   AND EXISTS "${KOVA_BOOTSTRAP}")
    execute_process(COMMAND "${KOVA_BOOTSTRAP}" --version
        OUTPUT_VARIABLE _kova_bootstrap_version_output
        ERROR_QUIET)
    string(REGEX MATCH "[0-9]+\\.[0-9]+\\.[0-9]+" _kova_bootstrap_compiler_version
        "${_kova_bootstrap_version_output}")
    if(_kova_bootstrap_compiler_version VERSION_GREATER_EQUAL "0.5.0")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
            "${KOVA_BOOTSTRAP}" "${CMAKE_CURRENT_SOURCE_DIR}/cmake/bootstrap_key_probe.kova")
        include(cmake/KovaBootstrapKeyProbe.cmake)
        kova_bootstrap_probe_keys("${KOVA_BOOTSTRAP}" "${CMAKE_CURRENT_SOURCE_DIR}"
            _keel_bootstrap_supports_keys)
        if(NOT _keel_bootstrap_supports_keys)
            set(_keel_bootstrap_needs_key_adapters ON)
        endif()
    endif()
elseif(KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_EQUAL "0.5.0")
    # The pinned seed is materialized later by the build and needs the adapters.
    set(_keel_bootstrap_needs_key_adapters ON)
endif()
if(NOT KOVA_BOOTSTRAP MATCHES "\\.py$"
   AND NOT (KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_GREATER "0.5.0")
   AND NOT (_kova_bootstrap_compiler_version VERSION_GREATER_EQUAL "0.5.0"))
    # The bootstrap compilers only need the shared memory managers in std.mem.
    # Stage the subset supported by their provider contracts and loader.
    set(_keel_bootstrap_inputs "${CMAKE_CURRENT_BINARY_DIR}/stage0-sources")
    set(_keel_bootstrap_prepare_args)
    set(_keel_bootstrap_seed_outputs)
    if(KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_LESS "0.5.0")
        list(APPEND _keel_bootstrap_prepare_args --portable-seed)
    elseif(KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_EQUAL "0.5.0")
        # This seed needs the explicit BuildManifest.lint initializer and the
        # KOV-2058 key-adapter rewrites.
        # The seed compares source paths against resolved stage1/rt links.
        # A symlinked build root (notably /tmp on Darwin) splits type identity.
        file(REAL_PATH "${CMAKE_CURRENT_BINARY_DIR}" _keel_seed_build_root)
        set(_keel_bootstrap_inputs "${_keel_seed_build_root}/stage0-sources-0.5.0")
        list(APPEND _keel_bootstrap_prepare_args --seed-0-5-0)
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
            "${_keel_original_bootstrap_dir}/${CMAKE_SHARED_LIBRARY_PREFIX}kova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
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
elseif(_keel_bootstrap_needs_key_adapters)
    set(_keel_bootstrap_inputs "${CMAKE_CURRENT_BINARY_DIR}/stage0-key-adapters")
    set(_keel_bootstrap_source_root "${_keel_bootstrap_inputs}")
    set(_keel_bootstrap_entry "${_keel_bootstrap_inputs}/${_keel_stage1_entry}")
    set(_keel_bootstrap_std_dir "${_keel_bootstrap_inputs}/std")
    set(_keel_bootstrap_std_dep "${_keel_bootstrap_std_dir}/collections/key.kova")
    add_custom_command(
        OUTPUT "${_keel_bootstrap_std_dep}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/cmake/prepare_stage0_std.py"
            "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_bootstrap_inputs}" mem.kova --seed-key-adapters
        DEPENDS ${_keel_std_sources} ${_keel_bootstrap_source_deps} ${_kova_rt_sources} cmake/prepare_stage0_std.py
        VERBATIM
        COMMENT "Preparing hash key adapters for the selected bootstrap compiler")
    if(KOVA_BOOTSTRAP)
        # Stage the prebuilt bootstrap compiler inside stage0-key-adapters/bin so
        # its distribution trust root matches the staged std/compiler sources.
        set(_keel_bootstrap_bin "${_keel_bootstrap_inputs}/bin")
        set(_keel_staged_bootstrap "${_keel_bootstrap_bin}/kova${CMAKE_EXECUTABLE_SUFFIX}")
        get_filename_component(_keel_original_bootstrap_dir "${KOVA_BOOTSTRAP}" DIRECTORY)
        set(_keel_bootstrap_bridge
            "${_keel_original_bootstrap_dir}/${CMAKE_SHARED_LIBRARY_PREFIX}kova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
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
            COMMENT "Staging the prebuilt compiler with its key-adapter bootstrap sources")
        set(_keel_stage1_bootstrap_command "${_keel_staged_bootstrap}")
        list(APPEND _keel_stage1_bootstrap_dep "${_keel_staged_bootstrap}" ${_keel_bootstrap_bridge_output})
    endif()
elseif(KOVA_BOOTSTRAP)
    # Direct prebuilt KOVA_BOOTSTRAP compilers (e.g. v0.5.2) predate the
    # monorepo x.isa L1 fallback in kova_query_scan.kova. Stage unmodified
    # sources plus ONLY the closed 7-file KOVA_ISA_L1_SOURCES under x/isa so
    # Stage-1 bootstrap builds succeed cleanly without touching the repo tree.
    file(REAL_PATH "${CMAKE_CURRENT_BINARY_DIR}" _keel_direct_build_root)
    set(_keel_bootstrap_inputs "${_keel_direct_build_root}/stage0-direct-l1")
    set(_keel_bootstrap_source_root "${_keel_bootstrap_inputs}")
    set(_keel_bootstrap_entry "${_keel_bootstrap_inputs}/${_keel_stage1_entry}")
    set(_keel_bootstrap_std_dir "${_keel_bootstrap_inputs}/std")
    set(_keel_bootstrap_std_dep "${_keel_bootstrap_inputs}/x/isa/types.kova")
    add_custom_command(
        OUTPUT "${_keel_bootstrap_std_dep}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/cmake/prepare_stage0_std.py"
            "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_bootstrap_inputs}" mem.kova --stage-direct-l1
        COMMAND "${CMAKE_COMMAND}" -E touch_nocreate "${_keel_bootstrap_std_dep}"
        DEPENDS ${_keel_std_sources} ${_keel_bootstrap_source_deps} ${_kova_rt_sources}
                cmake/prepare_stage0_std.py cmake/KovaIsaBootstrapSources.cmake
        VERBATIM
        COMMENT "Staging bootstrap sources with closed kova_isa L1 allowlist")
    set(_keel_bootstrap_bin "${_keel_bootstrap_inputs}/bin")
    set(_keel_staged_bootstrap "${_keel_bootstrap_bin}/kova${CMAKE_EXECUTABLE_SUFFIX}")
    get_filename_component(_keel_original_bootstrap_dir "${KOVA_BOOTSTRAP}" DIRECTORY)
    set(_keel_bootstrap_bridge
        "${_keel_original_bootstrap_dir}/${CMAKE_SHARED_LIBRARY_PREFIX}kova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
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
        COMMENT "Staging direct bootstrap compiler with kova_isa L1 sources")
    set(_keel_stage1_bootstrap_command "${_keel_staged_bootstrap}")
    list(APPEND _keel_stage1_bootstrap_dep "${_keel_staged_bootstrap}" ${_keel_bootstrap_bridge_output})
endif()
set(_keel_bootstrap_std_env
    "KOVA_SOURCE_ROOT=${_keel_bootstrap_source_root}"
    "KEEL_SOURCE_ROOT=${_keel_bootstrap_source_root}"
    "KEEL_INSTALLED_ROOT=${_keel_bootstrap_source_root}"
    "KOVA_STD_DIR=${_keel_bootstrap_std_dir}" "KEEL_STD_DIR=${_keel_bootstrap_std_dir}")
if(KEEL_BOOTSTRAP_FROM_SEED AND _kova_seed_compiler_version VERSION_EQUAL "0.5.0")
    # This seed still reads cached SDK facts with KOVA_NO_CACHE enabled.
    # Scope those facts to the staged SDK, which is replaced on restaging.
    list(APPEND _keel_bootstrap_std_env
        "KOVA_GLOBAL_CACHE_DIR=${_keel_bootstrap_inputs}/cache"
        "KEEL_GLOBAL_CACHE_DIR=${_keel_bootstrap_inputs}/cache")
endif()
set(_kova_bootstrap_compat_deps)
if(KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    # The checked-in portable bitcode seed predates the libkova_rt rename and
    # still probes KEEL_RT_LIB and sibling libkeel_* archives during --self-link.
    set(_kova_bootstrap_compat_keel_rt
        "${_keel_seed_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_rt${CMAKE_STATIC_LIBRARY_SUFFIX}")
    set(_kova_bootstrap_compat_outputs
        "${_kova_bootstrap_compat_keel_rt}"
        "${_keel_seed_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_crypto_rt${CMAKE_STATIC_LIBRARY_SUFFIX}"
        "${_keel_seed_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_rt_compact${CMAKE_STATIC_LIBRARY_SUFFIX}")
    set(_kova_bootstrap_compat_commands
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_seed_dir}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_rt>" "${_kova_bootstrap_compat_keel_rt}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_crypto_rt>"
            "${_keel_seed_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_crypto_rt${CMAKE_STATIC_LIBRARY_SUFFIX}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_rt_compact>"
            "${_keel_seed_dir}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_rt_compact${CMAKE_STATIC_LIBRARY_SUFFIX}")
    if(NOT ("${CMAKE_STATIC_LIBRARY_PREFIX}" STREQUAL "lib" AND "${CMAKE_STATIC_LIBRARY_SUFFIX}" STREQUAL ".a"))
        list(APPEND _kova_bootstrap_compat_outputs
            "${_keel_seed_dir}/libkeel_rt.a"
            "${_keel_seed_dir}/libkeel_crypto_rt.a"
            "${_keel_seed_dir}/libkeel_rt_compact.a")
        list(APPEND _kova_bootstrap_compat_commands
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_rt>" "${_keel_seed_dir}/libkeel_rt.a"
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_crypto_rt>" "${_keel_seed_dir}/libkeel_crypto_rt.a"
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:kova_rt_compact>" "${_keel_seed_dir}/libkeel_rt_compact.a")
    endif()
    add_custom_command(
        OUTPUT ${_kova_bootstrap_compat_outputs}
        ${_kova_bootstrap_compat_commands}
        DEPENDS kova_rt kova_crypto_rt kova_rt_compact
        VERBATIM
        COMMENT "Staging cold-seed bootstrap runtime compatibility archives"
    )
    set(_kova_bootstrap_compat_deps ${_kova_bootstrap_compat_outputs})
    list(APPEND _keel_bootstrap_std_env
        "KOVA_RT_LIB=$<TARGET_FILE:kova_rt>"
        "KEEL_RT_LIB=${_kova_bootstrap_compat_keel_rt}")
elseif(NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    set(_kova_bootstrap_compat_deps kova_rt kova_crypto_rt kova_rt_compact)
    list(APPEND _keel_bootstrap_std_env
        "KOVA_RT_LIB=$<TARGET_FILE:kova_rt>")
endif()
if(KEEL_BOOTSTRAP_FROM_SEED)
    # The frozen v0.5.0 seed marks cross-package shared generic specializations
    # (e.g. x.isa WReg/Gpr32 helpers instantiated by both direct_* and ct_jit)
    # as PRUNABLE_LOCAL (internal linkage) while emitting external references
    # from other CGUs. Disable shared-generics hoisting for the Stage-0 seed only.
    # Also serialize LLVM CGU lowering during cold-seed bootstrap so the 0.5.0
    # seed stays well below the 12 GiB aggregate RSS ratchet.
    list(APPEND _keel_bootstrap_std_env
        "KOVA_SHARE_GENERICS=0"
        "KEEL_CGU_JOBS=1"
        "KOVA_CGU_JOBS=1")
    if(UNIX)
        # The portable seed emits suspension attributes after debug metadata.
        # O2 omits that metadata until the current compiler takes over.
        set(_keel_stage1_debug_opt --opt=2)
    endif()
    add_library(keel_seed_budget_override OBJECT bootstrap/seed_budget_override.c)
    set_target_properties(keel_seed_budget_override PROPERTIES C_STANDARD 11 C_STANDARD_REQUIRED ON)
    keel_enable_warnings(keel_seed_budget_override)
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
                ${_keel_seed_mem_inputs} ${_keel_seed_types_inputs} ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs} ${_keel_seed_llvm_bridge_inputs}
                "${_keel_seed_context_lib}"
                "${_keel_seed_rt_core_lib}"
                "@${_keel_bootstrap_link_rsp}" "${_keel_seed_link_after}"
        DEPENDS kova-seed-boot kova_rt kova_crypto_rt kova_rt_compact
                "${_keel_seed_context_lib}" "${_keel_seed_rt_core_lib}" $<TARGET_OBJECTS:keel_seed_wait_stubs>
                ${_keel_seed_mem_inputs} ${_keel_seed_types_inputs} ${_keel_seed_fs_cache_inputs} ${_keel_seed_debug_os_inputs} ${_keel_seed_llvm_bridge_inputs}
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
            "KOVA_BACKEND_RSP=${_keel_bootstrap_link_rsp}"
            "KEEL_BACKEND_RSP=${_keel_bootstrap_link_rsp}"
            "KOVA_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
            "KOVA_NO_CACHE=1"
            "$<$<CONFIG:Debug>:KEEL_CGU_JOBS=1>"
            "KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1"
            ${_keel_seed_worker_env}
        COMPILE ${_keel_stage1_bootstrap_command} build "${_keel_bootstrap_entry}"
            --self-link ${_keel_seed_context_option} ${_keel_seed_rt_core_option}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
        LINK_INPUTS ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib} ${_keel_seed_fs_cache_inputs}
            "$<$<PLATFORM_ID:Windows>:${_keel_seed_sched_inputs}>"
        DEPENDS ${_keel_stage1_bootstrap_dep} "${_keel_bootstrap_link_rsp}" ${_keel_stage1_dll}
                ${_keel_bootstrap_std_dep} ${_kova_bootstrap_compat_deps} ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib})
else()
# Compiler-only builds that already link a prebuilt libkova_rt_core.a must not
# pass the seed compat archives via --link-lib, or their weak fallback stubs
# (e.g. kova_reactor_sleep_timed returning -1) win ahead of libkova_rt_core.a.
set(_keel_stage1_has_prebuilt_rt_core OFF)
if(_keel_compiler_only)
    foreach(_keel_backend_input IN LISTS _keel_prebuilt_backend_inputs)
        get_filename_component(_keel_backend_input_name "${_keel_backend_input}" NAME)
        if(_keel_backend_input_name STREQUAL "libkova_rt_core.a")
            set(_keel_stage1_has_prebuilt_rt_core ON)
            break()
        endif()
    endforeach()
endif()
set(_keel_stage1_compat_options ${_keel_seed_context_option} ${_keel_seed_rt_core_option})
set(_keel_stage1_compat_deps ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib})
if(_keel_stage1_has_prebuilt_rt_core)
    set(_keel_stage1_compat_options)
    set(_keel_stage1_compat_deps)
endif()
add_custom_command(
    OUTPUT "${_keel_stage1_exe}"
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
    # Installed Stage-0 compilers default to their packaged std and prefer KOVA_STD_DIR.
    COMMAND ${_keel_stage1_bootstrap_env}
            ${_keel_bootstrap_std_env}
            "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KOVA_NO_CACHE=1"
            ${_keel_seed_worker_env}
            ${_keel_stage1_bootstrap_command}
            build "${_keel_bootstrap_entry}"
            -o "${_keel_stage1_exe}"
            --self-link ${_keel_stage1_compat_options}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
            ${_keel_bootstrap_depfile_arg}
    ${_keel_bootstrap_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_stage1_source_deps} ${_keel_stage1_bootstrap_dep} "${_keel_backend_rsp}"
            ${_keel_prebuilt_backend_inputs} ${_keel_stage1_dll} ${_keel_bootstrap_std_dep} ${_kova_bootstrap_compat_deps} ${_keel_stage1_compat_deps}
    ${_keel_bootstrap_depfile_keyword}
    VERBATIM
    COMMENT "${_keel_stage1_bootstrap_message}"
)
endif()
endif()
