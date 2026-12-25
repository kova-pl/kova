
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
    include(cmake/KovaBootstrapBackend.cmake)
    kova_read_bootstrap_backend("${_keel_backend_candidate}" _keel_prebuilt_backend_inputs _keel_backend_error)
    if(NOT _keel_backend_error AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
        kova_check_bootstrap_host_shims("${_keel_backend_candidate}" _keel_backend_error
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
    include(cmake/KovaSharedLlvmBridge.cmake)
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
set(_kova_seed_bitcode "")
set(_kova_seed_cbpir "")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_kova_seed_manifest}" "${_kova_seed_fetcher}")
if(KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_PREBUILT_STAGE1_COMPILER AND NOT KOVA_BOOTSTRAP
   AND KEEL_BOOTSTRAP_SEED STREQUAL _kova_seed_default)
    set(KOVA_BOOTSTRAP_USES_DEFAULT_SEED ON CACHE INTERNAL
        "Whether CMake configured Stage-1 bootstrap from the default pinned seed")
    execute_process(COMMAND "${Python3_EXECUTABLE}" "${_kova_seed_fetcher}"
        --manifest "${_kova_seed_manifest}" --format json
        RESULT_VARIABLE _kova_seed_result OUTPUT_VARIABLE _kova_seed_paths
        ERROR_VARIABLE _kova_seed_error OUTPUT_STRIP_TRAILING_WHITESPACE)
    if(NOT _kova_seed_result STREQUAL "0")
        message(FATAL_ERROR "Bootstrap seed resolution failed: ${_kova_seed_error}")
    endif()
    string(JSON _kova_seed_bitcode GET "${_kova_seed_paths}" bitcode)
    string(JSON _kova_seed_cbpir GET "${_kova_seed_paths}" cbpir)
    # Keep the cache entry unchanged so subsequent configurations re-resolve it.
    set(KEEL_BOOTSTRAP_SEED "${_kova_seed_bitcode}")
else()
    set(KOVA_BOOTSTRAP_USES_DEFAULT_SEED OFF CACHE INTERNAL
        "Whether CMake configured Stage-1 bootstrap from the default pinned seed")
endif()
include(cmake/KovaToolchainCache.cmake)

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
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_C_STANDARD 11)
if(MSVC)
    add_compile_options($<$<COMPILE_LANGUAGE:C>:/experimental:c11atomics>)
endif()
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
