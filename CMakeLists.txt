cmake_minimum_required(VERSION 3.20)

set(KOVA_BOOTSTRAP "" CACHE FILEPATH
    "Optional path to an existing kova executable or Python wrapper to bootstrap Stage-1")
set(_keel_bootstrap_cgu_default 4)
if(NOT "$ENV{KEEL_CGU_COUNT}" STREQUAL "")
    set(_keel_bootstrap_cgu_default "$ENV{KEEL_CGU_COUNT}")
endif()
set(KOVA_BOOTSTRAP_CGU_COUNT "${_keel_bootstrap_cgu_default}" CACHE STRING
    "Compiler bootstrap CGU count (1..64 or auto); defaults to KEEL_CGU_COUNT or 4")
if(NOT KOVA_BOOTSTRAP_CGU_COUNT MATCHES "^(auto|[1-9]|[1-5][0-9]|6[0-4])$")
    message(FATAL_ERROR "KOVA_BOOTSTRAP_CGU_COUNT must be an integer from 1 to 64 or auto")
endif()
set(KEEL_BOOTSTRAP_BACKEND_RSP "" CACHE FILEPATH
    "Prebuilt backend linker response file for a compiler-only build with KOVA_BOOTSTRAP")

option(KOVA_STATIC_TOOLCHAIN
    "Build static/self-contained host compiler binaries (Linux musl -static, macOS 13.0 static archives, Windows /MT)"
    OFF)
option(KOVA_STATIC_DIST "Build with the static distribution toolchain" OFF)
option(KOVA_RT_PURE_TYPES "Use Kova implementations of native runtime data structures" OFF)
option(KOVA_BUILD_THIN_CLIENT "Build the zero-LLVM kova-thin daemon client executable" ON)
if(KOVA_STATIC_DIST)
    set(KOVA_STATIC_TOOLCHAIN ON)
endif()
set(KEEL_SHARED_LLVM_BRIDGE AUTO CACHE STRING
    "Use a shared LLVM bridge (AUTO enables it for supported single-config development builds)")
set_property(CACHE KEEL_SHARED_LLVM_BRIDGE PROPERTY STRINGS AUTO ON OFF)
if(KEEL_SHARED_LLVM_BRIDGE STREQUAL "AUTO")
    set(_keel_auto_shared_bridge TRUE)
    set(KEEL_SHARED_LLVM_BRIDGE OFF)
endif()
if(KEEL_SHARED_LLVM_BRIDGE AND KOVA_STATIC_TOOLCHAIN)
    message(FATAL_ERROR "Static toolchain/distribution builds are incompatible with KEEL_SHARED_LLVM_BRIDGE=ON")
endif()
set(KEEL_LAZY_LLVM_BRIDGE AUTO CACHE STRING
    "Lazy-load the LLVM/LLD C++ bridge via dlopen so host kova binaries do not eagerly link libLLVM (AUTO enables on macOS/Linux shared-LLVM builds)")
set_property(CACHE KEEL_LAZY_LLVM_BRIDGE PROPERTY STRINGS AUTO ON OFF)
set(_keel_auto_lazy_bridge FALSE)
if(KEEL_LAZY_LLVM_BRIDGE STREQUAL "AUTO")
    set(_keel_auto_lazy_bridge TRUE)
    set(KEEL_LAZY_LLVM_BRIDGE OFF)
endif()
if(KEEL_LAZY_LLVM_BRIDGE)
    if(KOVA_STATIC_TOOLCHAIN)
        message(FATAL_ERROR "Static toolchain/distribution builds are incompatible with KEEL_LAZY_LLVM_BRIDGE=ON")
    endif()
    if(CMAKE_HOST_WIN32)
        message(FATAL_ERROR "KEEL_LAZY_LLVM_BRIDGE=ON is supported only on POSIX hosts (macOS/Linux)")
    endif()
    if(KEEL_SHARED_LLVM_BRIDGE)
        message(FATAL_ERROR "KEEL_LAZY_LLVM_BRIDGE=ON is incompatible with KEEL_SHARED_LLVM_BRIDGE=ON")
    endif()
    set(_keel_auto_shared_bridge FALSE)
endif()
option(KOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC "Use an explicitly selected static bootstrap compiler" OFF)
set(KOVA_MUSL_SYSROOT "" CACHE PATH
    "Path to the musl sysroot prefix used when KOVA_STATIC_TOOLCHAIN=ON on Linux")
if(KOVA_STATIC_TOOLCHAIN)
    if(CMAKE_HOST_APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
        set(CMAKE_OSX_DEPLOYMENT_TARGET "13.0" CACHE STRING "Minimum macOS deployment target" FORCE)
    endif()
    if(CMAKE_HOST_WIN32 AND NOT CMAKE_MSVC_RUNTIME_LIBRARY)
        set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded" CACHE STRING "MSVC runtime library" FORCE)
    endif()
    if(CMAKE_HOST_SYSTEM_NAME STREQUAL "Linux" AND NOT KOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC)
        set(KOVA_BOOTSTRAP "")
        set(KOVA_PREBUILT_COMPILER "")
        set(KEEL_PREBUILT_STAGE1_COMPILER "")
        set(KEEL_BOOTSTRAP_FROM_SEED ON CACHE BOOL
            "Bootstrap Stage-1 from bootstrap/stage1_seed.bc via the LLVM bridge" FORCE)
    endif()
endif()

set(KOVA_PREBUILT_COMPILER "" CACHE FILEPATH "Optional prebuilt Stage-1 Kova compiler")
set(KEEL_PREBUILT_LLVM_BRIDGE "" CACHE FILEPATH
    "Optional host bridge archive or shared library with multicall worker support")
set(KEEL_PREBUILT_LLVM_BRIDGE_IMPLIB "" CACHE FILEPATH
    "Import library for a prebuilt Windows shared LLVM bridge")
if(KEEL_SHARED_LLVM_BRIDGE AND KEEL_PREBUILT_LLVM_BRIDGE)
    set(_keel_prebuilt_shared_bridge TRUE)
endif()
include(cmake/kova_cache.cmake)
option(KEEL_CACHE_STAGE1_OBJECTS "Separate native Stage-1 compilation and linking" OFF)
set(_keel_exact_depfile_default OFF)
if(CMAKE_GENERATOR MATCHES "^Ninja")
    set(_keel_exact_depfile_default ON)
endif()
option(KOVA_COMPILER_OBS_LITE "Build self-hosted kova with --obs=lite and emit build/kova.kova_sym" ON)
option(KOVA_USE_EXACT_DEPFILE "Use kova --emit-depfile with Ninja DEPFILE for self-hosted compiler edges"
    ${_keel_exact_depfile_default})
if(KOVA_USE_EXACT_DEPFILE AND NOT CMAKE_GENERATOR MATCHES "^Ninja")
    message(FATAL_ERROR "KOVA_USE_EXACT_DEPFILE requires a Ninja generator")
endif()
set(KEEL_PREBUILT_STAGE1_OBJECTS "" CACHE PATH "Directory of verified Stage-1 link objects")
set(KEEL_PREBUILT_RUNTIME_CORE_DIR "" CACHE PATH "Directory of the verified Kova runtime archive")
set(KEEL_RUNTIME_CORE_PRODUCER_KEY "" CACHE STRING "Cache key of the compiler producing the Kova runtime")

set(_keel_backend_candidate "${KEEL_BOOTSTRAP_BACKEND_RSP}")
set(_keel_prebuilt_backend_inputs "")
if(KOVA_PREBUILT_COMPILER AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    if(KOVA_BOOTSTRAP AND NOT KOVA_BOOTSTRAP STREQUAL KOVA_PREBUILT_COMPILER)
        message(FATAL_ERROR "KOVA_PREBUILT_COMPILER and KOVA_BOOTSTRAP select different compilers")
    endif()
    set(KOVA_BOOTSTRAP "${KOVA_PREBUILT_COMPILER}")
    set(KEEL_BOOTSTRAP_FROM_SEED OFF)
    if(NOT KEEL_BOOTSTRAP_BACKEND_RSP AND NOT KEEL_CACHE_STAGE1_OBJECTS AND NOT KEEL_SHARED_LLVM_BRIDGE)
        get_filename_component(_keel_prebuilt_dir "${KOVA_PREBUILT_COMPILER}" DIRECTORY)
        if(EXISTS "${_keel_prebuilt_dir}/keel_backend_libs.rsp")
            set(_keel_backend_candidate "${_keel_prebuilt_dir}/keel_backend_libs.rsp")
        endif()
    endif()
endif()

if(_keel_backend_candidate)
    include(cmake/KeelBootstrapBackend.cmake)
    keel_read_bootstrap_backend("${_keel_backend_candidate}" _keel_prebuilt_backend_inputs _keel_backend_error)
    if(NOT _keel_backend_error AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
        keel_check_bootstrap_host_shims("${_keel_backend_candidate}" _keel_backend_error
            ${_keel_prebuilt_backend_inputs})
    endif()
    if(NOT _keel_backend_error)
        set(KEEL_BOOTSTRAP_BACKEND_RSP "${_keel_backend_candidate}")
    elseif(KEEL_BOOTSTRAP_BACKEND_RSP)
        message(FATAL_ERROR "${_keel_backend_error}")
    else()
        message(STATUS "${_keel_backend_error}. Building the native runtime with the prebuilt compiler.")
        set(_keel_prebuilt_backend_inputs "")
    endif()
endif()

if(KEEL_BOOTSTRAP_BACKEND_RSP AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    set(_keel_compiler_only ON)
    project(kova VERSION 0.5.0 LANGUAGES NONE)
elseif(KEEL_PREBUILT_LLVM_BRIDGE AND NOT _keel_prebuilt_shared_bridge AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    project(kova VERSION 0.5.0 LANGUAGES C)
else()
    project(kova VERSION 0.5.0 LANGUAGES C CXX)
endif()
if(APPLE AND CMAKE_CXX_COMPILER_LOADED)
    include(CheckCXXCompilerFlag)
    check_cxx_compiler_flag("-fno-typed-cxx-new-delete" KOVA_CXX_SUPPORTS_NO_TYPED_NEW_DELETE)
    if(KOVA_CXX_SUPPORTS_NO_TYPED_NEW_DELETE)
        add_compile_options($<$<COMPILE_LANGUAGE:CXX>:-fno-typed-cxx-new-delete>)
    endif()
endif()
include(cmake/kova_local_bootstrap_cache.cmake)
get_property(_keel_multi_config GLOBAL PROPERTY GENERATOR_IS_MULTI_CONFIG)
string(TOUPPER "${CMAKE_BUILD_TYPE}" _keel_build_type)
if(NOT _keel_multi_config AND _keel_build_type MATCHES "^(|DEBUG|RELWITHDEBINFO)$"
   AND NOT KOVA_STATIC_TOOLCHAIN AND NOT CMAKE_CROSSCOMPILING
   AND CMAKE_SYSTEM_NAME MATCHES "^(Darwin|Linux)$")
    set(_keel_development_config TRUE)
endif()
if(_keel_auto_shared_bridge AND _keel_development_config AND NOT _keel_compiler_only
   AND NOT KEEL_PREBUILT_LLVM_BRIDGE AND NOT KOVA_PREBUILT_COMPILER AND NOT KEEL_LINK_LLVM_DYLIB)
    set(KEEL_SHARED_LLVM_BRIDGE ON)
endif()
if(_keel_compiler_only)
    include(cmake/KeelSharedLlvmBridge.cmake)
endif()

keel_enable_compiler_cache()
if(KEEL_CACHE_STAGE1_OBJECTS AND KEEL_BOOTSTRAP_BACKEND_RSP)
    message(FATAL_ERROR "Stage-1 object caching requires the local toolchain link rules")
endif()

option(KEEL_BOOTSTRAP_FROM_SEED
    "Bootstrap Stage-1 from bootstrap/stage1_seed.bc via the LLVM bridge"
    ON)
option(KEEL_ENABLE_SLOW_BOOTSTRAP_TEST "Run the full cold-seed bootstrap dependency test" OFF)
option(KEEL_LINUX_CI_TEST_SHARDS "Split the golden tests and apply Linux CI scheduling costs" OFF)
option(KEEL_SPLIT_SLOW_CTESTS "Split heavy end-to-end CTest suites into parallel shards" OFF)
option(KEEL_LLVM_RELEASE
    "Require static LLVM and LLD with only the host and WebAssembly target families for Release builds"
    OFF)
if(KOVA_STATIC_TOOLCHAIN)
    set(KEEL_LINK_LLVM_DYLIB OFF CACHE BOOL "" FORCE)
    if(WIN32 AND NOT CMAKE_MSVC_RUNTIME_LIBRARY MATCHES "^MultiThreaded(Debug)?$")
        message(FATAL_ERROR "KOVA_STATIC_TOOLCHAIN requires CMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded (/MT)")
    endif()
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        if(CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
            set(_keel_musl_triple "aarch64-unknown-linux-musl")
        else()
            set(_keel_musl_triple "x86_64-unknown-linux-musl")
        endif()
        if(KOVA_MUSL_SYSROOT)
            if(NOT EXISTS "${KOVA_MUSL_SYSROOT}/lib/libc.a" OR NOT EXISTS "${KOVA_MUSL_SYSROOT}/lib/crt1.o")
                message(FATAL_ERROR "KOVA_MUSL_SYSROOT=${KOVA_MUSL_SYSROOT} is missing lib/libc.a or lib/crt1.o")
            endif()
            set(_keel_musl_compile_options
                "--target=${_keel_musl_triple}" "--sysroot=${KOVA_MUSL_SYSROOT}"
                $<$<COMPILE_LANGUAGE:CXX>:-nostdinc++>
                $<$<COMPILE_LANGUAGE:CXX>:-isystem>
                $<$<COMPILE_LANGUAGE:CXX>:${KOVA_MUSL_SYSROOT}/include/c++/v1>
                $<$<COMPILE_LANGUAGE:CXX>:-D_LIBCPP_HAS_MUSL_LIBC=1>)
        else()
            message(FATAL_ERROR "KOVA_STATIC_TOOLCHAIN requires KOVA_MUSL_SYSROOT on Linux")
        endif()
        set(_keel_musl_link_options
            "--target=${_keel_musl_triple}" "--sysroot=${KOVA_MUSL_SYSROOT}"
            -fuse-ld=lld --rtlib=compiler-rt --unwindlib=none -static -Wl,-z,stack-size=33554432)
        add_compile_options(${_keel_musl_compile_options})
        add_link_options(${_keel_musl_link_options})
    endif()
endif()

get_property(_keel_llvm_targets_help CACHE KEEL_LLVM_TARGETS PROPERTY HELPSTRING)
if(_keel_llvm_targets_help STREQUAL "Release LLVM target families")
    # Drop the release helper's cache entry left by older configurations.
    unset(KEEL_LLVM_TARGETS CACHE)
    unset(_keel_llvm_targets_help)
endif()

if(NOT _keel_compiler_only AND NOT KEEL_PREBUILT_LLVM_BRIDGE
   AND KEEL_LLVM_RELEASE AND CMAKE_BUILD_TYPE STREQUAL "Release")
    get_property(_keel_llvm_targets_type CACHE KEEL_LLVM_TARGETS PROPERTY TYPE)
    set(_keel_llvm_targets_value "$CACHE{KEEL_LLVM_TARGETS}")
    include(cmake/llvm_release/targets.cmake)

    # Keep the helper's normal variable for component mapping and preserve
    # the ordinary cache across its immediate and deferred writes.
    function(_keel_restore_llvm_targets_cache)
        if(DEFINED _keel_llvm_targets_type)
            set_property(CACHE KEEL_LLVM_TARGETS PROPERTY TYPE "${_keel_llvm_targets_type}")
            set_property(CACHE KEEL_LLVM_TARGETS PROPERTY VALUE "${_keel_llvm_targets_value}")
            set_property(CACHE KEEL_LLVM_TARGETS PROPERTY HELPSTRING "${_keel_llvm_targets_help}")
        else()
            unset(KEEL_LLVM_TARGETS CACHE)
        endif()
    endfunction()
    _keel_restore_llvm_targets_cache()
    cmake_language(DEFER CALL _keel_restore_llvm_targets_cache)
endif()

if(KEEL_BOOTSTRAP_SEED STREQUAL "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir")
    unset(KEEL_BOOTSTRAP_SEED CACHE)
endif()
set(KEEL_BOOTSTRAP_SEED "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.bc" CACHE FILEPATH
    "Path to the Stage-1 LLVM bitcode bootstrap seed used when KEEL_BOOTSTRAP_FROM_SEED is ON")

if(KEEL_PREBUILT_STAGE1_COMPILER)
    if(NOT EXISTS "${KEEL_PREBUILT_STAGE1_COMPILER}" OR IS_DIRECTORY "${KEEL_PREBUILT_STAGE1_COMPILER}")
        message(FATAL_ERROR "KEEL_PREBUILT_STAGE1_COMPILER must point to an existing executable")
    endif()
else()
    if(KOVA_BOOTSTRAP AND KEEL_BOOTSTRAP_FROM_SEED)
        message(FATAL_ERROR "Specify at most one of KOVA_BOOTSTRAP or KEEL_BOOTSTRAP_FROM_SEED=ON")
    endif()
    if(NOT KEEL_BOOTSTRAP_FROM_SEED AND NOT KOVA_BOOTSTRAP)
        message(FATAL_ERROR "Enable KEEL_BOOTSTRAP_FROM_SEED or set KOVA_BOOTSTRAP")
    endif()
endif()

find_package(Python3 REQUIRED COMPONENTS Interpreter)

# Resolve the standard seed at configure time so the same verified path is used
# by the build and installation, including after the tracked assets are removed.
set(_kova_seed_manifest "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/SEED_MANIFEST.txt")
set(KOVA_BOOTSTRAP_SEED_MANIFEST "${_kova_seed_manifest}" CACHE FILEPATH
    "Manifest used to verify the Stage-1 bitcode seed at materialization")
set(_kova_seed_compiler_version "0.4.5")
if(EXISTS "${KOVA_BOOTSTRAP_SEED_MANIFEST}")
    file(STRINGS "${KOVA_BOOTSTRAP_SEED_MANIFEST}" _kova_seed_version_line
         REGEX "^compiler_version=")
    if(_kova_seed_version_line)
        string(REGEX REPLACE "^compiler_version=" "" _kova_seed_compiler_version
               "${_kova_seed_version_line}")
    endif()
endif()
set(_kova_seed_fetcher "${CMAKE_CURRENT_SOURCE_DIR}/scripts/fetch_bootstrap_seeds.py")
set(_kova_seed_default "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.bc")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_kova_seed_manifest}" "${_kova_seed_fetcher}")
execute_process(COMMAND "${Python3_EXECUTABLE}" "${_kova_seed_fetcher}"
    --manifest "${_kova_seed_manifest}" --format json
    RESULT_VARIABLE _kova_seed_result OUTPUT_VARIABLE _kova_seed_paths
    ERROR_VARIABLE _kova_seed_error OUTPUT_STRIP_TRAILING_WHITESPACE)
if(NOT _kova_seed_result STREQUAL "0")
    message(FATAL_ERROR "Bootstrap seed resolution failed: ${_kova_seed_error}")
endif()
string(JSON _kova_seed_bitcode GET "${_kova_seed_paths}" bitcode)
string(JSON _kova_seed_cbpir GET "${_kova_seed_paths}" cbpir)
if(KEEL_BOOTSTRAP_SEED STREQUAL _kova_seed_default)
    # Keep the cache entry unchanged so subsequent configurations re-resolve it.
    set(KEEL_BOOTSTRAP_SEED "${_kova_seed_bitcode}")
endif()
include(cmake/KeelToolchainCache.cmake)

function(keel_enable_warnings target)
    if(MSVC)
        target_compile_options(${target} PRIVATE
            $<$<COMPILE_LANGUAGE:CXX>:/W4 /utf-8>
            $<$<COMPILE_LANGUAGE:C>:/W3 /utf-8 /experimental:c11atomics>
        )
    else()
        target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
    endif()
    if(WIN32)
        target_compile_definitions(${target} PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
    endif()
endfunction()

# The legacy compiler-only build gets its native inputs from the response file.
if(NOT _keel_compiler_only)
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_C_STANDARD 11)
if(MSVC)
    add_compile_options($<$<COMPILE_LANGUAGE:C>:/experimental:c11atomics>)
endif()
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Cross-platform LLVM 23 & LLD 23 discovery (Linux x86_64 / macOS arm64 / Windows x86_64)
if(NOT _keel_prebuilt_shared_bridge)
set(_keel_llvm_hints "")
set(_keel_lld_hints "")
if(DEFINED ENV{LLD_ROOT} AND NOT "$ENV{LLD_ROOT}" STREQUAL "")
    list(APPEND _keel_lld_hints "$ENV{LLD_ROOT}/lib/cmake/lld")
endif()
if(DEFINED ENV{LLVM_ROOT} AND NOT "$ENV{LLVM_ROOT}" STREQUAL "")
    list(APPEND _keel_llvm_hints "$ENV{LLVM_ROOT}/lib/cmake/llvm")
    list(APPEND _keel_lld_hints  "$ENV{LLVM_ROOT}/lib/cmake/lld")
endif()

if(APPLE)
    list(APPEND _keel_llvm_hints
        "/opt/homebrew/opt/llvm/lib/cmake/llvm"
        "/usr/local/opt/llvm/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "/opt/homebrew/opt/lld/lib/cmake/lld"
        "/opt/homebrew/opt/llvm/lib/cmake/lld"
        "/usr/local/opt/lld/lib/cmake/lld"
        "/usr/local/opt/llvm/lib/cmake/lld"
    )
elseif(WIN32)
    list(APPEND _keel_llvm_hints
        "C:/Program Files/LLVM/lib/cmake/llvm"
        "C:/llvm/lib/cmake/llvm"
        "C:/msys64/clang64/lib/cmake/llvm"
        "C:/msys64/ucrt64/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "C:/Program Files/LLVM/lib/cmake/lld"
        "C:/llvm/lib/cmake/lld"
        "C:/msys64/clang64/lib/cmake/lld"
        "C:/msys64/ucrt64/lib/cmake/lld"
    )

    # The pinned Windows SDK relocates vcpkg's static dependencies beside LLVM.
    # LLVMConfig.cmake resolves ZLIB, zstd, and LibXml2 before importing its
    # targets, so make those packages discoverable before find_package(LLVM).
    function(_keel_require_sdk_path source path root)
        if(NOT IS_ABSOLUTE "${path}" OR NOT EXISTS "${path}")
            message(FATAL_ERROR "${source} must reference an existing SDK path, got '${path}'")
        endif()
        if(POLICY CMP0152)
            cmake_policy(SET CMP0152 NEW)
        endif()
        file(REAL_PATH "${root}" sdk_prefix)
        file(REAL_PATH "${path}" resolved_path)
        if(CMAKE_HOST_WIN32)
            string(TOLOWER "${sdk_prefix}" sdk_prefix)
            string(TOLOWER "${resolved_path}" resolved_path)
        endif()
        cmake_path(IS_PREFIX sdk_prefix "${resolved_path}" NORMALIZE in_sdk)
        if(NOT in_sdk)
            message(FATAL_ERROR "${source} points outside the Windows SDK: '${path}'")
        endif()
    endfunction()

    set(_keel_windows_llvm_root "")
    if(NOT "$ENV{LLVM_ROOT}" STREQUAL "")
        file(TO_CMAKE_PATH "$ENV{LLVM_ROOT}" _keel_windows_llvm_root)
        cmake_path(ABSOLUTE_PATH _keel_windows_llvm_root)
    endif()
    set(_keel_vcpkg_static_prefix "")
    if(VCPKG_INSTALLED_DIR)
        file(TO_CMAKE_PATH "${VCPKG_INSTALLED_DIR}" _keel_vcpkg_installed_dir)
        if(KOVA_STATIC_TOOLCHAIN AND _keel_windows_llvm_root)
            cmake_path(ABSOLUTE_PATH _keel_vcpkg_installed_dir)
            _keel_require_sdk_path(VCPKG_INSTALLED_DIR
                "${_keel_vcpkg_installed_dir}" "${_keel_windows_llvm_root}")
        endif()
        set(_keel_vcpkg_static_prefix "${_keel_vcpkg_installed_dir}/x64-windows-static")
    elseif(_keel_windows_llvm_root)
        set(_keel_vcpkg_static_prefix "${_keel_windows_llvm_root}/vcpkg-installed/x64-windows-static")
    endif()
    if(KOVA_STATIC_TOOLCHAIN)
        if(NOT _keel_vcpkg_static_prefix)
            message(FATAL_ERROR "Windows static toolchain requires VCPKG_INSTALLED_DIR or LLVM_ROOT")
        endif()
        if(NOT IS_DIRECTORY "${_keel_vcpkg_static_prefix}/lib")
            message(FATAL_ERROR "Windows static toolchain SDK is missing ${_keel_vcpkg_static_prefix}/lib")
        endif()
        if(_keel_windows_llvm_root)
            _keel_require_sdk_path("Windows static toolchain vcpkg prefix"
                "${_keel_vcpkg_static_prefix}" "${_keel_windows_llvm_root}")
        endif()
    endif()
    if(_keel_vcpkg_static_prefix AND IS_DIRECTORY "${_keel_vcpkg_static_prefix}/lib")
        function(_keel_require_sdk_target target)
            get_property(configurations TARGET "${target}" PROPERTY IMPORTED_CONFIGURATIONS)
            set(location_properties IMPORTED_LOCATION IMPORTED_IMPLIB)
            foreach(config IN ITEMS RELEASE NOCONFIG ${configurations})
                string(TOUPPER "${config}" config)
                list(APPEND location_properties "IMPORTED_LOCATION_${config}" "IMPORTED_IMPLIB_${config}")
            endforeach()
            list(REMOVE_DUPLICATES location_properties)
            set(has_location FALSE)
            foreach(property IN LISTS location_properties)
                get_target_property(location "${target}" "${property}")
                if(location)
                    _keel_require_sdk_path("${target} ${property}" "${location}" "${_keel_vcpkg_static_prefix}")
                    set(has_location TRUE)
                endif()
            endforeach()
            if(NOT has_location)
                message(FATAL_ERROR "${target} has no imported library location in the Windows SDK")
            endif()
            get_target_property(includes "${target}" INTERFACE_INCLUDE_DIRECTORIES)
            if(includes)
                foreach(include_dir IN LISTS includes)
                    _keel_require_sdk_path("${target} include directory" "${include_dir}" "${_keel_vcpkg_static_prefix}")
                endforeach()
            endif()
        endfunction()

        list(PREPEND CMAKE_PREFIX_PATH "${_keel_vcpkg_static_prefix}")
        set(ZLIB_USE_STATIC_LIBS ON)
        set(ZLIB_ROOT "${_keel_vcpkg_static_prefix}")
        # A cached find result bypasses NO_DEFAULT_PATH, even after the SDK moves.
        foreach(result IN ITEMS _keel_sdk_zlib _keel_sdk_zlib_include
                                _keel_vcpkg_zstd _keel_vcpkg_libxml2 _keel_vcpkg_libxml2_include)
            unset(${result} CACHE)
            set(${result} "${result}-NOTFOUND")
        endforeach()
        find_library(_keel_sdk_zlib NAMES libzs zlibstatic zlib
            PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
        find_path(_keel_sdk_zlib_include NAMES zlib.h
            PATHS "${_keel_vcpkg_static_prefix}/include" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
        _keel_require_sdk_path(ZLIB_LIBRARY "${_keel_sdk_zlib}" "${_keel_vcpkg_static_prefix}")
        _keel_require_sdk_path(ZLIB_INCLUDE_DIR "${_keel_sdk_zlib_include}" "${_keel_vcpkg_static_prefix}")
        unset(ZLIB_LIBRARY)
        unset(ZLIB_INCLUDE_DIR)
        set(ZLIB_LIBRARY "${_keel_sdk_zlib}" CACHE FILEPATH "Windows SDK zlib library" FORCE)
        set(ZLIB_INCLUDE_DIR "${_keel_sdk_zlib_include}" CACHE PATH "Windows SDK zlib headers" FORCE)
        # The vcpkg wrapper and FindZLIB also consult configuration-specific results.
        unset(ZLIB_LIBRARY_RELEASE CACHE)
        unset(ZLIB_LIBRARY_DEBUG CACHE)
        set(ZLIB_LIBRARY_RELEASE "${_keel_sdk_zlib}")
        set(ZLIB_LIBRARY_DEBUG "ZLIB_LIBRARY_DEBUG-NOTFOUND")
        if(NOT TARGET ZLIB::ZLIB)
            find_package(ZLIB MODULE REQUIRED)
        endif()
        _keel_require_sdk_target(ZLIB::ZLIB)

        if(NOT TARGET zstd::libzstd_static)
            unset(zstd_DIR CACHE)
            set(zstd_DIR "zstd_DIR-NOTFOUND")
            find_package(zstd CONFIG QUIET
                PATHS "${_keel_vcpkg_static_prefix}/share/zstd" "${_keel_vcpkg_static_prefix}/lib/cmake/zstd"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH)
        endif()
        if(NOT TARGET zstd::libzstd_static)
            find_library(_keel_vcpkg_zstd NAMES zstd zstd_static
                PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            add_library(zstd::libzstd_static UNKNOWN IMPORTED GLOBAL)
            set_target_properties(zstd::libzstd_static PROPERTIES
                IMPORTED_LOCATION "${_keel_vcpkg_zstd}"
                INTERFACE_INCLUDE_DIRECTORIES "${_keel_vcpkg_static_prefix}/include")
        endif()
        _keel_require_sdk_target(zstd::libzstd_static)

        if(NOT TARGET LibXml2::LibXml2)
            unset(LibXml2_DIR CACHE)
            set(LibXml2_DIR "LibXml2_DIR-NOTFOUND")
            unset(LIBXML2_LIBRARY CACHE)
            set(LIBXML2_LIBRARY "LIBXML2_LIBRARY-NOTFOUND")
            # If the LibXml2 config asks for ZLIB, use the pinned FindZLIB inputs.
            set(_keel_prefer_config "${CMAKE_FIND_PACKAGE_PREFER_CONFIG}")
            set(CMAKE_FIND_PACKAGE_PREFER_CONFIG OFF)
            find_package(LibXml2 CONFIG QUIET
                PATHS "${_keel_vcpkg_static_prefix}/share/libxml2" "${_keel_vcpkg_static_prefix}/lib/cmake/libxml2"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH)
            set(CMAKE_FIND_PACKAGE_PREFER_CONFIG "${_keel_prefer_config}")
        endif()
        if(NOT TARGET LibXml2::LibXml2)
            find_library(_keel_vcpkg_libxml2 NAMES libxml2 xml2
                PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            find_path(_keel_vcpkg_libxml2_include NAMES libxml/parser.h
                PATHS "${_keel_vcpkg_static_prefix}/include" "${_keel_vcpkg_static_prefix}/include/libxml2"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            unset(LIBXML2_LIBRARY)
            unset(LIBXML2_INCLUDE_DIR)
            set(LIBXML2_LIBRARY "${_keel_vcpkg_libxml2}" CACHE FILEPATH "Windows SDK libxml2 library" FORCE)
            set(LIBXML2_INCLUDE_DIR "${_keel_vcpkg_libxml2_include}" CACHE PATH "Windows SDK libxml2 headers" FORCE)
            add_library(LibXml2::LibXml2 UNKNOWN IMPORTED GLOBAL)
            set_target_properties(LibXml2::LibXml2 PROPERTIES
                IMPORTED_LOCATION "${LIBXML2_LIBRARY}"
                INTERFACE_INCLUDE_DIRECTORIES "${LIBXML2_INCLUDE_DIR}")
        endif()
        _keel_require_sdk_target(LibXml2::LibXml2)

        # LLVMConfig repeats these optional searches, including when LLD loads LLVM.
        # The verified targets are already available, so suppress rediscovery.
        set(_keel_windows_sdk_packages ZLIB zstd LibXml2)
        foreach(package IN LISTS _keel_windows_sdk_packages)
            set(_keel_disable_${package} "${CMAKE_DISABLE_FIND_PACKAGE_${package}}")
            set(CMAKE_DISABLE_FIND_PACKAGE_${package} TRUE)
        endforeach()
    endif()
else()
    list(APPEND _keel_llvm_hints
        "/usr/lib/llvm-23/lib/cmake/llvm"
        "/usr/local/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "/usr/lib/llvm-23/lib/cmake/lld"
        "/usr/local/lib/cmake/lld"
    )
endif()

if((KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE) AND UNIX)
    set(ZLIB_USE_STATIC_LIBS ON)
    list(PREPEND CMAKE_PREFIX_PATH "$ENV{LLVM_ROOT}")
endif()

find_package(LLVM REQUIRED CONFIG HINTS ${_keel_llvm_hints})
if(LLVM_VERSION_MAJOR LESS 23)
    message(FATAL_ERROR "LLVM 23+ is required, found ${LLVM_PACKAGE_VERSION}")
endif()
# Prefer LLD from the selected LLVM SDK before looking at platform defaults.
find_package(LLD REQUIRED CONFIG HINTS "${LLVM_CMAKE_DIR}/../lld" ${_keel_lld_hints})
foreach(package IN LISTS _keel_windows_sdk_packages)
    set(CMAKE_DISABLE_FIND_PACKAGE_${package} "${_keel_disable_${package}}")
endforeach()

# Prefer the bundled libcrypto for the static musl toolchain. A host build
# can use a separate static OpenSSL installation selected by OPENSSL_ROOT_DIR.
if(NOT _keel_compiler_only)
    if(_keel_musl_triple)
        find_file(_keel_static_ssl libssl.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
        find_file(_keel_static_crypto libcrypto.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
        get_filename_component(_keel_static_lib_dir "${_keel_static_ssl}" DIRECTORY)
        get_filename_component(_keel_static_sdk_root "${_keel_static_lib_dir}" DIRECTORY)
        set(_keel_static_sdk_include "${_keel_static_sdk_root}/include")
        if(EXISTS "${_keel_static_sdk_include}/openssl/base.h")
            set(_keel_static_aws_lc ON)
        endif()
        if(NOT KEEL_PREBUILT_RUNTIME_DIR)
            if(EXISTS "${_keel_static_sdk_include}/openssl/evp.h")
                set(_keel_crypto_includes "${_keel_static_sdk_include}")
            else()
                find_path(_keel_crypto_includes openssl/evp.h HINTS ${LLVM_INCLUDE_DIRS} REQUIRED)
            endif()
        endif()
    elseif(NOT KEEL_PREBUILT_RUNTIME_DIR)
        set(OPENSSL_USE_STATIC_LIBS TRUE)
        if(MSVC AND CMAKE_MSVC_RUNTIME_LIBRARY MATCHES "^MultiThreaded(Debug)?$")
            set(OPENSSL_MSVC_STATIC_RT TRUE)
        endif()
        find_package(OpenSSL QUIET COMPONENTS Crypto)
        set(_keel_candidate_crypto "")
        if(TARGET OpenSSL::Crypto)
            foreach(_prop IN ITEMS IMPORTED_LOCATION_RELEASE IMPORTED_LOCATION_RELWITHDEBINFO IMPORTED_LOCATION)
                get_target_property(_loc OpenSSL::Crypto ${_prop})
                if(_loc AND EXISTS "${_loc}" AND _loc MATCHES "[.](a|lib)$")
                    set(_keel_candidate_crypto "${_loc}")
                    break()
                endif()
            endforeach()
        endif()
        if(NOT _keel_candidate_crypto AND OpenSSL_FOUND)
            foreach(_item IN LISTS OPENSSL_CRYPTO_LIBRARY OPENSSL_CRYPTO_LIBRARIES)
                if(NOT _item MATCHES "^(optimized|debug|general)$" AND EXISTS "${_item}" AND _item MATCHES "[.](a|lib)$")
                    set(_keel_candidate_crypto "${_item}")
                    break()
                endif()
            endforeach()
        endif()
        if(_keel_candidate_crypto)
            set(_keel_static_crypto "${_keel_candidate_crypto}")
            set(_keel_crypto_includes "${OPENSSL_INCLUDE_DIR}")
            if(EXISTS "${OPENSSL_INCLUDE_DIR}/openssl/base.h")
                set(_keel_static_aws_lc ON)
            endif()
        endif()
    endif()
endif()

# Static zlib config packages can use a different target name from FindZLIB.
if(TARGET ZLIB::ZLIBSTATIC AND NOT TARGET ZLIB::ZLIB)
    add_library(ZLIB::ZLIB ALIAS ZLIB::ZLIBSTATIC)
endif()

# Optional lean pure-C compression codecs (Route C Phase 1: libzstd, zlib, liblz4).
# Brotli (~800 KiB static dictionary) is intentionally NOT detected or linked into
# core libkeel_rt so binaries stay lean; std.compress keeps Brotli pure-Kova.
set(_keel_compress_defs "")
set(_keel_compress_includes "")
if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    find_package(PkgConfig QUIET)
    set(_keel_compress_cross FALSE)
    if(KOVA_STATIC_TOOLCHAIN OR CMAKE_CROSSCOMPILING OR CMAKE_SYSROOT)
        set(_keel_compress_cross TRUE)
        if(KOVA_MUSL_SYSROOT)
            list(APPEND _keel_compress_include_paths
                "${KOVA_MUSL_SYSROOT}/include"
                "${KOVA_MUSL_SYSROOT}/usr/include")
            list(APPEND _keel_compress_library_paths
                "${KOVA_MUSL_SYSROOT}/lib"
                "${KOVA_MUSL_SYSROOT}/usr/lib")
        elseif(CMAKE_SYSROOT)
            list(APPEND _keel_compress_include_paths
                "${CMAKE_SYSROOT}/include"
                "${CMAKE_SYSROOT}/usr/include")
            list(APPEND _keel_compress_library_paths
                "${CMAKE_SYSROOT}/lib"
                "${CMAKE_SYSROOT}/usr/lib")
        endif()
        if(LLVM_ROOT)
            list(APPEND _keel_compress_include_paths "${LLVM_ROOT}/include")
            list(APPEND _keel_compress_library_paths "${LLVM_ROOT}/lib")
        endif()
        list(FILTER _keel_compress_include_paths EXCLUDE REGEX "^/usr(/|$)|^/usr/local(/|$)")
        list(FILTER _keel_compress_library_paths EXCLUDE REGEX "^/usr(/|$)|^/usr/local(/|$)")
        # CMake retains find_* results in the cache. A configure that previously
        # ran on the host can therefore bypass NO_DEFAULT_PATH and leak a host
        # header or shared object into this cross-compiled source.
        foreach(_keel_compress_probe IN ITEMS
                _keel_zlib_inc _keel_zlib_dyn
                _keel_zstd_include _keel_zstd_dyn
                _keel_lz4_include _keel_lz4_dyn)
            unset(${_keel_compress_probe} CACHE)
            unset(${_keel_compress_probe})
        endforeach()
    endif()

    # 1. zlib (gzip / zlib / raw deflate)
    set(_keel_zlib_inc "")
    set(_keel_zlib_dyn "")
    if(_keel_compress_cross)
        find_path(_keel_zlib_inc zlib.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_zlib_dyn NAMES libz.so.1 libz.so z PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(NOT ZLIB_FOUND)
            find_package(ZLIB QUIET)
        endif()
        if(ZLIB_INCLUDE_DIRS)
            list(GET ZLIB_INCLUDE_DIRS 0 _keel_zlib_inc)
        elseif(ZLIB_INCLUDE_DIR)
            set(_keel_zlib_inc "${ZLIB_INCLUDE_DIR}")
        endif()
    endif()
    if(_keel_zlib_inc AND EXISTS "${_keel_zlib_inc}/zlib.h"
       AND (NOT _keel_compress_cross OR (_keel_zlib_dyn AND EXISTS "${_keel_zlib_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_ZLIB=1")
        list(APPEND _keel_compress_includes "${_keel_zlib_inc}")
        if(_keel_compress_cross)
            list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"${_keel_zlib_dyn}\"")
        elseif(APPLE)
            list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"/usr/lib/libz.1.dylib\"")
        elseif(ZLIB_LIBRARIES)
            foreach(_zlib_cand IN LISTS ZLIB_LIBRARIES)
                if(EXISTS "${_zlib_cand}" AND _zlib_cand MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
                    list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"${_zlib_cand}\"")
                    break()
                endif()
            endforeach()
        endif()
    endif()

    # 2. libzstd (RFC 8878)
    if(_keel_compress_cross)
        find_path(_keel_zstd_include zstd.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_zstd_dyn
            NAMES libzstd.so.1 libzstd.so zstd
            PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(PKG_CONFIG_FOUND)
            pkg_check_modules(KEEL_PC_ZSTD QUIET libzstd)
        endif()
        find_path(_keel_zstd_include zstd.h
            HINTS ${KEEL_PC_ZSTD_INCLUDE_DIRS}
                  /opt/homebrew/opt/zstd/include
                  /usr/local/opt/zstd/include)
        find_library(_keel_zstd_dyn
            NAMES libzstd.1.dylib libzstd.dylib libzstd.so.1 libzstd.so zstd
            HINTS ${KEEL_PC_ZSTD_LIBRARY_DIRS}
                  /opt/homebrew/opt/zstd/lib
                  /usr/local/opt/zstd/lib)
    endif()
    if(_keel_zstd_include AND EXISTS "${_keel_zstd_include}/zstd.h"
       AND (NOT _keel_compress_cross OR (_keel_zstd_dyn AND EXISTS "${_keel_zstd_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_LIBZSTD=1")
        list(APPEND _keel_compress_includes "${_keel_zstd_include}")
        if(_keel_zstd_dyn AND EXISTS "${_keel_zstd_dyn}" AND _keel_zstd_dyn MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
            list(APPEND _keel_compress_defs "KEEL_ZSTD_DYN_PATH=\"${_keel_zstd_dyn}\"")
        endif()
    endif()

    # 3. liblz4 (LZ4 Frame Format v1.6+, ~15-30 KiB)
    if(_keel_compress_cross)
        find_path(_keel_lz4_include lz4frame.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_lz4_dyn
            NAMES liblz4.so.1 liblz4.so lz4
            PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(PKG_CONFIG_FOUND)
            pkg_check_modules(KEEL_PC_LZ4 QUIET liblz4)
        endif()
        find_path(_keel_lz4_include lz4frame.h
            HINTS ${KEEL_PC_LZ4_INCLUDE_DIRS}
                  /opt/homebrew/opt/lz4/include
                  /usr/local/opt/lz4/include)
        find_library(_keel_lz4_dyn
            NAMES liblz4.1.dylib liblz4.dylib liblz4.so.1 liblz4.so lz4
            HINTS ${KEEL_PC_LZ4_LIBRARY_DIRS}
                  /opt/homebrew/opt/lz4/lib
                  /usr/local/opt/lz4/lib)
    endif()
    if(_keel_lz4_include AND EXISTS "${_keel_lz4_include}/lz4frame.h"
       AND (NOT _keel_compress_cross OR (_keel_lz4_dyn AND EXISTS "${_keel_lz4_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_LZ4=1")
        list(APPEND _keel_compress_includes "${_keel_lz4_include}")
        if(_keel_lz4_dyn AND EXISTS "${_keel_lz4_dyn}" AND _keel_lz4_dyn MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
            list(APPEND _keel_compress_defs "KEEL_LZ4_DYN_PATH=\"${_keel_lz4_dyn}\"")
        endif()
    endif()
    list(REMOVE_DUPLICATES _keel_compress_includes)
endif()
endif()

if(WIN32)
    add_compile_definitions(_CRT_SECURE_NO_WARNINGS)
    if(NOT DEFINED CMAKE_MSVC_RUNTIME_LIBRARY)
        set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>DLL")
    endif()
    set(_keel_msvc_runtime "${CMAKE_MSVC_RUNTIME_LIBRARY}")
    set(_keel_win_crt_static "$<IN_LIST:${_keel_msvc_runtime},MultiThreaded;MultiThreadedDebug>")
    set(_keel_win_crt_suffix "$<$<IN_LIST:${_keel_msvc_runtime},MultiThreadedDebug;MultiThreadedDebugDLL>:d>")
endif()

# Decide static vs shared LLVM/LLD linkage automatically based on installed LLD targets
# (static on Ubuntu llvm-23-dev / static Windows builds; shared on Homebrew macOS)
set(_keel_lld_is_shared FALSE)
if(TARGET lldCommon)
    get_target_property(_lld_common_type lldCommon TYPE)
    if(_lld_common_type STREQUAL "SHARED_LIBRARY")
        set(_keel_lld_is_shared TRUE)
    endif()
endif()
if(_keel_auto_shared_bridge AND KEEL_SHARED_LLVM_BRIDGE AND _keel_lld_is_shared)
    set(KEEL_SHARED_LLVM_BRIDGE OFF)
    message(STATUS "Automatic shared LLVM bridge disabled for the selected toolchain")
endif()

if(KOVA_STATIC_TOOLCHAIN AND APPLE)
    list(GET LLVM_LIBRARY_DIRS 0 _keel_static_llvm_libdir)
    get_filename_component(_keel_static_llvm_prefix "${_keel_static_llvm_libdir}" DIRECTORY)
    add_compile_options($<$<COMPILE_LANGUAGE:CXX>:-nostdinc++>
        $<$<COMPILE_LANGUAGE:CXX>:-isystem>
        $<$<COMPILE_LANGUAGE:CXX>:${_keel_static_llvm_prefix}/include/c++/v1>)
endif()
if(KOVA_STATIC_TOOLCHAIN AND _keel_lld_is_shared)
    message(FATAL_ERROR "KOVA_STATIC_TOOLCHAIN forbids shared LLD libraries (${LLD_DIR})")
endif()
if(_keel_prebuilt_shared_bridge)
    message(STATUS "Using prebuilt shared LLVM bridge: ${KEEL_PREBUILT_LLVM_BRIDGE}")
elseif(_keel_lld_is_shared)
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (shared) + LLD (${LLD_DIR})")
else()
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (static) + LLD (${LLD_DIR})")
endif()

# 0. runtime: Share source lists between the native core and WASM packs.
set(_keel_wasm_micro_sources
    runtime/native/rt_wasm_core.c
    runtime/native/rt_wasm_waker.c
    runtime/native/rt_mem_storage.c
    runtime/native/rt_retry_counter.c
    runtime/native/rt_types_core.c
    runtime/native/rt_async_frame_pal.c
)
set(_keel_wasm_collections_sources runtime/native/rt_collections.c)
set(_keel_wasm_bytes_sources runtime/native/rt_bytes.c)
set(_keel_wasm_err_sources runtime/native/rt_cold_storage_pal.c)
set(_keel_wasm_json_sources runtime/native/rt_wasm_json.c)
set(_keel_wasm_debug_sources runtime/native/rt_wasm_debug.c)
set(_keel_wasm_task_sources runtime/native/rt_task_local.c)
set(_keel_wasm_loader_source runtime/native/rt_wasm_loader.c)

# The published runtime provides the native core ABI through kova_rt_core.
set(_kova_native_micro_sources ${_keel_wasm_micro_sources} runtime/native/rt_perf_counters.c runtime/native/rt_mem_caller.c)
set(_kova_native_collections_sources ${_keel_wasm_collections_sources})
set(_kova_native_bytes_sources ${_keel_wasm_bytes_sources})
set(_kova_native_core_roots
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/budget.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/capability.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/clock.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/decisions.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/domain.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/fatal.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/sim.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/testing.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/test_domain.kova")
if(KOVA_RT_PURE_TYPES)
    if(KEEL_PREBUILT_RUNTIME_DIR OR KEEL_PREBUILT_STAGE1_COMPILER OR _keel_compiler_only)
        message(FATAL_ERROR "KOVA_RT_PURE_TYPES requires a source runtime and a relinkable Stage-1")
    endif()
    set(_kova_seed_type_sources
        runtime/native/rt_retry_counter.c
        ${_kova_native_collections_sources}
        ${_kova_native_bytes_sources}
        runtime/native/rt_wasm_json.c)
    list(REMOVE_ITEM _kova_native_micro_sources runtime/native/rt_retry_counter.c)
    set(_kova_native_collections_sources)
    set(_kova_native_bytes_sources)
    set(_kova_native_retry_counter "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/retry_counter.kova")
    set(_kova_pure_micro "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/retry_counter_wasm.kova")
    set(_kova_pure_collections "${CMAKE_CURRENT_SOURCE_DIR}/runtime/collections/typed_buffer.kova")
    set(_kova_pure_bytes "${CMAKE_CURRENT_SOURCE_DIR}/runtime/collections/bytes.kova")
    set(_kova_pure_json "${CMAKE_CURRENT_SOURCE_DIR}/runtime/json/binary64.kova")
    # The legacy vector ABI shares a translation unit with the libc-based
    # JSON adapter. Give that adapter private names in the Kova runtime build.
    set(_kova_legacy_json_definitions
        keel_json_decimal_point=kova_legacy_json_decimal_point
        keel_json_format_f64=kova_legacy_json_format_f64
        keel_json_parse_f64=kova_legacy_json_parse_f64)
    set_property(SOURCE runtime/native/rt_types_legacy.c APPEND PROPERTY COMPILE_DEFINITIONS
        ${_kova_legacy_json_definitions})
endif()
if(NOT _keel_compiler_only)
    set(_kova_cold_roots
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_view.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_records.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_aggregate.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_storage.kova")
    set(_kova_wasm_err_roots ${_kova_cold_roots}
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/task_causal_wasm.kova")
    set(_kova_native_err_roots ${_kova_cold_roots}
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/task_causal.kova")
endif()

# Use a target-capable Clang independently of the host C/C++ compiler.
find_program(KEEL_WASM_CLANG NAMES clang clang-23 HINTS "${LLVM_TOOLS_BINARY_DIR}")
find_program(KEEL_WASM_AR NAMES llvm-ar llvm-ar-23 HINTS "${LLVM_TOOLS_BINARY_DIR}")
set(_keel_wasm_archives "")

function(keel_compile_wasm_objects result triple directory)
    cmake_parse_arguments(PARSE_ARGV 3 pack "" "" "SOURCES;FLAGS;EXTRA_DEPENDS")
    set(objects "")
    foreach(source IN LISTS pack_SOURCES)
        get_filename_component(stem "${source}" NAME_WE)
        set(object "${directory}/${stem}.o")
        add_custom_command(OUTPUT "${object}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
            COMMAND "${KEEL_WASM_CLANG}" "--target=${triple}"
                -std=c11 -ffreestanding -fno-builtin -Oz
                -ffunction-sections -fdata-sections -fvisibility=hidden -DKEEL_WASM_MINIMAL=1
                -mbulk-memory -msign-ext -mnontrapping-fptoint ${pack_FLAGS}
                "-I${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include" -c "${CMAKE_CURRENT_SOURCE_DIR}/${source}"
                -o "${object}"
            DEPENDS "${source}" ${_keel_runtime_headers} ${pack_EXTRA_DEPENDS} VERBATIM)
        list(APPEND objects "${object}")
    endforeach()
    set(${result} "${objects}" PARENT_SCOPE)
endfunction()

function(keel_add_wasm_archive name)
    set(archive "${CMAKE_CURRENT_BINARY_DIR}/libkeel_rt_${name}.a")
    # Recreate the archive so members removed from a pack cannot linger.
    add_custom_command(OUTPUT "${archive}"
        COMMAND "${CMAKE_COMMAND}" -E rm -f "${archive}"
        COMMAND "${KEEL_WASM_AR}" rcsD "${archive}" ${ARGN}
        DEPENDS ${ARGN} VERBATIM)
    set(_keel_wasm_archives "${_keel_wasm_archives};${archive}" PARENT_SCOPE)
endfunction()

set(_keel_wasm_crypto_sources
    runtime/native/rt_wasm_crypto/zeroize.c
    runtime/native/rt_wasm_crypto/chacha20_poly1305.c
    runtime/native/rt_wasm_crypto/aes256_gcm.c
    runtime/native/rt_wasm_crypto/sha512.c)
set(_keel_wasm_crypto_headers
    runtime/native/rt_crypto_provider.h runtime/native/rt_wasm_crypto/crypto_internal.h)

set(_keel_http_sources runtime/native/rt_http2_sansio.c runtime/native/rt_quic_sansio.c)
set(_keel_http_headers runtime/native/rt_http2_sansio.h runtime/native/rt_quic_sansio.h)
if(KEEL_PREBUILT_RUNTIME_DIR)
    keel_import_runtime_archives()
    keel_stage_cached_wasm_archives(_keel_wasm_archives)
elseif(KEEL_WASM_CLANG AND KEEL_WASM_AR)
    file(GLOB _keel_runtime_headers CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include/keel/runtime/*.h"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/*.h")
    file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/keel-wasm-probe.c" "int keel_wasm_probe;\n")
    set(pic_flags -fPIC -DKEEL_WASM_LAYERED=1)
    foreach(arch IN ITEMS wasm32 wasm64 wasip2)
        set(triple "${arch}-unknown-unknown")
        if(arch STREQUAL "wasip2")
            set(triple "wasm32-unknown-wasip2")
        endif()
        execute_process(
            COMMAND "${KEEL_WASM_CLANG}" "--target=${triple}" -c
                "${CMAKE_CURRENT_BINARY_DIR}/keel-wasm-probe.c"
                -o "${CMAKE_CURRENT_BINARY_DIR}/keel-${arch}-probe.o"
            RESULT_VARIABLE _keel_wasm_probe ERROR_QUIET)
        if(NOT _keel_wasm_probe STREQUAL "0")
            message(STATUS "Clang does not support ${arch}. Skipping its Keel runtime archives.")
            continue()
        endif()
        set(KEEL_HAS_RUNTIME_${arch} TRUE)
        set(directory "${CMAKE_CURRENT_BINARY_DIR}/${arch}")
        if(arch STREQUAL "wasip2")
            keel_compile_wasm_objects(objects "${triple}" "${directory}"
                SOURCES runtime/native/rt_wasip2.c ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
                        runtime/native/rt_compress_native.c ${_keel_http_sources}
                EXTRA_DEPENDS runtime/native/rt_wasm_math.c runtime/native/log_export.h ${_keel_wasm_crypto_headers}
                              runtime/native/rt_compress_native.h ${_keel_http_headers})
            keel_add_wasm_archive(wasip2 ${objects})
            continue()
        endif()

        set(compat_objects "")
        foreach(pack IN ITEMS micro collections bytes err json debug task)
            set(sources ${_keel_wasm_${pack}_sources})
            set(pack_pic_flags ${pic_flags})
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                get_filename_component(pure_stem "${_kova_pure_${pack}}" NAME_WE)
                if(pack STREQUAL "micro")
                    list(REMOVE_ITEM sources runtime/native/rt_retry_counter.c)
                elseif(pack STREQUAL "json")
                    # The PIC C member still implements the JSON string scanner.
                    foreach(definition IN LISTS _kova_legacy_json_definitions)
                        list(APPEND pack_pic_flags "-D${definition}")
                    endforeach()
                else()
                    set(sources)
                endif()
            endif()
            set(standalone_sources ${sources})
            if(KOVA_RT_PURE_TYPES AND pack STREQUAL "json")
                set(standalone_sources)
            endif()
            set(extra_depends "")
            if(pack STREQUAL "micro")
                list(APPEND standalone_sources runtime/native/rt_wasm_builtins.c)
            elseif(pack STREQUAL "collections")
                list(APPEND standalone_sources runtime/native/rt_wasm_clock.c)
            endif()
            if(pack STREQUAL "micro" OR pack STREQUAL "json")
                list(APPEND extra_depends runtime/native/rt_json_strings.inc)
            endif()
            keel_compile_wasm_objects(objects "${triple}" "${directory}/standalone"
                SOURCES ${standalone_sources} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                list(APPEND objects "${directory}/standalone/island.o" "${directory}/standalone/arena_wasm.o")
            elseif(pack STREQUAL "collections")
                list(APPEND objects "${directory}/standalone/sim_wasm.o")
            endif()
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                list(APPEND objects "${directory}/standalone/${pure_stem}.o")
            endif()
            if(pack STREQUAL "err")
                foreach(piece IN LISTS _kova_wasm_err_roots)
                    get_filename_component(stem "${piece}" NAME_WE)
                    list(APPEND objects "${directory}/standalone/${stem}.o")
                endforeach()
            endif()
            keel_add_wasm_archive("${pack}_${arch}" ${objects})
            if(pack STREQUAL "micro")
                list(APPEND sources "${_keel_wasm_loader_source}")
            endif()
            keel_compile_wasm_objects(objects "${triple}" "${directory}/pic"
                SOURCES ${sources} FLAGS ${pack_pic_flags} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                # Member order affects the linked L0 gzip size. Keep the memory objects first.
                list(PREPEND objects "${directory}/pic/island.o" "${directory}/pic/arena_wasm.o")
            endif()
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                list(APPEND objects "${directory}/pic/${pure_stem}.o")
            endif()
            if(pack STREQUAL "err")
                foreach(piece IN LISTS _kova_wasm_err_roots)
                    get_filename_component(stem "${piece}" NAME_WE)
                    list(APPEND objects "${directory}/pic/${stem}.o")
                endforeach()
            endif()
            keel_add_wasm_archive("${pack}_${arch}_pic" ${objects})
            if(NOT pack STREQUAL "debug")
                list(APPEND compat_objects ${objects})
            endif()
        endforeach()
        set(math_sources runtime/native/rt_wasm_math.c
            ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
            runtime/native/rt_compress_native.c ${_keel_http_sources})
        keel_compile_wasm_objects(math_objects "${triple}" "${directory}/standalone"
            SOURCES ${math_sources}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h ${_keel_http_headers})
        keel_add_wasm_archive("math_${arch}" ${math_objects})
        keel_compile_wasm_objects(math_pic_objects "${triple}" "${directory}/pic"
            SOURCES ${math_sources} runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h ${_keel_http_headers})
        keel_add_wasm_archive("math_${arch}_pic" ${math_pic_objects})

        # The existing layered compiler loads this single archive and expects
        # the backtrace entry point. Keep those callers working during migration.
        keel_compile_wasm_objects(backtrace "${triple}" "${directory}/compat"
            SOURCES ${_keel_wasm_debug_sources} FLAGS ${pic_flags} -DKEEL_WASM_BACKTRACE_ONLY=1)
        keel_compile_wasm_objects(compat_builtins "${triple}" "${directory}/compat"
            SOURCES runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags} -fvisibility=default)
        keel_add_wasm_archive("core_${arch}" ${compat_objects} ${backtrace} ${compat_builtins})
        keel_compile_wasm_objects(trace "${triple}" "${directory}/standalone"
            SOURCES runtime/native/rt_wasm_trace.c)
        keel_add_wasm_archive("trace_${arch}" ${trace})
    endforeach()
endif()
add_custom_target(keel_rt_wasm DEPENDS ${_keel_wasm_archives})

# Embedded LLD links generated executables directly, without the compiler
# driver's builtins archive. Generate inline atomics for the Linux arm64
# runtime archives that those executables consume.
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
    set(_keel_rt_atomic_flags -mno-outline-atomics)
endif()
if(KEEL_PREBUILT_RUNTIME_DIR)
    set(_keel_runtime_link_scope INTERFACE)
    if(KEEL_NATIVE_SANITIZER_TESTS OR KEEL_RUNTIME_SANITIZER)
        message(FATAL_ERROR "Runtime sanitizer tests require source builds without KEEL_PREBUILT_RUNTIME_DIR")
    endif()
else()
set(_keel_runtime_link_scope PUBLIC)
add_library(keel_rt_core_objects OBJECT
    ${_kova_native_micro_sources}
    ${_keel_wasm_task_sources}
    ${_kova_native_collections_sources}
    ${_kova_native_bytes_sources}
    ${_keel_wasm_err_sources}
    ${_keel_wasm_debug_sources}
    runtime/native/rt_types_legacy.c
)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm(32|64)$")
    target_sources(keel_rt_core_objects PRIVATE
        ${_keel_wasm_json_sources} ${_keel_wasm_loader_source})
endif()

add_library(keel_rt_sys_objects OBJECT
    runtime/native/keel_rt.c
    runtime/native/rt_core_pal.c
    runtime/native/rt_stackless_pal.c
    runtime/native/rt_stackless_core.c
    runtime/native/rt_stackless_park.c
    runtime/native/rt_heartbeat.c
    runtime/native/rt_carrier.c
    runtime/native/rt_obs_log_pal.c
    runtime/native/rt_sched.c
    runtime/native/rt_io.c
    runtime/native/kova_pal_io.c
    runtime/native/kova_pal_net.c
    runtime/native/rt_tls_dyn.c
    runtime/native/rt_tls_sansio.c
    ${_keel_http_sources}
    runtime/native/rt_tls_os_roots.c
    runtime/native/kova_pal_tls.c
    runtime/native/kova_pal_fs.c
    runtime/native/rt_fs.c
    runtime/native/rt_host_os.c
    runtime/native/rt_hotpatch.c
    runtime/native/rt_os_crypto.c
    runtime/native/kova_pal_debug_os.c
    runtime/native/rt_host_daemon_pal.c
    runtime/native/kova_pal_fswatch.c
    runtime/native/rt_crypto_openssl.c
    runtime/native/rt_crypto_provider.c
    runtime/native/rt_compress_native.c
    ${_keel_wasm_crypto_sources}
    runtime/native/rt_debug.c
)
if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_sources(keel_rt_sys_objects PRIVATE runtime/native/rt_bench_native.c runtime/native/rt_bench_profile.c)
endif()
if(_keel_static_crypto)
    set_source_files_properties(runtime/native/rt_crypto_openssl.c runtime/native/rt_crypto_provider.c
        PROPERTIES COMPILE_DEFINITIONS KEEL_HAS_STATIC_CRYPTO INCLUDE_DIRECTORIES "${_keel_crypto_includes}")
endif()
if(_keel_compress_defs)
    set_source_files_properties(runtime/native/rt_compress_native.c
        PROPERTIES COMPILE_DEFINITIONS "${_keel_compress_defs}" INCLUDE_DIRECTORIES "${_keel_compress_includes}")
endif()
# Standalone Kova links consume the archive without CMake's transitive
# link flags. Resolve optional shared libraries only on the first API call.
if(UNIX AND NOT CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm" AND NOT KOVA_STATIC_DIST)
    if(PkgConfig_FOUND)
        pkg_check_modules(KEEL_PC_NGHTTP2 QUIET libnghttp2)
        pkg_check_modules(KEEL_PC_QUIC QUIET libngtcp2>=1.16 libnghttp3>=1.10
            libngtcp2_crypto_gnutls>=1.16 gnutls>=3.7.2)
    endif()
    find_library(KEEL_NGHTTP2_LIBRARY NAMES nghttp2 HINTS ${KEEL_PC_NGHTTP2_LIBRARY_DIRS})
    if(KEEL_NGHTTP2_LIBRARY AND NOT KEEL_NGHTTP2_LIBRARY MATCHES "\\.a$")
        set_property(SOURCE runtime/native/rt_http2_sansio.c APPEND PROPERTY COMPILE_DEFINITIONS
            KEEL_HAS_NGHTTP2 KEEL_H2_DYNAMIC="${KEEL_NGHTTP2_LIBRARY}")
    endif()
    if(KEEL_PC_QUIC_FOUND)
        foreach(lib IN ITEMS ngtcp2 nghttp3 ngtcp2_crypto_gnutls gnutls)
            find_library(KEEL_${lib}_LIBRARY NAMES ${lib} HINTS ${KEEL_PC_QUIC_LIBRARY_DIRS})
        endforeach()
        if(KEEL_ngtcp2_LIBRARY AND NOT KEEL_ngtcp2_LIBRARY MATCHES "\\.a$"
           AND KEEL_nghttp3_LIBRARY AND NOT KEEL_nghttp3_LIBRARY MATCHES "\\.a$"
           AND KEEL_ngtcp2_crypto_gnutls_LIBRARY AND NOT KEEL_ngtcp2_crypto_gnutls_LIBRARY MATCHES "\\.a$")
            set_source_files_properties(runtime/native/rt_quic_sansio.c PROPERTIES
                INCLUDE_DIRECTORIES "${KEEL_PC_QUIC_INCLUDE_DIRS}"
                COMPILE_DEFINITIONS "KEEL_HAS_NGTCP2;KEEL_HAS_NGHTTP3;KEEL_HAS_NGTCP2_CRYPTO_GNUTLS;KEEL_QUIC_DYNAMIC")
            foreach(lib IN ITEMS ngtcp2 nghttp3 ngtcp2_crypto_gnutls)
                set_property(SOURCE runtime/native/rt_quic_sansio.c APPEND PROPERTY
                    COMPILE_DEFINITIONS KEEL_PATH_${lib}="${KEEL_${lib}_LIBRARY}")
            endforeach()
            if(KEEL_gnutls_LIBRARY AND NOT KEEL_gnutls_LIBRARY MATCHES "\\.a$")
                set_property(SOURCE runtime/native/rt_quic_sansio.c APPEND PROPERTY
                    COMPILE_DEFINITIONS KEEL_PATH_gnutls="${KEEL_gnutls_LIBRARY}")
            endif()
        endif()
    endif()
endif()
# Release executables can select these entry objects ahead of keel_rt.
# The full runtime remains available to diagnostics clients and embedders.
add_library(keel_rt_compact_objects OBJECT
    runtime/native/keel_rt.c runtime/native/rt_debug.c runtime/native/rt_host_os.c)
if(MSVC)
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "/W3")
else()
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "-Wall;-Wextra;-Werror")
endif()
target_compile_definitions(keel_rt_compact_objects PRIVATE KEEL_RT_COMPACT=1)
set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
    "KEEL_RT_BUILD_DIRECTORY=\"${CMAKE_CURRENT_BINARY_DIR}\"")
if(WIN32)
    set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
        "KEEL_WIN_CRT=\"${_keel_msvc_runtime}\"")
endif()
add_library(keel_rt_compact STATIC $<TARGET_OBJECTS:keel_rt_compact_objects>)
add_library(keel_rt_core STATIC $<TARGET_OBJECTS:keel_rt_core_objects>)
add_library(keel_rt_sys STATIC $<TARGET_OBJECTS:keel_rt_sys_objects>)
set_target_properties(keel_rt_compact_objects keel_rt_core_objects keel_rt_sys_objects
    keel_rt_compact keel_rt_core keel_rt_sys PROPERTIES POSITION_INDEPENDENT_CODE ON)
# Only the optional recorder member references the safepoint adapter.
# The off-mode linker leaves both members (including TLS) in the archive.
set(kova_obs_sources runtime/native/kova_obs_ring.c runtime/native/kova_obs_safepoint.c)
add_library(keel_rt STATIC
    ${kova_obs_sources}
    $<TARGET_OBJECTS:keel_rt_core_objects>
    $<TARGET_OBJECTS:keel_rt_sys_objects>
)
set_target_properties(keel_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)
if(MSVC AND CMAKE_C_COMPILER_ARCHITECTURE_ID STREQUAL "x64")
    # Embedded LLD bypasses the compiler driver that supplies 128-bit helpers.
    # Merge the COFF builtins into the runtime shipped with the compiler.
    file(GLOB _keel_sdk_windows_rt_dirs LIST_DIRECTORIES TRUE "$ENV{LLVM_ROOT}/lib/clang/*/lib/windows")
    find_file(KEEL_COFF_BUILTINS NAMES clang_rt.builtins-x86_64.lib
        HINTS ${LLVM_LIBRARY_DIRS} "${LLVM_DIR}/../.." "$ENV{LLVM_ROOT}/lib" ${_keel_sdk_windows_rt_dirs}
        PATH_SUFFIXES "clang/${LLVM_VERSION_MAJOR}/lib/windows"
        NO_DEFAULT_PATH REQUIRED)
    set_property(TARGET keel_rt APPEND PROPERTY STATIC_LIBRARY_OPTIONS "${KEEL_COFF_BUILTINS}")
    set_property(SOURCE runtime/native/rt_core_pal.c APPEND PROPERTY OBJECT_DEPENDS "${KEEL_COFF_BUILTINS}")
endif()
if(KEEL_WASM_CLANG AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64|AMD64|x86_64)$")
    set(_keel_rt_leaf_flags)
    if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux" AND _keel_musl_triple)
        list(APPEND _keel_rt_leaf_flags "--target=${_keel_musl_triple}")
    elseif(CMAKE_C_COMPILER_TARGET)
        list(APPEND _keel_rt_leaf_flags "--target=${CMAKE_C_COMPILER_TARGET}")
    endif()
    if(APPLE)
        foreach(arch IN LISTS CMAKE_OSX_ARCHITECTURES)
            list(APPEND _keel_rt_leaf_flags -arch "${arch}")
        endforeach()
        if(CMAKE_OSX_DEPLOYMENT_TARGET)
            list(APPEND _keel_rt_leaf_flags "-mmacosx-version-min=${CMAKE_OSX_DEPLOYMENT_TARGET}")
        else()
            list(APPEND _keel_rt_leaf_flags -mmacosx-version-min=14.0)
        endif()
    elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
        list(APPEND _keel_rt_leaf_flags -mno-outline-atomics)
    endif()
    set(_keel_rt_arch_dir "${CMAKE_CURRENT_SOURCE_DIR}/runtime/arch")
    set(_keel_rt_arch_object "${CMAKE_CURRENT_BINARY_DIR}/keel_rt_arch.o")
    add_custom_command(OUTPUT "${_keel_rt_arch_object}"
        COMMAND "${KEEL_WASM_CLANG}" ${_keel_rt_leaf_flags} -c
                "${_keel_rt_arch_dir}/native.S" -o "${_keel_rt_arch_object}"
        DEPENDS "${_keel_rt_arch_dir}/native.S" "${_keel_rt_arch_dir}/aarch64_aapcs.S"
                "${_keel_rt_arch_dir}/x86_64_sysv.S" "${_keel_rt_arch_dir}/x86_64_windows.S"
        VERBATIM)
    target_sources(keel_rt PRIVATE "${_keel_rt_arch_object}")
    target_sources(keel_rt_sys PRIVATE "${_keel_rt_arch_object}")
endif()
if(_keel_static_crypto AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The native driver links libkeel_rt followed by libkeel_crypto_rt.
    # Only callers of the libcrypto-backed operators pull in its objects.
    set(_keel_crypto_archive
        "${CMAKE_CURRENT_BINARY_DIR}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_crypto_rt${CMAKE_STATIC_LIBRARY_SUFFIX}")
    add_custom_command(OUTPUT "${_keel_crypto_archive}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different
                "${_keel_static_crypto}" "${_keel_crypto_archive}"
        DEPENDS "${_keel_static_crypto}"
        VERBATIM)
    add_custom_target(keel_crypto_rt_stage ALL DEPENDS "${_keel_crypto_archive}")
    add_library(keel_crypto_rt STATIC IMPORTED GLOBAL)
    set_target_properties(keel_crypto_rt PROPERTIES
        IMPORTED_LOCATION "${_keel_crypto_archive}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include")
    add_dependencies(keel_crypto_rt keel_crypto_rt_stage)
elseif(NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The driver expects this archive even when the static backend is absent.
    # The portable operators and operating-system CSPRNG remain available.
    set(_keel_crypto_compat_source "${CMAKE_CURRENT_BINARY_DIR}/keel_crypto_compat.c")
    file(GENERATE OUTPUT "${_keel_crypto_compat_source}"
        CONTENT "typedef int keel_crypto_compat_translation_unit;\n")
    add_library(keel_crypto_rt STATIC "${_keel_crypto_compat_source}")
    keel_enable_warnings(keel_crypto_rt)
endif()
foreach(runtime_archive IN ITEMS keel_rt_core keel_rt_sys keel_rt)
    target_include_directories(${runtime_archive} PUBLIC runtime/abi/include)
endforeach()
foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)
    target_include_directories(${runtime_objects} PRIVATE runtime/abi/include)
    set_target_properties(${runtime_objects} PROPERTIES POSITION_INDEPENDENT_CODE ON)
    target_compile_options(${runtime_objects} PRIVATE ${_keel_rt_atomic_flags})
    if(MSVC)
        target_compile_options(${runtime_objects} PRIVATE /Gy)
    else()
        # Dynamic-library builds embed this archive. Runtime internals must never
        # become part of the shared library's exported symbol set.
        target_compile_options(${runtime_objects} PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden)
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            target_compile_definitions(${runtime_objects} PRIVATE _GNU_SOURCE)
        endif()
    endif()
    if(APPLE)
        # The runtime ships inside generated programs, whose deployment target can
        # be older than the compiler host and its LLVM and LLD dependencies.
        if(CMAKE_OSX_DEPLOYMENT_TARGET)
            set(_keel_macos_program_min_version "${CMAKE_OSX_DEPLOYMENT_TARGET}")
        else()
            set(_keel_macos_program_min_version "14.0")
            target_compile_options(${runtime_objects} PRIVATE "-mmacosx-version-min=${_keel_macos_program_min_version}")
        endif()
    endif()
    if(WIN32)
        target_compile_definitions(${runtime_objects} PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
        if(MSVC)
            target_compile_options(${runtime_objects} PRIVATE /utf-8 /experimental:c11atomics)
        endif()
    endif()
endforeach()
if(NOT MSVC)
    foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)
        target_compile_options(${runtime_objects} PRIVATE -fexceptions)
    endforeach()
endif()
add_library(keel_rt_obs_stub STATIC runtime/native/rt_obs_stub.c ${kova_obs_sources})
if(WIN32)
    target_sources(keel_rt_obs_stub PRIVATE runtime/native/rt_obs_uds_windows.c)
endif()
target_include_directories(keel_rt_obs_stub PUBLIC runtime/abi/include)
set_target_properties(keel_rt_obs_stub PROPERTIES POSITION_INDEPENDENT_CODE ON)
keel_enable_warnings(keel_rt_obs_stub)
if(UNIX)
    target_compile_options(keel_rt_obs_stub PRIVATE
        -Os -ffunction-sections -fdata-sections -fvisibility=hidden ${_keel_rt_atomic_flags})
endif()
endif()

if(WIN32)
    # The portable seed still imports the COFF UDS fallback. Define this target
    # outside the runtime cache-miss block so cache hits can link it as well.
    add_library(keel_rt_obs_uds STATIC runtime/native/rt_obs_uds_windows.c)
    target_include_directories(keel_rt_obs_uds PRIVATE runtime/abi/include)
    keel_enable_warnings(keel_rt_obs_uds)
    target_link_libraries(keel_rt_obs_uds PUBLIC advapi32)
endif()

if(WIN32)
    set(_keel_rt_system_libraries ws2_32 bcrypt synchronization advapi32 crypt32 user32)
    if(TARGET keel_crypto_rt)
        target_link_libraries(keel_crypto_rt INTERFACE crypt32 user32 advapi32)
    endif()
    if(TARGET keel_rt_obs_stub)
        target_link_libraries(keel_rt_obs_stub ${_keel_runtime_link_scope} advapi32)
    endif()
else()
    find_package(Threads REQUIRED)
    set(_keel_rt_system_libraries Threads::Threads ${CMAKE_DL_LIBS})
    if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
        list(APPEND _keel_rt_system_libraries "${KOVA_MUSL_SYSROOT}/lib/libunwind.a")
    endif()
    if(NOT KEEL_PREBUILT_RUNTIME_DIR)
        target_link_libraries(keel_rt_sys_objects PRIVATE Threads::Threads)
        target_link_libraries(keel_rt_core_objects PRIVATE Threads::Threads)
        target_link_libraries(keel_rt_compact_objects PRIVATE Threads::Threads)
    endif()
endif()
foreach(runtime_archive IN ITEMS keel_rt_sys keel_rt)
    target_link_libraries(${runtime_archive} ${_keel_runtime_link_scope}
        ${_keel_rt_system_libraries} keel_crypto_rt)
    if(MSVC)
        # C++ callers of the native runtime must allow traps to unwind through C linkage.
        target_compile_options(${runtime_archive} INTERFACE "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endif()
endforeach()

# LLVM/LLD are used through the native bridge.
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND ${LLVM_DEFINITIONS})
if(APPLE)
    set(_keel_macos_sdk "${CMAKE_OSX_SYSROOT}")
    if(NOT _keel_macos_sdk)
        execute_process(
            COMMAND xcrun --show-sdk-path
            OUTPUT_VARIABLE _keel_macos_sdk
            OUTPUT_STRIP_TRAILING_WHITESPACE
            ERROR_QUIET
        )
    endif()
endif()

# Select host platform LLD driver library
if(NOT _keel_prebuilt_shared_bridge)
if(APPLE)
    set(_keel_lld_driver_target lldMachO)
    set(_keel_lld_driver_static liblldMachO.a)
elseif(WIN32)
    set(_keel_lld_driver_target lldCOFF)
    set(_keel_lld_driver_static lldCOFF)
else()
    set(_keel_lld_driver_target lldELF)
    set(_keel_lld_driver_static liblldELF.a)
endif()

option(KEEL_LINK_LLVM_DYLIB
    "Link against shared libLLVM instead of static LLVM archives for fast local builds (default OFF keeps static release builds)"
    OFF)

set(_keel_rpaths "")
if(_keel_auto_lazy_bridge AND UNIX AND NOT WIN32
   AND NOT KOVA_STATIC_TOOLCHAIN AND NOT KEEL_SHARED_LLVM_BRIDGE
   AND NOT _keel_compiler_only AND NOT KEEL_PREBUILT_LLVM_BRIDGE
   AND (_keel_lld_is_shared OR KEEL_LINK_LLVM_DYLIB))
    set(KEEL_LAZY_LLVM_BRIDGE ON)
endif()
if(KEEL_LAZY_LLVM_BRIDGE AND (WIN32 OR KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE
                              OR _keel_compiler_only OR KEEL_PREBUILT_LLVM_BRIDGE))
    set(KEEL_LAZY_LLVM_BRIDGE OFF)
endif()
if(KEEL_LAZY_LLVM_BRIDGE)
    message(STATUS "Lazy LLVM/LLD bridge enabled (dlopen libkova_llvm_bridge)")
endif()
if(KEEL_SHARED_LLVM_BRIDGE AND (_keel_lld_is_shared OR KEEL_LINK_LLVM_DYLIB))
    message(FATAL_ERROR "KEEL_SHARED_LLVM_BRIDGE requires static LLVM and LLD libraries")
endif()
if(_keel_lld_is_shared)
    # Match shared LLD with shared libLLVM to avoid duplicate cl::opt registration
    if(TARGET LLVM)
        set(_keel_llvm_link_libs LLVM)
    else()
        find_library(_keel_llvm_dylib NAMES LLVM LLVM-23 PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        set(_keel_llvm_link_libs ${_keel_llvm_dylib})
    endif()
    set(_keel_llvm_toolchain_libs
        ${_keel_lld_driver_target}
        lldWasm
        lldCommon
        ${_keel_llvm_link_libs}
    )
    get_target_property(_lld_loc lldCommon IMPORTED_LOCATION_RELEASE)
    if(NOT _lld_loc)
        get_target_property(_lld_loc lldCommon IMPORTED_LOCATION)
    endif()
    if(_lld_loc)
        get_filename_component(_lld_lib_dir "${_lld_loc}" DIRECTORY)
        list(APPEND _keel_rpaths "${_lld_lib_dir}")
    endif()
    list(APPEND _keel_rpaths ${LLVM_LIBRARY_DIRS})
else()
    if(KEEL_LINK_LLVM_DYLIB AND NOT WIN32)
        if(TARGET LLVM)
            set(keel_llvm_libs LLVM)
        else()
            find_library(_keel_llvm_dylib NAMES LLVM-${LLVM_VERSION_MAJOR} LLVM PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
            set(keel_llvm_libs ${_keel_llvm_dylib})
        endif()
        if(TARGET ZLIB::ZLIB)
            list(APPEND keel_llvm_libs ZLIB::ZLIB)
        endif()
        if(TARGET zstd::libzstd_shared)
            list(APPEND keel_llvm_libs zstd::libzstd_shared)
        elseif(TARGET zstd::libzstd_static)
            list(APPEND keel_llvm_libs zstd::libzstd_static)
        endif()
        list(APPEND _keel_rpaths ${LLVM_LIBRARY_DIRS})
    else()
        # Note: distro static liblldELF.a calls llvm::InitializeAllTargets() for LTO,
        # so default to ${LLVM_TARGETS_TO_BUILD}; custom single-arch LLVM/LLD builds
        # can override -DKEEL_LLVM_TARGETS=X86 (or AArch64).
        if(NOT (KEEL_LLVM_RELEASE AND CMAKE_BUILD_TYPE STREQUAL "Release"))
            set(KEEL_LLVM_TARGETS "${LLVM_TARGETS_TO_BUILD}" CACHE STRING
                "LLVM target components linked into the static bridge")
        endif()
        set(_keel_llvm_components
            core ${KEEL_LLVM_TARGETS} support target targetparser mc object bitwriter
            lto demangle option debuginfodwarf binaryformat remarks passes symbolize
        )
        # Linking lldCOFF by archive path bypasses its imported target dependencies.
        if(WIN32)
            list(APPEND _keel_llvm_components libdriver windowsdriver windowsmanifest)
        endif()
        if("LLVMDTLTO" IN_LIST LLVM_AVAILABLE_LIBS OR "dtlto" IN_LIST LLVM_AVAILABLE_LIBS)
            list(APPEND _keel_llvm_components dtlto)
        endif()
        llvm_map_components_to_libnames(keel_llvm_libs ${_keel_llvm_components})
    endif()

    find_library(KEEL_LLD_DRIVER_STATIC NAMES ${_keel_lld_driver_static} PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    find_library(KEEL_LLD_COMMON_STATIC NAMES liblldCommon.a lldCommon.lib PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    find_library(KEEL_LLD_WASM_STATIC NAMES liblldWasm.a lldWasm.lib PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    if(KEEL_LLD_DRIVER_STATIC AND KEEL_LLD_COMMON_STATIC AND KEEL_LLD_WASM_STATIC)
        set(_keel_llvm_toolchain_libs
            ${KEEL_LLD_DRIVER_STATIC}
            ${KEEL_LLD_WASM_STATIC}
            ${KEEL_LLD_COMMON_STATIC}
            ${keel_llvm_libs}
        )
    elseif(TARGET ${_keel_lld_driver_target} AND TARGET lldCommon AND TARGET lldWasm)
        set(_keel_llvm_toolchain_libs
            ${_keel_lld_driver_target}
            lldWasm
            lldCommon
            ${keel_llvm_libs}
        )
    else()
        find_library(KEEL_LLD_DRIVER_FALLBACK NAMES ${_keel_lld_driver_static} ${_keel_lld_driver_target} PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_WASM_FALLBACK NAMES lldWasm PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_COMMON_FALLBACK NAMES liblldCommon.a lldCommon PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        set(_keel_llvm_toolchain_libs
            ${KEEL_LLD_DRIVER_FALLBACK}
            ${KEEL_LLD_WASM_FALLBACK}
            ${KEEL_LLD_COMMON_FALLBACK}
            ${keel_llvm_libs}
        )
    endif()
endif()

set(_keel_has_llvm_jitlink FALSE)
if("LLVMJITLink" IN_LIST LLVM_AVAILABLE_LIBS OR "jitlink" IN_LIST LLVM_AVAILABLE_LIBS)
    set(_keel_has_llvm_jitlink TRUE)
endif()
set(_keel_bridge_libs ${_keel_llvm_toolchain_libs})
if(NOT _keel_lld_is_shared AND (NOT KEEL_LINK_LLVM_DYLIB OR WIN32))
    set(_keel_extra_bridge_components asmparser bitreader bitwriter ${KEEL_LLVM_TARGETS})
    if(_keel_has_llvm_jitlink)
        list(APPEND _keel_extra_bridge_components jitlink)
    endif()
    llvm_map_components_to_libnames(_keel_bridge_components ${_keel_extra_bridge_components})
    list(REMOVE_ITEM _keel_bridge_components ${_keel_bridge_libs})
    list(APPEND _keel_bridge_libs ${_keel_bridge_components})
endif()
endif()

if(KEEL_SHARED_LLVM_BRIDGE)
    include(cmake/KeelSharedLlvmBridge.cmake)
    if(NOT _keel_prebuilt_shared_bridge)
        keel_select_shared_bridge_cxx_runtime()
    endif()
endif()
if(_keel_development_config AND NOT _keel_compiler_only AND NOT _keel_prebuilt_shared_bridge)
    keel_toolchain_sdk_inputs(_keel_bridge_sdk_inputs ${_keel_bridge_libs} ${_keel_bridge_cxx_libs})
endif()
if(_keel_bridge_sdk_inputs)
    file(GLOB_RECURSE _keel_bridge_sources CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge/*")
    list(APPEND _keel_bridge_sources "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/hotpatch_reloc_core.h")
    if(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_filename "${CMAKE_SHARED_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
    else()
        set(_keel_bridge_filename "${CMAKE_STATIC_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_STATIC_LIBRARY_SUFFIX}")
        set(_keel_bridge_cache_mode FINGERPRINT_ONLY)
    endif()
    keel_toolchain_cache(llvm-bridge "${_keel_bridge_filename}" CXX ${_keel_bridge_cache_mode}
        INPUTS ${_keel_bridge_sources} ${_keel_bridge_sdk_inputs} "${CMAKE_CURRENT_LIST_FILE}"
            ${KEEL_PREBUILT_LLVM_BRIDGE}
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/KeelSharedLlvmBridge.cmake"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/keel_llvm_bridge.exports"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/keel_llvm_bridge.map"
        OPTIONS "${LLVM_PACKAGE_VERSION}" "${LLVM_DIR}" "${LLD_DIR}"
            ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS} ${LLVM_DEFINITIONS_LIST}
            "${LLVM_ENABLE_RTTI}" ${LLVM_TARGETS_TO_BUILD} ${_keel_bridge_libs} ${_keel_bridge_cxx_libs})
    if(_keel_llvm-bridge_cache_hit)
        get_filename_component(_keel_selected_bridge_dir "${_keel_llvm-bridge_cache_artifact}" DIRECTORY)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_selected_bridge_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm-bridge/${_keel_llvm-bridge_cache_key}")
    endif()
elseif(_keel_prebuilt_shared_bridge)
    set(_keel_llvm-bridge_cache_key prebuilt-shared)
endif()
if(_keel_prebuilt_shared_bridge)
    keel_import_shared_llvm_bridge()
elseif(_keel_llvm-bridge_cache_hit)
    keel_import_shared_llvm_bridge("${_keel_llvm-bridge_cache_artifact}")
else()
if(KEEL_PREBUILT_LLVM_BRIDGE)
    if(NOT EXISTS "${KEEL_PREBUILT_LLVM_BRIDGE}" OR IS_DIRECTORY "${KEEL_PREBUILT_LLVM_BRIDGE}")
        message(FATAL_ERROR "KEEL_PREBUILT_LLVM_BRIDGE must point to a bridge archive")
    endif()
    add_library(keel_llvm_bridge STATIC IMPORTED)
    set_target_properties(keel_llvm_bridge PROPERTIES
        IMPORTED_LOCATION "${KEEL_PREBUILT_LLVM_BRIDGE}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge")
    if(UNIX AND KOVA_STATIC_TOOLCHAIN)
        set(_keel_bridge_cxx_runtime "")
    elseif(APPLE)
        set(_keel_bridge_cxx_runtime c++)
    elseif(WIN32)
        set(_keel_bridge_cxx_runtime "$<IF:${_keel_win_crt_static},libcpmt,msvcprt>${_keel_win_crt_suffix}.lib")
    else()
        set(_keel_bridge_cxx_runtime stdc++)
    endif()
    target_link_libraries(keel_llvm_bridge INTERFACE ${_keel_bridge_libs} "${_keel_bridge_cxx_runtime}")
else()
    if(KEEL_LAZY_LLVM_BRIDGE)
        set(_keel_bridge_impl_target kova_llvm_bridge)
        add_library(kova_llvm_bridge SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_impl_target keel_llvm_bridge)
        add_library(keel_llvm_bridge SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    else()
        set(_keel_bridge_impl_target keel_llvm_bridge)
        add_library(keel_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge.cpp)
    endif()
    target_sources(${_keel_bridge_impl_target} PRIVATE
        compiler/backend/llvm/bridge/pir_types.cpp
        compiler/backend/llvm/bridge/pir_lower.cpp
        compiler/backend/llvm/bridge/pir_lower_expr.cpp
        compiler/backend/llvm/bridge/pir_lower_agg.cpp
        compiler/backend/llvm/bridge/pir_lower_control.cpp
        compiler/backend/llvm/bridge/pir_lower_rt.cpp
        compiler/backend/llvm/bridge/pir_dwarf.cpp
    )
    if(APPLE)
        target_sources(${_keel_bridge_impl_target} PRIVATE compiler/backend/llvm/bridge/macho_stack.c)
    endif()
    target_include_directories(${_keel_bridge_impl_target} PUBLIC compiler/backend/llvm/bridge)
    target_include_directories(${_keel_bridge_impl_target} PRIVATE runtime/native)
    target_include_directories(${_keel_bridge_impl_target} SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
    target_compile_definitions(${_keel_bridge_impl_target} PRIVATE ${LLVM_DEFINITIONS_LIST})
    if(APPLE AND CMAKE_OSX_DEPLOYMENT_TARGET AND (KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE OR KEEL_LAZY_LLVM_BRIDGE))
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE
            KOVA_MACOS_DEPLOYMENT_TARGET="${CMAKE_OSX_DEPLOYMENT_TARGET}")
    endif()
    if("WebAssembly" IN_LIST LLVM_TARGETS_TO_BUILD)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KEEL_LLVM_BRIDGE_HAS_WASM)
    endif()
    if(_keel_has_llvm_jitlink)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KEEL_LLVM_BRIDGE_HAS_JITLINK)
    endif()
    if(DEFINED LLVM_ENABLE_RTTI AND NOT LLVM_ENABLE_RTTI)
        # ObjectOutput derives from LLVM's raw_fd_ostream.
        if(MSVC)
            target_compile_options(${_keel_bridge_impl_target} PRIVATE /GR-)
        else()
            target_compile_options(${_keel_bridge_impl_target} PRIVATE -fno-rtti)
        endif()
    endif()
    target_link_libraries(${_keel_bridge_impl_target} PRIVATE ${_keel_bridge_libs})
    keel_enable_warnings(${_keel_bridge_impl_target})
    if(KEEL_LAZY_LLVM_BRIDGE)
        set_target_properties(kova_llvm_bridge PROPERTIES
            LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}")
        if(APPLE)
            set_target_properties(kova_llvm_bridge PROPERTIES
                MACOSX_RPATH ON INSTALL_NAME_DIR "@rpath" BUILD_WITH_INSTALL_NAME_DIR ON)
            target_link_options(kova_llvm_bridge PRIVATE "LINKER:-dead_strip")
        endif()
        if(_keel_rpaths AND UNIX)
            set_target_properties(kova_llvm_bridge PROPERTIES
                BUILD_RPATH "${_keel_rpaths}"
                INSTALL_RPATH "${_keel_rpaths}")
        endif()
        add_library(keel_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge_lazy.c)
        target_include_directories(keel_llvm_bridge PUBLIC compiler/backend/llvm/bridge)
        target_compile_definitions(keel_llvm_bridge PRIVATE
            KOVA_LLVM_BRIDGE_LIB_NAME="$<TARGET_FILE_NAME:kova_llvm_bridge>"
            KOVA_LLVM_BRIDGE_DEFAULT_PATH="$<TARGET_FILE:kova_llvm_bridge>")
        if(UNIX AND NOT APPLE)
            target_link_libraries(keel_llvm_bridge INTERFACE ${CMAKE_DL_LIBS} pthread)
        endif()
        keel_enable_warnings(keel_llvm_bridge)
        add_dependencies(keel_llvm_bridge kova_llvm_bridge)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        keel_configure_shared_llvm_bridge()
        if(_keel_selected_bridge_dir)
            set_target_properties(keel_llvm_bridge PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${_keel_selected_bridge_dir}")
            keel_publish_toolchain_cache(keel_llvm_bridge llvm-bridge)
        endif()
    endif()
endif()
endif()

# Keep runtime lookup independent of cache publication and output placement.
if(_keel_selected_bridge_dir)
    set(_keel_bridge_rpath_dir "${_keel_selected_bridge_dir}")
elseif(KEEL_SHARED_LLVM_BRIDGE AND UNIX)
    set(_keel_bridge_rpath_dir "${CMAKE_CURRENT_BINARY_DIR}")
endif()

function(keel_apply_rpath target)
    if(KEEL_SHARED_LLVM_BRIDGE AND UNIX)
        keel_apply_shared_bridge_rpath(${target})
    elseif(NOT KEEL_LAZY_LLVM_BRIDGE AND _keel_rpaths AND UNIX)
        set_target_properties(${target} PROPERTIES
            BUILD_RPATH "${_keel_rpaths}"
            INSTALL_RPATH "${_keel_rpaths}"
        )
    endif()
endfunction()

function(keel_apply_host_link_options target)
    if(APPLE)
        target_link_options(${target} PRIVATE -Wl,-stack_size,0x2000000)
    endif()
    if(NOT KOVA_STATIC_TOOLCHAIN)
        keel_apply_rpath(${target})
    elseif(UNIX)
        list(GET LLVM_LIBRARY_DIRS 0 libdir)
        set(archives "${libdir}/libc++.a" "${libdir}/libc++abi.a")
        if(APPLE)
            # Keep static C++ definitions from interposing on macOS 26+ typed
            # allocation. gen_backend_rsp.py carries these pairs into both
            # embedded LLD response files from the kova-seed-boot link line.
            target_link_options(${target} PRIVATE -Wl,-dead_strip
                "-Wl,-unexported_symbol,__Z*"
                "-Wl,-unexported_symbol,___cxa_*"
                "-Wl,-unexported_symbol,___gxx_*")
        else()
            list(APPEND archives "${libdir}/libunwind.a")
            target_link_options(${target} PRIVATE -Wl,--gc-sections)
        endif()
        foreach(archive IN LISTS archives)
            if(NOT EXISTS "${archive}")
                message(FATAL_ERROR "Static LLVM SDK is missing ${archive}")
            endif()
        endforeach()
        target_link_options(${target} PRIVATE -nostdlib++)
        target_link_libraries(${target} PRIVATE ${archives})
    endif()
endfunction()

endif()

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
    add_executable(kova-seed-boot bootstrap/boot_from_kir.c
        bootstrap/seed_hooks/kova_sl_arm_comutex_uninterruptible.c
        bootstrap/seed_hooks/kova_sl_arm_semaphore_uninterruptible.c
        $<TARGET_OBJECTS:keel_seed_wait_stubs>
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
            legacy_stdio_definitions.lib kernel32.lib ws2_32.lib bcrypt.lib synchronization.lib
            advapi32.lib crypt32.lib user32.lib)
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
    set(_keel_seed_context_sources
        "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_context_compat.c"
        "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_hooks/kova_sl_arm_comutex_uninterruptible.c"
        "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_hooks/kova_sl_arm_semaphore_uninterruptible.c")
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
                "${_keel_seed_context_lib}" "${_keel_seed_rt_core_lib}"
                "@${_keel_bootstrap_link_rsp}" "${_keel_seed_link_after}"
        DEPENDS kova-seed-boot "${_keel_seed_context_lib}" "${_keel_seed_rt_core_lib}" $<TARGET_OBJECTS:keel_seed_wait_stubs>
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
            # Self-hosted objects must be rebuilt with the Stage-1 compiler.
            # Reusing a global compiler-cache object can retain vtables emitted
            # by an older compiler across CGUs.
            "KEEL_NO_CACHE=1"
            "$<$<CONFIG:Debug>:KEEL_CGU_JOBS=1>"
            "KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1" ${_keel_seed_worker_env}
        COMPILE ${_keel_stage1_bootstrap_command} build "${_keel_bootstrap_entry}"
            --self-link ${_keel_seed_context_option} ${_keel_seed_rt_core_option}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
        LINK_INPUTS ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib} ${_keel_seed_fs_cache_inputs}
            "$<$<PLATFORM_ID:Windows>:${_keel_seed_sched_inputs}>"
        DEPENDS ${_keel_stage1_bootstrap_dep} "${_keel_bootstrap_link_rsp}" ${_keel_stage1_dll}
                ${_keel_bootstrap_std_dep} ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib})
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
            --self-link ${_keel_seed_context_option} ${_keel_seed_rt_core_option}
            "$<$<CONFIG:Debug>:${_keel_stage1_debug_opt}>$<$<NOT:$<CONFIG:Debug>>:--release>"
            ${_keel_bootstrap_depfile_arg}
    ${_keel_bootstrap_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_stage1_source_deps} ${_keel_stage1_bootstrap_dep} "${_keel_backend_rsp}"
            ${_keel_prebuilt_backend_inputs} ${_keel_stage1_dll} ${_keel_bootstrap_std_dep} ${_keel_seed_context_lib} ${_keel_seed_rt_core_lib}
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
        COMMAND ${_keel_stage1_bootstrap_env}
                "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KEEL_NO_CACHE=1"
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
if(TARGET keel_rt_obs_stub)
    add_dependencies(kova keel_rt_obs_stub)
endif()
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
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/boot_from_kir.c"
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
        LINK_INPUTS)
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

# Several test fixtures use the native SDK's C++ compiler.
if(NOT CMAKE_CXX_COMPILER_LOADED)
    return()
endif()

# Tests
enable_testing()
option(KOVA_ENABLE_LEGACY_KIR_CTESTS "Enable pre-Zero-KIR legacy CTest suites and stage1-tests harness" OFF)
add_test(NAME kova_rt_abi_parity_checker
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_check_rt_abi_parity.py")
add_test(NAME kova_coff_comdat_scope
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_coff_comdat_scope.py")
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
    add_dependencies(kova kova_llvm_bridge_abi_tests)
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

foreach(_fixture IN ITEMS v1_p0_hir_selfcheck obs_agent_stream_test win64_path_view_test win64_managed_ref_test wasm_evidence_ranges_test r16_windows_hir_field_lookup r17_windows_hir_field_metadata r18_windows_path_dedup)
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
        ${_keel_memory_test_class}.test_lint_distinguishes_packages_and_keeps_sibling_copy_warnings
        ${_keel_memory_test_class}.test_lint_rechecks_siblings_after_package_analysis_fails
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

# Dedicated CSPRNG fault-injection object compiled only for tests that exercise
# OS RNG failure propagation. Production archives (keel_rt / keel_rt_sys) never
# include this object or define KEEL_CSPRNG_FAULT_INJECTION.
add_library(keel_rt_os_crypto_fault_test_objects OBJECT runtime/native/rt_os_crypto.c)
target_include_directories(keel_rt_os_crypto_fault_test_objects PRIVATE runtime/abi/include)
target_compile_definitions(keel_rt_os_crypto_fault_test_objects PRIVATE KEEL_CSPRNG_FAULT_INJECTION=1)
set_target_properties(keel_rt_os_crypto_fault_test_objects PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_compile_options(keel_rt_os_crypto_fault_test_objects PRIVATE ${_keel_rt_atomic_flags})
if(MSVC)
    target_compile_options(keel_rt_os_crypto_fault_test_objects PRIVATE /Gy /utf-8 /experimental:c11atomics)
else()
    target_compile_options(keel_rt_os_crypto_fault_test_objects PRIVATE
        -ffunction-sections -fdata-sections -fvisibility=hidden -fexceptions)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        target_compile_definitions(keel_rt_os_crypto_fault_test_objects PRIVATE _GNU_SOURCE)
    endif()
endif()
if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
    target_compile_options(keel_rt_os_crypto_fault_test_objects PRIVATE "-mmacosx-version-min=14.0")
endif()
if(WIN32)
    target_compile_definitions(keel_rt_os_crypto_fault_test_objects PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
else()
    target_link_libraries(keel_rt_os_crypto_fault_test_objects PRIVATE Threads::Threads)
endif()

function(keel_enable_csprng_fault_test target)
    target_sources(${target} PRIVATE $<TARGET_OBJECTS:keel_rt_os_crypto_fault_test_objects>)
    target_compile_definitions(${target} PRIVATE KEEL_CSPRNG_FAULT_INJECTION=1)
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
keel_enable_csprng_fault_test(kova_rt_os_crypto_tests)
add_executable(kova_rt_os_crypto_prod_tests tests/rt_c99/test_rt_os_crypto.c)
set_target_properties(kova_rt_os_crypto_prod_tests PROPERTIES
    C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
keel_link_test_runtime(kova_rt_os_crypto_prod_tests)
keel_enable_warnings(kova_rt_os_crypto_prod_tests)
add_test(NAME kova_rt_os_crypto_prod_tests COMMAND kova_rt_os_crypto_prod_tests)
add_dependencies(kova_rt_os_crypto_tests kova_rt_os_crypto_prod_tests)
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
add_dependencies(kova kova_rt_debug_tests)

add_executable(kova_pal_windows_env_tests tests/test_pal_windows_env.c)
set_target_properties(kova_pal_windows_env_tests PROPERTIES C_STANDARD 99 C_EXTENSIONS OFF)
target_include_directories(kova_pal_windows_env_tests PRIVATE runtime/native)
keel_enable_warnings(kova_pal_windows_env_tests)
add_test(NAME kova_pal_windows_env_tests COMMAND kova_pal_windows_env_tests)

keel_add_runtime_test(collections)
keel_add_runtime_test(obs_stub keel_rt_obs_stub)
keel_enable_csprng_fault_test(kova_rt_obs_stub_tests)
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

# The static Linux runtime is compiled against the musl sysroot. The E2E
# helper links the host SQLite library, which is a glibc build on the nightly
# runners, so registering it would mix incompatible libc ABIs.
if(UNIX AND NOT (CMAKE_SYSTEM_NAME STREQUAL "Linux" AND KOVA_STATIC_TOOLCHAIN))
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
        kova_llvm_zero_ll_stage23_bootstrap
        kova_rt_abi_parity_checker
        kova_llvm_bridge_worker_cache
        kova_llvm_bridge_abi_tests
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
        kova_rt_os_crypto_tests
        kova_rt_os_crypto_prod_tests
        kova_rt_obs_stub_tests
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
