cmake_minimum_required(VERSION 3.20)

set(KEELC_BOOTSTRAP "" CACHE FILEPATH
    "Optional path to an existing keelc executable or Python wrapper to bootstrap Stage-1")
set(KEEL_BOOTSTRAP_BACKEND_RSP "" CACHE FILEPATH
    "Prebuilt backend linker response file for a compiler-only build with KEELC_BOOTSTRAP")

if(KEEL_BOOTSTRAP_BACKEND_RSP)
    project(keelc VERSION 0.2.0 LANGUAGES NONE)
else()
    project(keelc VERSION 0.2.0 LANGUAGES C CXX)
endif()

option(KEEL_BOOTSTRAP_FROM_SEED
    "Bootstrap Stage-1 from bootstrap/stage1_seed.kir via C-ABI backend without building the C++ Stage-0 frontend binary"
    ON)
option(KEEL_ENABLE_SLOW_BOOTSTRAP_TEST "Run the full cold-seed bootstrap dependency test" OFF)
option(KEEL_LEGACY_STAGE0 "Enable the legacy C++ source bootstrap and its compiler comparisons" OFF)
option(KEEL_LLVM_RELEASE
    "Require static LLVM and LLD with only the host and WebAssembly target families for Release builds"
    OFF)

get_property(_keel_llvm_targets_help CACHE KEEL_LLVM_TARGETS PROPERTY HELPSTRING)
if(_keel_llvm_targets_help STREQUAL "Release LLVM target families")
    # Drop the release helper's cache entry left by older configurations.
    unset(KEEL_LLVM_TARGETS CACHE)
    unset(_keel_llvm_targets_help)
endif()

if(NOT KEEL_BOOTSTRAP_BACKEND_RSP AND KEEL_LLVM_RELEASE AND CMAKE_BUILD_TYPE STREQUAL "Release")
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

set(KEEL_BOOTSTRAP_SEED "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir" CACHE FILEPATH
    "Path to the Stage-1 KIR bootstrap seed used when KEEL_BOOTSTRAP_FROM_SEED is ON")

if(KEELC_BOOTSTRAP AND KEEL_BOOTSTRAP_FROM_SEED)
    message(FATAL_ERROR "Specify at most one of KEELC_BOOTSTRAP or KEEL_BOOTSTRAP_FROM_SEED=ON")
endif()

if(NOT KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_LEGACY_STAGE0 AND NOT KEELC_BOOTSTRAP)
    message(FATAL_ERROR "Enable KEEL_BOOTSTRAP_FROM_SEED or set KEELC_BOOTSTRAP when KEEL_LEGACY_STAGE0 is OFF")
endif()

find_package(Python3 REQUIRED COMPONENTS Interpreter)

# A prebuilt backend provides the native inputs for the Stage-1 rules below.
if(NOT KEEL_BOOTSTRAP_BACKEND_RSP)
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Cross-platform LLVM 23 & LLD 23 discovery (Linux x86_64 / macOS arm64 / Windows x86_64)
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

find_package(LLVM REQUIRED CONFIG HINTS ${_keel_llvm_hints})
if(LLVM_VERSION_MAJOR LESS 23)
    message(FATAL_ERROR "LLVM 23+ is required, found ${LLVM_PACKAGE_VERSION}")
endif()
# Prefer LLD from the selected LLVM SDK before looking at platform defaults.
find_package(LLD REQUIRED CONFIG HINTS "${LLVM_CMAKE_DIR}/../lld" ${_keel_lld_hints})

# Decide static vs shared LLVM/LLD linkage automatically based on installed LLD targets
# (static on Ubuntu llvm-23-dev / static Windows builds; shared on Homebrew macOS)
set(_keel_lld_is_shared FALSE)
if(TARGET lldCommon)
    get_target_property(_lld_common_type lldCommon TYPE)
    if(_lld_common_type STREQUAL "SHARED_LIBRARY")
        set(_keel_lld_is_shared TRUE)
    endif()
endif()

if(_keel_lld_is_shared)
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (shared) + LLD (${LLD_DIR})")
else()
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (static) + LLD (${LLD_DIR})")
endif()

function(keel_enable_warnings target)
    if(MSVC)
        target_compile_options(${target} PRIVATE
            $<$<COMPILE_LANGUAGE:CXX>:/W4 /utf-8>
            $<$<COMPILE_LANGUAGE:C>:/W3 /utf-8 /experimental:c11atomics>
        )
        target_compile_definitions(${target} PRIVATE _CRT_SECURE_NO_WARNINGS WIN32_LEAN_AND_MEAN NOMINMAX)
    else()
        target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
        if(WIN32)
            target_compile_definitions(${target} PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
        endif()
    endif()
endfunction()

# 0. runtime: Share source lists between the native core and WASM packs.
set(_keel_wasm_micro_sources
    src/runtime/rt_wasm_core.c
    src/runtime/rt_wasm_waker.c
    src/runtime/rt_mem_arena.c
    src/runtime/rt_mem_island.c
    src/runtime/rt_types_core.c
    src/runtime/rt_stackless.c
)
set(_keel_wasm_gc_sources src/runtime/rt_mem_gc.c)
set(_keel_wasm_collections_sources src/runtime/rt_collections.c)
set(_keel_wasm_bytes_sources src/runtime/rt_bytes.c)
set(_keel_wasm_err_sources src/runtime/rt_err_cold.c)
set(_keel_wasm_json_sources src/runtime/rt_wasm_json.c)
set(_keel_wasm_debug_sources src/runtime/rt_wasm_debug.c)
set(_keel_wasm_loader_source src/runtime/rt_wasm_loader.c)

add_library(keel_rt_core_objects OBJECT
    ${_keel_wasm_micro_sources}
    ${_keel_wasm_gc_sources}
    ${_keel_wasm_collections_sources}
    ${_keel_wasm_bytes_sources}
    ${_keel_wasm_err_sources}
    ${_keel_wasm_debug_sources}
    src/runtime/rt_mem_legacy.c
    src/runtime/rt_types_legacy.c
)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm(32|64)$")
    target_sources(keel_rt_core_objects PRIVATE
        ${_keel_wasm_json_sources} ${_keel_wasm_loader_source})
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
                "-I${CMAKE_CURRENT_SOURCE_DIR}/include" -c "${CMAKE_CURRENT_SOURCE_DIR}/${source}"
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

if(KEEL_WASM_CLANG AND KEEL_WASM_AR)
    file(GLOB _keel_runtime_headers CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/include/keel/runtime/*.h"
        "${CMAKE_CURRENT_SOURCE_DIR}/src/runtime/*.h")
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
                SOURCES src/runtime/rt_wasip2.c EXTRA_DEPENDS src/runtime/rt_wasm_math.c)
            keel_add_wasm_archive(wasip2 ${objects})
            continue()
        endif()

        set(compat_objects "")
        foreach(pack IN ITEMS micro gc collections bytes err json debug)
            set(sources ${_keel_wasm_${pack}_sources})
            keel_compile_wasm_objects(objects "${triple}" "${directory}/standalone" SOURCES ${sources})
            keel_add_wasm_archive("${pack}_${arch}" ${objects})
            if(pack STREQUAL "micro")
                list(APPEND sources "${_keel_wasm_loader_source}")
            endif()
            keel_compile_wasm_objects(objects "${triple}" "${directory}/pic" SOURCES ${sources} FLAGS ${pic_flags})
            keel_add_wasm_archive("${pack}_${arch}_pic" ${objects})
            if(NOT pack STREQUAL "debug")
                list(APPEND compat_objects ${objects})
            endif()
        endforeach()
        keel_compile_wasm_objects(math_objects "${triple}" "${directory}/standalone"
            SOURCES src/runtime/rt_wasm_math.c)
        keel_add_wasm_archive("math_${arch}" ${math_objects})
        keel_compile_wasm_objects(math_pic_objects "${triple}" "${directory}/pic"
            SOURCES src/runtime/rt_wasm_math.c FLAGS ${pic_flags})
        keel_add_wasm_archive("math_${arch}_pic" ${math_pic_objects})

        # The existing layered compiler loads this single archive and expects
        # the backtrace entry point. Keep those callers working during migration.
        keel_compile_wasm_objects(backtrace "${triple}" "${directory}/compat"
            SOURCES ${_keel_wasm_debug_sources} FLAGS ${pic_flags} -DKEEL_WASM_BACKTRACE_ONLY=1)
        keel_add_wasm_archive("core_${arch}" ${compat_objects} ${backtrace})
        keel_compile_wasm_objects(trace "${triple}" "${directory}/standalone"
            SOURCES src/runtime/rt_wasm_trace.c)
        keel_add_wasm_archive("trace_${arch}" ${trace})
    endforeach()
endif()
add_custom_target(keel_rt_wasm DEPENDS ${_keel_wasm_archives})
add_library(keel_rt_sys_objects OBJECT
    src/runtime/keel_rt.c
    src/runtime/rt_core.c
    src/runtime/rt_coro.c
    src/runtime/rt_carrier.c
    src/runtime/rt_stack.c
    src/runtime/rt_sched.c
    src/runtime/rt_sync.c
    src/runtime/rt_keel_abi.c
    src/runtime/rt_keel_dispatch.c
    src/runtime/rt_io.c
    src/runtime/rt_net_public.c
    src/runtime/rt_tls_dyn.c
    src/runtime/rt_http_tls.c
    src/runtime/rt_fs.c
    src/runtime/rt_os_crypto.c
    src/runtime/rt_debug.c
    src/runtime/rt_sql.c
)
# Release executables can select these entry objects ahead of keel_rt.
# The full runtime remains available to diagnostics clients and embedders.
add_library(keel_rt_compact_objects OBJECT src/runtime/keel_rt.c src/runtime/rt_debug.c)
target_compile_definitions(keel_rt_compact_objects PRIVATE KEEL_RT_COMPACT=1)
add_library(keel_rt_compact STATIC $<TARGET_OBJECTS:keel_rt_compact_objects>)
add_library(keel_rt_core STATIC $<TARGET_OBJECTS:keel_rt_core_objects>)
add_library(keel_rt_sys STATIC $<TARGET_OBJECTS:keel_rt_sys_objects>)
add_library(keel_rt STATIC
    $<TARGET_OBJECTS:keel_rt_core_objects>
    $<TARGET_OBJECTS:keel_rt_sys_objects>
)
add_library(keel_crypto_rt STATIC src/runtime/rt_ed25519.c)
keel_enable_warnings(keel_crypto_rt)
foreach(runtime_archive IN ITEMS keel_rt_core keel_rt_sys keel_rt keel_crypto_rt)
    target_include_directories(${runtime_archive} PUBLIC include)
endforeach()
foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects keel_crypto_rt)
    target_include_directories(${runtime_objects} PRIVATE include)
    set_target_properties(${runtime_objects} PROPERTIES POSITION_INDEPENDENT_CODE ON)
    if(MSVC)
        target_compile_options(${runtime_objects} PRIVATE /Gy)
    else()
        # Dynamic-library builds embed this archive. Runtime internals must never
        # become part of the shared library's exported symbol set.
        target_compile_options(${runtime_objects} PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden)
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
            target_compile_definitions(${runtime_objects} PRIVATE _CRT_SECURE_NO_WARNINGS)
        endif()
    endif()
endforeach()
if(MSVC)
    # C++ callers of the native runtime must allow traps to unwind through C linkage.
    foreach(runtime_archive IN ITEMS keel_rt_sys keel_rt)
        target_compile_options(${runtime_archive} INTERFACE "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endforeach()
else()
    foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)
        target_compile_options(${runtime_objects} PRIVATE -fexceptions)
    endforeach()
endif()
if(WIN32)
    set(_keel_rt_system_libraries ws2_32)
else()
    find_package(Threads REQUIRED)
    set(_keel_rt_system_libraries Threads::Threads ${CMAKE_DL_LIBS})
    target_link_libraries(keel_rt_sys_objects PRIVATE Threads::Threads)
    target_link_libraries(keel_rt_core_objects PRIVATE Threads::Threads)
    target_link_libraries(keel_rt_compact_objects PRIVATE Threads::Threads)
endif()
target_link_libraries(keel_rt_sys PUBLIC ${_keel_rt_system_libraries})
target_link_libraries(keel_rt PUBLIC ${_keel_rt_system_libraries})

add_library(keel_rt_obs_stub STATIC src/runtime/rt_obs_stub.c)
target_include_directories(keel_rt_obs_stub PUBLIC include)
set_target_properties(keel_rt_obs_stub PROPERTIES POSITION_INDEPENDENT_CODE ON)
keel_enable_warnings(keel_rt_obs_stub)
if(UNIX)
    target_compile_options(keel_rt_obs_stub PRIVATE
        -Os -ffunction-sections -fdata-sections -fvisibility=hidden)
endif()

# 1. common: Source, Span, DiagEngine, Arena
add_library(keel_common STATIC src/common/diag.cpp)
target_include_directories(keel_common PUBLIC include)
keel_enable_warnings(keel_common)

if(KEEL_LEGACY_STAGE0)
    # 2. frontend: Token, Lexer+ASI, AST, LL(1)+Pratt Parser
    add_library(keel_frontend STATIC
        src/frontend/lexer.cpp
        src/frontend/parser.cpp
        src/frontend/formatter.cpp
    )
    target_link_libraries(keel_frontend PUBLIC keel_common)
    keel_enable_warnings(keel_frontend)

    # 2.5 comptime: 4-stage annotation pipeline & bounded comptime evaluator
    add_library(keel_comptime STATIC src/comptime/eval.cpp)
    target_link_libraries(keel_comptime PUBLIC keel_frontend)
    keel_enable_warnings(keel_comptime)

    # 3. sema: TypePool, SymbolTable, Generics Monomorphization & Type Checker
    add_library(keel_sema STATIC src/sema/checker.cpp src/sema/bmeta.cpp)
    target_link_libraries(keel_sema PUBLIC keel_frontend)
    keel_enable_warnings(keel_sema)

    add_library(keel_ir STATIC src/ir/lower.cpp)
    target_link_libraries(keel_ir PUBLIC keel_ir_analysis keel_sema)
    keel_enable_warnings(keel_ir)
endif()

# 4. ir: Typed Mid-level IR, LIFO defer/context lowering & error union widening
add_library(keel_ir_analysis STATIC src/ir/analysis.cpp)
target_link_libraries(keel_ir_analysis PUBLIC keel_common)
keel_enable_warnings(keel_ir_analysis)

# 5. codegen: LLVM 23 + Embedded LLD 23 Backend (ELF / Mach-O / COFF / Wasm)
add_library(keel_codegen STATIC
    src/codegen/llvm_backend.cpp
    src/codegen/llvm_stackless.cpp
    src/codegen/debug_decode.cpp
    src/driver/host_codegen.cpp
)
target_link_libraries(keel_codegen PUBLIC keel_ir_analysis)
target_link_libraries(keel_codegen PRIVATE keel_rt keel_build)
target_include_directories(keel_codegen SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND ${LLVM_DEFINITIONS})
target_compile_definitions(keel_codegen PRIVATE
    ${LLVM_DEFINITIONS_LIST}
    KEEL_HAS_LLD_WASM=1
    KEEL_LLVM_TOOLS_DIR="${LLVM_TOOLS_BINARY_DIR}"
    KEEL_RT_LIB_PATH="$<TARGET_FILE:keel_rt>"
    KEEL_RT_COMPACT_LIB_PATH="$<TARGET_FILE:keel_rt_compact>"
    KEEL_CRYPTO_RT_LIB_PATH="$<TARGET_FILE:keel_crypto_rt>"
)

if(APPLE)
    target_compile_definitions(keel_codegen PRIVATE
        KEEL_MACOS_PROGRAM_MIN_VERSION="${_keel_macos_program_min_version}"
    )
    set(_keel_macos_sdk "${CMAKE_OSX_SYSROOT}")
    if(NOT _keel_macos_sdk)
        execute_process(
            COMMAND xcrun --show-sdk-path
            OUTPUT_VARIABLE _keel_macos_sdk
            OUTPUT_STRIP_TRAILING_WHITESPACE
            ERROR_QUIET
        )
    endif()
    if(_keel_macos_sdk)
        target_compile_definitions(keel_codegen PRIVATE KEEL_MACOS_SDK_PATH="${_keel_macos_sdk}")
    endif()
endif()

# Select host platform LLD driver library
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
                "LLVM target components linked into static keel_codegen")
        endif()
        set(_keel_llvm_components
            core ${KEEL_LLVM_TARGETS} support target targetparser mc object bitwriter
            lto demangle option debuginfodwarf binaryformat remarks passes symbolize
        )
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
target_link_libraries(keel_codegen PRIVATE ${_keel_llvm_toolchain_libs})

set(_keel_bridge_libs ${_keel_llvm_toolchain_libs})
if(NOT _keel_lld_is_shared AND (NOT KEEL_LINK_LLVM_DYLIB OR WIN32))
    llvm_map_components_to_libnames(_keel_bridge_components
        asmparser bitreader bitwriter ${LLVM_TARGETS_TO_BUILD})
    list(REMOVE_ITEM _keel_bridge_components ${_keel_bridge_libs})
    list(APPEND _keel_bridge_libs ${_keel_bridge_components})
endif()

# Embed the one-shot executable in the archive so consumers can isolate fatal
# LLVM/LLD exits with no separately deployed worker.
set(_keel_bridge_worker_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm-bridge-worker/$<CONFIG>")
add_executable(keel_llvm_bridge_worker EXCLUDE_FROM_ALL native/llvm_bridge/llvm_bridge.cpp)
set_target_properties(keel_llvm_bridge_worker PROPERTIES
    OUTPUT_NAME keel-llvm-bridge-worker RUNTIME_OUTPUT_DIRECTORY "${_keel_bridge_worker_dir}")
target_include_directories(keel_llvm_bridge_worker SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
target_compile_definitions(keel_llvm_bridge_worker PRIVATE ${LLVM_DEFINITIONS_LIST} KEEL_LLVM_BRIDGE_WORKER_MAIN)
target_link_libraries(keel_llvm_bridge_worker PRIVATE ${_keel_bridge_libs})
keel_enable_warnings(keel_llvm_bridge_worker)

set(_keel_bridge_embed_script "${CMAKE_CURRENT_BINARY_DIR}/embed-llvm-bridge-worker.py")
file(CONFIGURE OUTPUT "${_keel_bridge_embed_script}" CONTENT [=[
from binascii import hexlify
from pathlib import Path
from sys import argv

worker = Path(argv[1])
size = worker.stat().st_size
with worker.open("rb") as source, Path(argv[2]).open("wb") as output:
    # Fixed-width rows keep each string initializer within C compiler limits.
    output.write(b"#include <stddef.h>\nstatic const char image[][2049] = {\n")
    for row in iter(lambda: source.read(2048), b""):
        output.write(b"    (\n")
        for offset in range(0, len(row), 128):
            escaped = hexlify(row[offset:offset + 128], b":").replace(b":", b"\\x")
            output.write(b'        "\\x' + escaped + b'"\n')
        output.write(b"    ),\n")
    output.write(f"""\
}};
void keel_llvm_bridge_write_worker_image(void *output, void (*write)(void *, const char *, size_t))
{{
    size_t remaining = {size};
    for (size_t row = 0; remaining != 0; ++row) {{
        const size_t count = remaining < 2048 ? remaining : 2048;
        write(output, image[row], count);
        remaining -= count;
    }}
}}
""".encode())
]=] @ONLY)
set(_keel_bridge_worker_image "${_keel_bridge_worker_dir}/worker_image.c")
add_custom_command(OUTPUT "${_keel_bridge_worker_image}"
    COMMAND "${Python3_EXECUTABLE}" "${_keel_bridge_embed_script}"
        "$<TARGET_FILE:keel_llvm_bridge_worker>" "${_keel_bridge_worker_image}"
    DEPENDS keel_llvm_bridge_worker "${_keel_bridge_embed_script}"
    VERBATIM)

add_library(keel_llvm_bridge STATIC native/llvm_bridge/llvm_bridge.cpp "${_keel_bridge_worker_image}")
target_include_directories(keel_llvm_bridge PUBLIC native/llvm_bridge)
target_include_directories(keel_llvm_bridge SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
target_compile_definitions(keel_llvm_bridge PRIVATE ${LLVM_DEFINITIONS_LIST})
target_link_libraries(keel_llvm_bridge PRIVATE ${_keel_bridge_libs})
keel_enable_warnings(keel_llvm_bridge)

if(MSVC)
    target_compile_definitions(keel_codegen PRIVATE KEEL_WIN_CRT_DEBUG=$<CONFIG:Debug>)
endif()

if(UNIX AND NOT APPLE)
    target_link_options(keel_codegen INTERFACE -Wl,--as-needed)
    if("dl" IN_LIST CMAKE_DL_LIBS)
        target_compile_definitions(keel_codegen PRIVATE KEEL_LINK_LIBDL)
    endif()
endif()
add_dependencies(keel_codegen keel_rt keel_rt_compact keel_crypto_rt)
add_dependencies(keel_codegen keel_rt_wasm)
keel_enable_warnings(keel_codegen)

# 5.5 build: Manifest (keel.mod / keel.work), fingerprint & Step DAG
add_library(keel_build STATIC src/build/manifest.cpp src/build/step_dag.cpp src/build/options.cpp
    src/build/bmeta_bin.cpp)
target_include_directories(keel_build PUBLIC include)
target_link_libraries(keel_build PUBLIC keel_common)
if(KEEL_LEGACY_STAGE0)
    target_link_libraries(keel_sema PRIVATE keel_build)
endif()
keel_enable_warnings(keel_build)

# 6. driver: CLI pipeline orchestration (check / build / run / fmt / init)
add_library(keel_obs STATIC
    src/obs/agent_stream.cpp
    src/obs/obs_client.cpp
    src/obs/mtls_transport.cpp
    src/obs/obsd_server.cpp
)
target_include_directories(keel_obs PUBLIC include)
if(WIN32)
    target_link_libraries(keel_obs PRIVATE ws2_32)
else()
    target_link_libraries(keel_obs PRIVATE Threads::Threads ${CMAKE_DL_LIBS})
endif()
keel_enable_warnings(keel_obs)
if(UNIX)
    add_executable(keel-obsd src/obs/obsd_main.cpp)
    target_link_libraries(keel-obsd PRIVATE keel_obs ${CMAKE_DL_LIBS})
    keel_enable_warnings(keel-obsd)
    install(TARGETS keel-obsd RUNTIME DESTINATION bin)
endif()
set(_keel_host_driver_sources
    src/driver/driver.cpp
    src/driver/stage1_bridge.cpp
    src/driver/host_process.cpp
    src/driver/native_build.cpp
    src/driver/obs_tool.cpp
    src/driver/governance_tool.cpp
)
add_library(keel_host_driver STATIC ${_keel_host_driver_sources})
target_compile_definitions(keel_host_driver PRIVATE KEEL_HOST_ONLY=1)
target_link_libraries(keel_host_driver PUBLIC keel_codegen keel_build PRIVATE keel_obs)

if(KEEL_LEGACY_STAGE0)
    add_library(keel_driver STATIC ${_keel_host_driver_sources} src/driver/loader.cpp)
    target_link_libraries(keel_driver PUBLIC keel_codegen keel_build keel_ir keel_comptime PRIVATE keel_obs)
endif()

foreach(target IN ITEMS keel_host_driver keel_driver)
    if(TARGET ${target})
        if(APPLE)
            target_compile_definitions(${target} PRIVATE
                KEEL_MACOS_PROGRAM_MIN_VERSION="${_keel_macos_program_min_version}")
        endif()
        keel_enable_warnings(${target})
    endif()
endforeach()

function(keel_apply_rpath target)
    if(_keel_rpaths AND UNIX)
        set_target_properties(${target} PROPERTIES
            BUILD_RPATH "${_keel_rpaths}"
            INSTALL_RPATH "${_keel_rpaths}"
        )
    endif()
endfunction()

keel_apply_rpath(keel_llvm_bridge_worker)

endif()

# Stage-1 compiler bootstrap
file(GLOB_RECURSE _keel_stage1_sources CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/stage1/*.keel")
list(FILTER _keel_stage1_sources EXCLUDE REGEX "/stage1/tests/")
file(GLOB_RECURSE _keel_std_sources CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/std/*.keel")
# A removed source drops out of DEPENDS, so track changes to the list itself.
set(_keel_std_source_manifest "${CMAKE_CURRENT_BINARY_DIR}/keel_std_sources.txt")
list(JOIN _keel_std_sources "\n" _keel_std_source_list)
file(CONFIGURE OUTPUT "${_keel_std_source_manifest}" CONTENT "@_keel_std_source_list@\n" @ONLY)
set(_keel_bootstrap_source_deps ${_keel_stage1_sources} ${_keel_std_sources} "${_keel_std_source_manifest}")
set(_keel_backend_rsp "${CMAKE_CURRENT_BINARY_DIR}/keel_backend_libs.rsp")
set(_keel_prebuilt_backend_inputs "")
if(KEEL_BOOTSTRAP_BACKEND_RSP)
    if(NOT KEELC_BOOTSTRAP OR NOT EXISTS "${KEEL_BOOTSTRAP_BACKEND_RSP}"
       OR IS_DIRECTORY "${KEEL_BOOTSTRAP_BACKEND_RSP}")
        message(FATAL_ERROR "KEEL_BOOTSTRAP_BACKEND_RSP requires KEELC_BOOTSTRAP and an existing response file")
    endif()
    set(_keel_backend_rsp "${KEEL_BOOTSTRAP_BACKEND_RSP}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_backend_rsp}")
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
set(_keel_bootstrap_exclude_from_all "")
set(_keel_stage1_bootstrap_env
    "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}")
set(_keel_seed_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-seed-bin")
set(_keel_seed_exe "${_keel_seed_dir}/keelc-seed${CMAKE_EXECUTABLE_SUFFIX}")

if(KEELC_BOOTSTRAP)
    if(NOT EXISTS "${KEELC_BOOTSTRAP}")
        message(FATAL_ERROR "KEELC_BOOTSTRAP does not point to an existing file: ${KEELC_BOOTSTRAP}")
    endif()
    set(_keel_bootstrap_exclude_from_all EXCLUDE_FROM_ALL)
    set(_keel_stage1_bootstrap_command "${KEELC_BOOTSTRAP}")
    if(KEELC_BOOTSTRAP MATCHES "\\.py$")
        list(PREPEND _keel_stage1_bootstrap_command "${Python3_EXECUTABLE}")
    endif()
    set(_keel_stage1_bootstrap_dep "${KEELC_BOOTSTRAP}")
    # The C++ seed adds keel_backend_libs.rsp automatically when it sees the
    # self-hosted backend entry points. A prebuilt Stage-1 compiler needs the
    # explicit equivalent so its output links the host driver symbols.
    set(_keel_stage1_bootstrap_flags --self-link)
    message(STATUS "Bootstrapping Stage-1 with prebuilt keelc: ${KEELC_BOOTSTRAP}")
elseif(KEEL_BOOTSTRAP_FROM_SEED)
    if(NOT EXISTS "${KEEL_BOOTSTRAP_SEED}")
        message(FATAL_ERROR "KEEL_BOOTSTRAP_SEED does not point to an existing file: ${KEEL_BOOTSTRAP_SEED}")
    endif()
    set(_keel_bootstrap_exclude_from_all EXCLUDE_FROM_ALL)
    set(_keel_stage1_bootstrap_command "${_keel_seed_exe}")
    set(_keel_stage1_bootstrap_dep "${_keel_seed_exe}")
    set(_keel_stage1_bootstrap_flags --self-link)
    message(STATUS "Bootstrapping Stage-1 from KIR seed: ${KEEL_BOOTSTRAP_SEED}")
else()
    set(_keel_stage1_bootstrap_command "$<TARGET_FILE:keelc-bootstrap>")
    set(_keel_stage1_bootstrap_dep keelc-bootstrap)
    set(_keel_stage1_bootstrap_flags "")
endif()

if(KEEL_LEGACY_STAGE0 AND NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    add_executable(keelc-bootstrap ${_keel_bootstrap_exclude_from_all} src/main.cpp)
    target_link_libraries(keelc-bootstrap PRIVATE keel_driver)
    keel_enable_warnings(keelc-bootstrap)
    keel_apply_rpath(keelc-bootstrap)
endif()

set(_keel_stage1_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-bin")
set(_keel_stage1_exe "${_keel_stage1_dir}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_public_exe "${CMAKE_CURRENT_BINARY_DIR}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_stage1_alias "${CMAKE_CURRENT_BINARY_DIR}/keelc-stage1${CMAKE_EXECUTABLE_SUFFIX}")

if(NOT KEEL_BOOTSTRAP_BACKEND_RSP)
    add_executable(keelc-seed-boot bootstrap/boot_from_kir.c)
    target_link_libraries(keelc-seed-boot PRIVATE keel_host_driver)
    keel_enable_warnings(keelc-seed-boot)
    keel_apply_rpath(keelc-seed-boot)

    add_custom_command(
        OUTPUT "${_keel_backend_rsp}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_BINARY_DIR}" "${CMAKE_CXX_COMPILER}"
        DEPENDS keelc-seed-boot scripts/gen_backend_rsp.py
        VERBATIM
        COMMENT "Extracting linker inputs from keelc-seed-boot"
    )
endif()

if(KEEL_BOOTSTRAP_FROM_SEED)
    # The frozen pre-BC-04 seed cannot parse explicit conversions. Build one
    # private compiler from a compatibility copy, then compile the real sources
    # with its current parser. Never downgrade conversions in the source tree.
    file(STRINGS "${KEEL_BOOTSTRAP_SEED}" _keel_seed_numeric_parser
        REGEX "^FN parse_numeric_conversion ")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${KEEL_BOOTSTRAP_SEED}")
    if(NOT _keel_seed_numeric_parser)
        set(_keel_bc04_compat_root "${CMAKE_CURRENT_BINARY_DIR}/bc04-bootstrap")
        foreach(_source IN LISTS _keel_stage1_sources)
            file(RELATIVE_PATH _relative "${CMAKE_CURRENT_SOURCE_DIR}" "${_source}")
            if(NOT _relative STREQUAL "stage1/state.keel")
                configure_file("${_source}" "${_keel_bc04_compat_root}/${_relative}" COPYONLY)
            endif()
        endforeach()
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
            "${CMAKE_CURRENT_SOURCE_DIR}/stage1/state.keel")
        file(READ "${CMAKE_CURRENT_SOURCE_DIR}/stage1/state.keel" _keel_compat_state)
        string(REGEX REPLACE "([A-Za-z_][A-Za-z_0-9]*)\\.bitcast\\[(u64|i64)\\]\\(\\)"
            "(\\1 as \\2)" _keel_compat_state "${_keel_compat_state}")
        string(REPLACE ").bitcast[i64]()" ") as i64"
            _keel_compat_state "${_keel_compat_state}")
        set(_keel_compat_state_file "${_keel_bc04_compat_root}/stage1/state.keel")
        set(_keel_previous_compat_state "")
        if(EXISTS "${_keel_compat_state_file}")
            file(READ "${_keel_compat_state_file}" _keel_previous_compat_state)
        endif()
        if(NOT _keel_compat_state STREQUAL _keel_previous_compat_state)
            file(WRITE "${_keel_compat_state_file}" "${_keel_compat_state}")
        endif()
        set(_keel_bc04_compat_exe "${_keel_bc04_compat_root}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
        add_custom_command(
            OUTPUT "${_keel_bc04_compat_exe}"
            COMMAND "${CMAKE_COMMAND}" -E rm -rf "${_keel_bc04_compat_root}/std"
            COMMAND "${CMAKE_COMMAND}" -E copy_directory
                    "${CMAKE_CURRENT_SOURCE_DIR}/std" "${_keel_bc04_compat_root}/std"
            COMMAND ${_keel_stage1_bootstrap_env} "${_keel_seed_exe}"
                    build "${_keel_bc04_compat_root}/stage1/keelc_s1.keel"
                    -o "${_keel_bc04_compat_exe}" --self-link
                    "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            DEPENDS ${_keel_bootstrap_source_deps} "${_keel_compat_state_file}"
                    "${_keel_seed_exe}" "${_keel_backend_rsp}"
            VERBATIM
            COMMENT "Bridging the pre-BC-04 seed to explicit numeric conversions"
        )
        set(_keel_stage1_bootstrap_command "${_keel_bc04_compat_exe}")
        set(_keel_stage1_bootstrap_dep "${_keel_bc04_compat_exe}")
    endif()
    add_custom_command(
        OUTPUT "${_keel_seed_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_seed_dir}"
        COMMAND "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}"
                "$<TARGET_FILE:keelc-seed-boot>"
                "${KEEL_BOOTSTRAP_SEED}"
                "${_keel_seed_exe}"
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        DEPENDS keelc-seed-boot "${KEEL_BOOTSTRAP_SEED}" "${_keel_backend_rsp}"
        VERBATIM
        COMMENT "Materializing Stage-1 seed compiler from bootstrap/stage1_seed.kir"
    )
    set(_keel_stage1_bootstrap_message "Bootstrapping the self-hosted keelc from Stage-1 KIR seed")
else()
    set(_keel_stage1_bootstrap_message "Bootstrapping the self-hosted keelc")
endif()
add_custom_command(
    OUTPUT "${_keel_stage1_exe}"
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
    COMMAND ${_keel_stage1_bootstrap_env} ${_keel_stage1_bootstrap_command}
            build "stage1/keelc_s1.keel"
            -o "${_keel_stage1_exe}"
            ${_keel_stage1_bootstrap_flags}
            # Keep Debug bootstrap builds at -O0 and optimize all other configurations.
            "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_bootstrap_source_deps} ${_keel_stage1_bootstrap_dep} "${_keel_backend_rsp}"
            ${_keel_prebuilt_backend_inputs}
    VERBATIM
    COMMENT "${_keel_stage1_bootstrap_message}"
)
# Keep the tracked output in a subdirectory so the Ninja phony target can
# share the public executable's basename. Recreate either public copy on demand.
if(UNIX)
    add_custom_target(keelc ALL
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/publish_compiler_aliases.py"
                "${_keel_stage1_exe}" "${_keel_public_exe}" "${_keel_stage1_alias}"
        BYPRODUCTS "${_keel_stage1_alias}"
        DEPENDS "${_keel_stage1_exe}"
        VERBATIM
    )
else()
    add_custom_target(keelc ALL
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_stage1_exe}" "${_keel_public_exe}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_stage1_exe}" "${_keel_stage1_alias}"
        BYPRODUCTS "${_keel_stage1_alias}"
        DEPENDS "${_keel_stage1_exe}"
        VERBATIM
    )
endif()
install(PROGRAMS "${_keel_stage1_exe}" DESTINATION bin)

# The prebuilt compiler and response file provide the inputs for the same
# Stage-1 rules above without configuring the native toolchain.
if(KEEL_BOOTSTRAP_BACKEND_RSP)
    return()
endif()

install(FILES "$<TARGET_FILE:keel_rt>" DESTINATION lib RENAME libkeel_rt.a)
install(FILES "$<TARGET_FILE:keel_crypto_rt>" DESTINATION lib RENAME libkeel_crypto_rt.a)
install(FILES "$<TARGET_FILE:keel_rt_compact>" DESTINATION lib RENAME libkeel_rt_compact.a)
install(FILES "$<TARGET_FILE:keel_rt_obs_stub>" DESTINATION lib RENAME libkeel_rt_obs_stub.a)
if(_keel_wasm_archives)
    install(FILES ${_keel_wasm_archives} DESTINATION lib)
endif()
install(DIRECTORY std/ DESTINATION std)
install(DIRECTORY include/keel/runtime DESTINATION include/keel)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir")
    install(DIRECTORY bootstrap/ DESTINATION bootstrap)
endif()

# Tests
enable_testing()
if(TARGET keel_llvm_bridge)
    add_executable(keelc_llvm_bridge_abi_tests tests/test_llvm_bridge_abi.c)
    set_target_properties(keelc_llvm_bridge_abi_tests PROPERTIES C_STANDARD 99 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
    target_link_libraries(keelc_llvm_bridge_abi_tests PRIVATE keel_llvm_bridge)
    keel_enable_warnings(keelc_llvm_bridge_abi_tests)
    keel_apply_rpath(keelc_llvm_bridge_abi_tests)
    set(_keel_llvm_bridge_test_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm bridge ABI outputs")
    file(MAKE_DIRECTORY "${_keel_llvm_bridge_test_dir}")
    if("WebAssembly" IN_LIST LLVM_TARGETS_TO_BUILD)
        target_compile_definitions(keelc_llvm_bridge_abi_tests PRIVATE KEEL_LLVM_BRIDGE_TEST_WASM)
        set(_keel_bridge_wasm64_ir "${_keel_llvm_bridge_test_dir}/wasm64 input.ll")
        set(_keel_bridge_wasm64_bitcode "${_keel_llvm_bridge_test_dir}/wasm64 input.bc")
        file(GENERATE OUTPUT "${_keel_bridge_wasm64_ir}" CONTENT
            "target datalayout = \"e-m:e-p:64:64-p10:8:8-p20:8:8-i64:64-i128:128-n32:64-S128-ni:1:10:20\"\ntarget triple = \"wasm64-unknown-unknown\"\ndefine i32 @main() { ret i32 0 }\n")
        # LLVM SDKs can provide the assembler libraries without shipping llvm-as.
        set(_keel_bridge_fixture_source "${CMAKE_CURRENT_BINARY_DIR}/llvm_bridge_fixture.cpp")
        file(GENERATE OUTPUT "${_keel_bridge_fixture_source}" CONTENT [=[
#include <llvm/AsmParser/Parser.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/ToolOutputFile.h>

int main(int argc, char** argv) {
    if (argc != 3) return 2;
    llvm::LLVMContext context;
    llvm::SMDiagnostic diagnostic;
    auto module = llvm::parseAssemblyFile(argv[1], diagnostic, context);
    if (!module) {
        diagnostic.print(argv[0], llvm::errs());
        return 1;
    }
    if (llvm::verifyModule(*module, &llvm::errs())) return 1;
    std::error_code error;
    llvm::ToolOutputFile output(argv[2], error, llvm::sys::fs::OF_None);
    if (error) {
        llvm::errs() << error.message() << '\n';
        return 1;
    }
    llvm::WriteBitcodeToFile(*module, output.os());
    output.os().close();
    if (output.os().has_error()) {
        llvm::errs() << output.os().error().message() << '\n';
        output.os().clear_error();
        return 1;
    }
    output.keep();
    return 0;
}
]=])
        add_executable(keel_llvm_bridge_fixture "${_keel_bridge_fixture_source}")
        target_include_directories(keel_llvm_bridge_fixture SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
        target_compile_definitions(keel_llvm_bridge_fixture PRIVATE ${LLVM_DEFINITIONS_LIST})
        if(_keel_lld_is_shared)
            target_link_libraries(keel_llvm_bridge_fixture PRIVATE ${_keel_llvm_link_libs})
        elseif(KEEL_LINK_LLVM_DYLIB AND NOT WIN32)
            target_link_libraries(keel_llvm_bridge_fixture PRIVATE ${keel_llvm_libs})
        else()
            llvm_map_components_to_libnames(_keel_bridge_fixture_libs asmparser bitwriter)
            target_link_libraries(keel_llvm_bridge_fixture PRIVATE ${_keel_bridge_fixture_libs})
        endif()
        keel_enable_warnings(keel_llvm_bridge_fixture)
        keel_apply_rpath(keel_llvm_bridge_fixture)
        add_custom_command(OUTPUT "${_keel_bridge_wasm64_bitcode}"
            COMMAND keel_llvm_bridge_fixture "${_keel_bridge_wasm64_ir}" "${_keel_bridge_wasm64_bitcode}"
            DEPENDS keel_llvm_bridge_fixture "${_keel_bridge_wasm64_ir}"
            VERBATIM)
        add_custom_target(keel_llvm_bridge_test_bitcode DEPENDS "${_keel_bridge_wasm64_bitcode}")
        add_dependencies(keelc_llvm_bridge_abi_tests keel_llvm_bridge_test_bitcode)
    endif()
    if("X86" IN_LIST LLVM_TARGETS_TO_BUILD)
        target_compile_definitions(keelc_llvm_bridge_abi_tests PRIVATE KEEL_LLVM_BRIDGE_TEST_X86)
    endif()
    add_test(NAME keelc_llvm_bridge_abi_tests
        COMMAND keelc_llvm_bridge_abi_tests "${_keel_llvm_bridge_test_dir}"
            "${_keel_bridge_wasm64_bitcode}" ${_keel_macos_sdk})
endif()

set(_keel_bootstrap_dependency_test
    "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_bootstrap_dependencies.py"
    --source-dir "${CMAKE_CURRENT_SOURCE_DIR}"
    --cmake "${CMAKE_COMMAND}"
    --generator "${CMAKE_GENERATOR}"
    "--build-type=${CMAKE_BUILD_TYPE}"
    "--c-compiler=${CMAKE_C_COMPILER}"
    "--cxx-compiler=${CMAKE_CXX_COMPILER}"
    "--llvm-dir=${LLVM_DIR}"
    "--lld-dir=${LLD_DIR}"
)
add_test(NAME keelc_bootstrap_dependencies
    COMMAND ${_keel_bootstrap_dependency_test}
            "--osx-architectures=${CMAKE_OSX_ARCHITECTURES}"
            --prebuilt-keelc "${_keel_public_exe}" --prebuilt-backend-rsp "${_keel_backend_rsp}")
set_tests_properties(keelc_bootstrap_dependencies PROPERTIES TIMEOUT 1800)
if(KEEL_ENABLE_SLOW_BOOTSTRAP_TEST)
    add_test(NAME keelc_bootstrap_dependencies_full
        COMMAND ${_keel_bootstrap_dependency_test}
                "--osx-architectures=${CMAKE_OSX_ARCHITECTURES}" --full-cold-bootstrap)
    set_tests_properties(keelc_bootstrap_dependencies_full PROPERTIES LABELS "slow;bootstrap" TIMEOUT 1800)
endif()
set(_keel_audit_nm_arg "")
if(WIN32)
    find_program(KEEL_AUDIT_NM NAMES llvm-nm
        HINTS "${LLVM_TOOLS_BINARY_DIR}" "C:/Program Files/LLVM/bin")
    if(KEEL_AUDIT_NM)
        set(_keel_audit_nm_arg --nm "${KEEL_AUDIT_NM}")
    endif()
endif()
add_test(NAME keelc_stage2_no_stage0
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/verify_stage2_no_stage0.py"
            ${_keel_audit_nm_arg} --rsp "${_keel_backend_rsp}"
            --build-dir "${CMAKE_CURRENT_BINARY_DIR}" "${_keel_public_exe}")
add_test(NAME keelc_emit_analysis_tests
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_emit_analysis.py"
            "${_keel_public_exe}")
add_test(NAME keelc_analysis_worker
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_analysis_worker.py"
            "${_keel_public_exe}")
add_test(NAME keelc_stage1_check_snapshot
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_check_snapshot.py"
            "${_keel_public_exe}")
add_test(NAME keelc_stage1_golden_sentinels
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_golden_sentinels.py"
            "${_keel_public_exe}")
set_tests_properties(keelc_stage1_golden_sentinels PROPERTIES TIMEOUT 600)

add_test(NAME keelc_std_crypto_ed25519 COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/std_crypto_ed25519.keel")

add_test(NAME keelc_issue071_err_tree COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/main.keel")
add_test(NAME keelc_issue071_err_tree_sanitize COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/main.keel" --sanitize=mem)

add_test(NAME keelc_issue071_err_propagation COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/propagation.keel" --sanitize=mem)
add_test(NAME keelc_issue071_err_guard_fault COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/guard_fault.keel")
add_test(NAME keelc_issue071_err_guard_fault_sanitize COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/071_err_tree/guard_fault.keel" --sanitize=mem)

add_test(NAME keelc_bc05_builtins_fmt COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc05_builtins_fmt_test.keel")
set_tests_properties(keelc_bc05_builtins_fmt PROPERTIES TIMEOUT 120)

add_test(NAME keelc_bc04_numeric COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc04_numeric_test.keel")
set_tests_properties(keelc_bc04_numeric PROPERTIES TIMEOUT 120)

add_test(NAME keelc_bc04_migration COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_migrate_bc04_as.py"
    --compiler "${_keel_public_exe}")
set_tests_properties(keelc_bc04_migration PROPERTIES TIMEOUT 150
    ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")

# Generated fixtures keep the BC-04 rejection contract beside its CTest entry.
# Check the diagnostic as well as the exit code so unrelated failures cannot pass.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" [=[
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
    for name, body, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".keel")
        declarations = body.startswith("fn ")
        source.write_text("package bc04.reject\n" + (body if declarations else "fn bad() { " + body + " }") + "\n")
        result = subprocess.run([sys.argv[1], "check", str(source)], text=True, capture_output=True)
        output = result.stdout + result.stderr
        assert result.returncode == 1 and "E0202" in output and diagnostic in output, (name, result.returncode, output)
    source = pathlib.Path(directory) / "target_width.keel"
    source.write_text("fn byte(n: usize) {} fn bad() { byte(4294967296) }\n")
    result = subprocess.run([sys.argv[1], "check", str(source), "--target=wasm32-unknown-unknown"], text=True, capture_output=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "out of range for usize" in output, output
]=])
add_test(NAME keelc_bc04_numeric_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" "${_keel_public_exe}")
set_tests_properties(keelc_bc04_numeric_rejections PROPERTIES TIMEOUT 120)

# Exercise String arguments across the instruction-selector fallback boundary,
# then check the public compiler and two default-O0 self-hosted generations.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" [=[
import json
import os
import pathlib
import subprocess
import sys
import tempfile

compiler = pathlib.Path(sys.argv[1]).resolve()
root = pathlib.Path(sys.argv[2]).resolve()
environment = {**os.environ, "KEEL_BACKEND_RSP": sys.argv[3], "KEEL_CGU_COUNT": "2"}
message = "integer literal is out of range for u8"


def run(*args, timeout=60):
    return subprocess.run(args, cwd=root, env=environment, text=True,
                          capture_output=True, timeout=timeout)


def check_diagnostic(executable, source):
    for mode in ("--format=json", "--emit-sema-json"):
        result = run(executable, "check", source, mode)
        assert result.returncode == 1, (executable, mode, result.stdout, result.stderr)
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
    environment["KEEL_CACHE_DIR"] = str(work / "cache")
    # The String metadata straddles the register/stack boundary. The checked
    # u128 multiplication forces LLVM's O0 GlobalISel to fall back on Darwin.
    abi = work / "string_abi.keel"
    abi.write_text('''fn diagnostic(st: i64, pos: i64, ty: i64, negative: bool,
    code: String, message: String, value: u128) {
    let scaled = value * 10
    if scaled == 20 { println(code ++ ": " ++ message) }
}
fn main() {
    diagnostic(0, 0, 9, false, "E0202", "integer literal is out of range for u8", 2)
}
''')
    for optimization in (0, 2, 3):
        executable = work / ("string_abi" + compiler.suffix)
        result = run(compiler, "build", abi, "-o", executable, f"--opt={optimization}")
        assert result.returncode == 0, (result.stdout, result.stderr)
        result = run(executable)
        assert result.returncode == 0 and result.stdout == "E0202: " + message + "\n", (
            optimization, result.stdout, result.stderr)

    source = work / "overflow.keel"
    source.write_text("package scalar_diagnostics\nfn byte(n: u8) {}\nfn bad() { byte(256) }\n")
    check_diagnostic(compiler, source)
    for generation in (2, 3):
        executable = work / (f"keelc-stage{generation}" + compiler.suffix)
        result = run(compiler, "build", root / "stage1/keelc_s1.keel", "-o", executable,
                     "--self-link", "--opt=0", timeout=600)
        assert result.returncode == 0, (generation, result.stdout, result.stderr)
        compiler = executable
        check_diagnostic(compiler, source)
]=])
add_test(NAME keelc_scalar_diagnostics COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" "${_keel_public_exe}"
    "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_backend_rsp}")
# Each self-hosted build also runs parallel codegen. Reserve both gate slots
# and bound its inner workers so native-build tests cannot oversubscribe it.
set_tests_properties(keelc_scalar_diagnostics PROPERTIES
    PROCESSORS 2 PRIORITY 10 TIMEOUT 1500)

add_test(NAME keelc_bc04_provenance COMMAND "${_keel_public_exe}" test
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc04_provenance_test.keel")
set_tests_properties(keelc_bc04_provenance PROPERTIES TIMEOUT 120)

file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" [=[
import pathlib
import re
import subprocess
import sys
import tempfile

cases = [
    ("cast_unsafe", "fn bad(p: *u8) { let x = p.ptr_cast[*u32]() }", "E0223", "requires an unsafe block"),
    ("builtin_cast_unsafe", "fn bad(p: *u8) { let x = builtin.ptr_cast[*u32](p) }", "E0223", "requires an unsafe block"),
    ("from_addr_unsafe", "fn bad(a: usize) { let x = ptr.from_addr[*u8](a) }", "E0223", "requires an unsafe block"),
    ("read_unsafe", "fn bad(p: *u8) -> u8 { return *p }", "E0223", "dereference requires an unsafe block"),
    ("write_unsafe", "fn bad(p: *mut u8) { *p = 1 }", "E0223", "dereference requires an unsafe block"),
    ("write_readonly", "fn bad(p: *u8) { unsafe { *p = 1 } }", "E0203", "read-only raw pointer"),
    ("bitcast_pointer_source", "fn bad(p: *u8) { let x = unsafe { p.bitcast[usize]() } }", "E0202", "integer source and target"),
    ("bitcast_pointer_target", "fn bad(a: usize) { let x = unsafe { a.bitcast[*u8]() } }", "E0202", "integer source and target"),
    ("bitcast_pointers", "fn bad(p: *u8) { let x = unsafe { p.bitcast[*u32]() } }", "E0202", "integer source and target"),
    ("cast_integer_source", "fn bad(a: usize) { let x = unsafe { a.ptr_cast[*u8]() } }", "E0202", "raw pointer source and target"),
    ("cast_integer_target", "fn bad(p: *u8) { let x = unsafe { p.ptr_cast[usize]() } }", "E0202", "raw pointer source and target"),
    ("cast_missing_target", "fn bad(p: *u8) { let x = unsafe { p.ptr_cast() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_target", "fn bad(p: *u8) { let x = unsafe { p.ptr_cast[*u8, *u32]() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_source", "fn bad(p: *u8) { let x = unsafe { p.ptr_cast[*u8](p) } }", "E0202", "one source value"),
    ("addr_integer", "fn bad(a: usize) { let x = a.addr() }", "E0202", "raw pointer source"),
    ("addr_target", "fn bad(p: *u8) { let x = p.addr[usize]() }", "E0202", "no target types"),
    ("addr_extra_source", "fn bad(p: *u8) { let x = p.addr(p) }", "E0202", "one source value"),
    ("from_addr_signed", "fn bad(a: isize) { let x = unsafe { ptr.from_addr[*u8](a) } }", "E0202", "usize"),
    ("from_addr_float", "fn bad(a: f64) { let x = unsafe { ptr.from_addr[*u8](a) } }", "E0202", "usize"),
    ("from_addr_pointer", "fn bad(p: *u8) { let x = unsafe { ptr.from_addr[*u8](p) } }", "E0202", "usize"),
    ("from_addr_integer_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr[usize](a) } }", "E0202", "raw pointer target"),
    ("from_addr_missing_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr(a) } }", "E0202", "one raw pointer target type"),
    ("from_addr_missing_source", "fn bad() { let x = unsafe { ptr.from_addr[*u8]() } }", "E0202", "one source value"),
]
with tempfile.TemporaryDirectory(prefix="keel-bc04-provenance-") as directory:
    for name, body, code, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".keel")
        source.write_text("package bc04.provenance.reject\n" + body + "\n")
        result = subprocess.run([sys.argv[1], "check", str(source)], text=True, capture_output=True)
        output = result.stdout + result.stderr
        assert result.returncode == 1 and code in output and diagnostic in output, (name, result.returncode, output)
    source = pathlib.Path(directory) / "lowering.keel"
    source.write_text("""
@export @no_suspend @no_alloc
fn pointer_address(p: *u8) -> usize { return addr(p) }
@export @no_suspend @no_alloc
fn pointer_from_address(a: usize) -> *mut u8 { return unsafe { ptr.from_addr[*mut u8](a) } }
@export @no_suspend @no_alloc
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
add_test(NAME keelc_bc04_provenance_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" "${_keel_public_exe}")
set_tests_properties(keelc_bc04_provenance_rejections PROPERTIES TIMEOUT 120)

option(KEEL_NATIVE_SANITIZER_TESTS "Verify generated error guards and runtime with ASan/UBSan/LSan" OFF)
if(KEEL_NATIVE_SANITIZER_TESTS)
    if(NOT UNIX OR NOT CMAKE_C_COMPILER_ID MATCHES "Clang")
        message(FATAL_ERROR "KEEL_NATIVE_SANITIZER_TESTS requires a Unix Clang toolchain with LeakSanitizer")
    endif()
    find_program(KEEL_SANITIZER_CLANG NAMES clang HINTS "${LLVM_TOOLS_BINARY_DIR}" REQUIRED)
    # This archive replaces keel_rt only in sanitizer tests. Keep the compiler's
    # runtime uninstrumented: its embedded linker does not link sanitizer runtimes.
    add_library(keel_rt_native_sanitizers STATIC)
    foreach(objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(keel_rt_native_sanitizers PRIVATE ${sources})
    endforeach()
    target_include_directories(keel_rt_native_sanitizers PUBLIC include)
    target_compile_options(keel_rt_native_sanitizers PUBLIC
        -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -fexceptions)
    target_link_options(keel_rt_native_sanitizers INTERFACE -fsanitize=address,undefined)
    target_link_libraries(keel_rt_native_sanitizers PUBLIC ${_keel_rt_system_libraries})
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
    add_executable(keelc_runtime_native_sanitizers "${_keel_runtime_probe_source}")
    target_link_libraries(keelc_runtime_native_sanitizers PRIVATE keel_rt_native_sanitizers)
    add_test(NAME keelc_runtime_native_sanitizers COMMAND keelc_runtime_native_sanitizers)
    set_tests_properties(keelc_runtime_native_sanitizers PROPERTIES ENVIRONMENT
        "ASAN_OPTIONS=detect_leaks=1:halt_on_error=1;UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1;LSAN_OPTIONS=exitcode=23")
    add_test(NAME keelc_issue071_err_guard_fault_native_sanitizers
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_err_guard_native_sanitizers.py"
            "${_keel_public_exe}" "${KEEL_SANITIZER_CLANG}" "$<TARGET_FILE:keel_rt_native_sanitizers>")
endif()

find_program(KEEL_NODE_EXECUTABLE NAMES node nodejs)
if(KEEL_NODE_EXECUTABLE)
    execute_process(COMMAND "${KEEL_NODE_EXECUTABLE}" -e
        "require('node:test'); if (typeof Response !== 'function') process.exit(1)"
        RESULT_VARIABLE _keel_node_test_support ERROR_QUIET)
    if(_keel_node_test_support STREQUAL "0")
        add_test(NAME keelc_wasm_loader_node_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_loader.mjs")
        if(KEEL_HAS_RUNTIME_wasm32)
            add_test(NAME keelc_wasm_trace_recorder_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_trace_recorder.mjs")
            set_tests_properties(keelc_wasm_trace_recorder_tests PROPERTIES
                ENVIRONMENT "CLANG=${KEEL_WASM_CLANG}")
        endif()
        set(_keel_wasm_test_compilers "${_keel_public_exe}")
        if(KEEL_LEGACY_STAGE0 AND NOT KEELC_BOOTSTRAP AND NOT KEEL_BOOTSTRAP_FROM_SEED)
            list(PREPEND _keel_wasm_test_compilers "$<TARGET_FILE:keelc-bootstrap>")
        endif()
        function(keel_add_wasm_node_test name mode)
            add_test(NAME "${name}" COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_cli.mjs"
                "${mode}" ${_keel_wasm_test_compilers})
        endfunction()
        if(KEEL_HAS_RUNTIME_wasm32)
            keel_add_wasm_node_test(keelc_wasm32_node_tests wasm32-unknown-unknown)
            keel_add_wasm_node_test(keelc_wasm_layered_node_tests layered)
            add_test(NAME keelc_wasm_ai_split_e2e_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_ai_split_e2e.mjs" ${_keel_wasm_test_compilers})
            if(KEEL_HAS_RUNTIME_wasip2)
                keel_add_wasm_node_test(keelc_wasip2_node_tests wasm32-wasip2)
                set(_keel_wasm_tier2_args "${CMAKE_CURRENT_BINARY_DIR}")
                if(KEEL_LEGACY_STAGE0)
                    list(APPEND _keel_wasm_tier2_args "$<TARGET_FILE:keelc-bootstrap>")
                endif()
                add_test(NAME keelc_wasm_stdlib_tier2 COMMAND "${KEEL_NODE_EXECUTABLE}"
                    "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_stdlib_tier2.mjs"
                    ${_keel_wasm_tier2_args})
            endif()
        endif()
        if(KEEL_HAS_RUNTIME_wasm64)
            keel_add_wasm_node_test(keelc_wasm64_node_tests wasm64-unknown-unknown)
        endif()
    endif()
endif()

function(keel_add_migrated_l3_test suite)
    add_test(NAME keelc_${suite}_tests
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_${suite}.py"
                ${ARGN})
endfunction()

function(keel_check_l3_llvm_tool result executable)
    execute_process(COMMAND "${executable}" --version
        RESULT_VARIABLE status OUTPUT_VARIABLE version ERROR_QUIET TIMEOUT 10)
    string(REGEX MATCH "LLVM version ([0-9]+\\.[0-9]+\\.[0-9]+)" reported "${version}")
    set(expected "${LLVM_VERSION_MAJOR}.${LLVM_VERSION_MINOR}.${LLVM_VERSION_PATCH}")
    if(status STREQUAL "0" AND CMAKE_MATCH_1 STREQUAL expected)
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
            message(FATAL_ERROR "${variable} (${${variable}}) must be ${tool} from LLVM ${LLVM_PACKAGE_VERSION}.")
        endif()
        return()
    endif()

    set(directories "${LLVM_TOOLS_BINARY_DIR}")
    if(WIN32)
        list(APPEND directories "$ENV{ProgramFiles}/LLVM/bin")
    endif()
    cmake_path(CONVERT "$ENV{PATH}" TO_CMAKE_PATH_LIST path)
    list(APPEND directories ${path})
    list(REMOVE_DUPLICATES directories)
    foreach(directory IN LISTS directories)
        foreach(name IN ITEMS "${tool}" "${tool}-${LLVM_VERSION_MAJOR}")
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
if(NOT KEEL_L3_LLVM_OPT OR NOT KEEL_L3_LLVM_AS)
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
    keel_apply_rpath(keel_l3_llvm_probe)
    foreach(tool IN ITEMS KEEL_L3_LLVM_OPT KEEL_L3_LLVM_AS)
        if(NOT ${tool})
            set(${tool} "$<TARGET_FILE:keel_l3_llvm_probe>")
        endif()
    endforeach()
endif()
keel_add_migrated_l3_test(cgu_codegen "${_keel_public_exe}" "${_keel_backend_rsp}"
    --llvm-as "${KEEL_L3_LLVM_AS}")
keel_add_migrated_l3_test(debug_decode "${_keel_public_exe}" --backend-rsp "${_keel_backend_rsp}")
foreach(suite IN ITEMS dwarf_debug llvm_ir_contracts)
    keel_add_migrated_l3_test(${suite} "${_keel_public_exe}" --llvm-opt "${KEEL_L3_LLVM_OPT}")
endforeach()

foreach(suite IN ITEMS build_system doc_tool ephemeral_probe governance_cli lint_check llvm_perf
                       obs_agent_stream obs_manifest_gov runtime wasm_size_timings wasm_split)
    keel_add_migrated_l3_test(${suite} "${_keel_public_exe}")
endforeach()

foreach(suite IN ITEMS frontend global_cache pipeline)
    keel_add_migrated_l3_test(${suite})
    set_tests_properties(keelc_${suite}_tests PROPERTIES ENVIRONMENT "KEELC=${_keel_public_exe}")
endforeach()

add_library(keel_l3_ed25519_probe SHARED src/runtime/rt_ed25519.c)
target_include_directories(keel_l3_ed25519_probe PRIVATE include)
set_target_properties(keel_l3_ed25519_probe PROPERTIES WINDOWS_EXPORT_ALL_SYMBOLS ON)
keel_enable_warnings(keel_l3_ed25519_probe)

# The pinned migrations have standalone setup routines that compile their own
# probes. Keep their assertions and supply the artifacts built by this toolchain.
set(_keel_l3_native_runner "${CMAKE_CURRENT_BINARY_DIR}/run_l3_native_test.py")
file(GENERATE OUTPUT "${_keel_l3_native_runner}" CONTENT [=[
import ctypes
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest


def write_cursor_probe(source, output):
    # Match the original platform guards and clock in the C++ cursor suite.
    clock = "timespec ts{}; require(::clock_gettime(CLOCK_MONOTONIC, &ts) == 0, \"cannot read monotonic clock\");\n" \
            "return std::uint64_t(ts.tv_sec) * 1'000'000'000 + ts.tv_nsec;"
    dispatch_start = 'else if (s == "half_open") scenario_half_open();'
    dispatch_end = 'else { std::cerr << "unknown scenario: "'
    for anchor in (clock, dispatch_start, dispatch_end):
        if source.count(anchor) != 1:
            raise ValueError(f"Cursor probe needs an updated platform guard around {anchor!r}")
    source = source.replace(clock, "#ifdef _WIN32\n"
        "return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count();\n"
        "#else\n" + clock + "\n#endif")
    source = source.replace(dispatch_start, "#ifndef _WIN32\n" + dispatch_start)
    source = source.replace(dispatch_end, "#endif\n" + dispatch_end)
    Path(output).write_text(source, encoding="utf-8")


def run_ed25519(module, library):
    class Ed25519Tests(module["Ed25519Tests"]):
        @classmethod
        def setUpClass(cls):
            cls.native = ctypes.CDLL(library)
            byte_pointer = module["BytePointer"]
            size = ctypes.c_size_t
            signatures = {
                "public_key_from_seed": (None, [byte_pointer, byte_pointer]),
                "sign": (None, [byte_pointer, byte_pointer, byte_pointer, size]),
                "verify": (ctypes.c_bool, [byte_pointer, byte_pointer, byte_pointer, size]),
                "verify_parts": (ctypes.c_bool, [byte_pointer, byte_pointer, byte_pointer, size,
                                                byte_pointer, size]),
            }
            for name, (restype, argtypes) in signatures.items():
                function = getattr(cls.native, f"keel_ed25519_{name}")
                function.restype = restype
                function.argtypes = argtypes

    return unittest.defaultTestLoader.loadTestsFromTestCase(Ed25519Tests)


def run_cursor(module, probe, compiler, wrap_calloc):
    class ObsClientCursorTests(module["ObsClientCursorTests"]):
        @classmethod
        def setUpClass(cls):
            directory = TemporaryDirectory(prefix="keel-obs-cursor-")
            cls.addClassCleanup(directory.cleanup)
            cls.work = Path(directory.name).resolve()
            cls.probe = Path(probe)
            cls.compiler = compiler

    if wrap_calloc != "1":
        ObsClientCursorTests.test_04_missed_observation_slot = unittest.skip(
            "requires calloc interposition")(ObsClientCursorTests.test_04_missed_observation_slot)
    if sys.platform == "win32":
        for name in ("test_12_half_open_lease", "test_13_uds", "test_14_cli"):
            setattr(ObsClientCursorTests, name, unittest.skip("requires Unix domain sockets")(
                getattr(ObsClientCursorTests, name)))
    return unittest.defaultTestLoader.loadTestsFromTestCase(ObsClientCursorTests)


mode, script, *args = sys.argv[1:]
module = runpy.run_path(script)
if mode == "write_cursor_probe":
    write_cursor_probe(module["PROBE"], *args)
else:
    tests = run_ed25519(module, *args) if mode == "ed25519" else run_cursor(module, *args)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())
]=])
add_test(NAME keelc_ed25519_tests
    COMMAND "${Python3_EXECUTABLE}" "${_keel_l3_native_runner}" ed25519
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_ed25519.py"
            "$<TARGET_FILE:keel_l3_ed25519_probe>")

set(_keel_l3_cursor_script "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_obs_client_cursor.py")
set(_keel_l3_cursor_source "${CMAKE_CURRENT_BINARY_DIR}/l3_obs_cursor_probe.cpp")
add_custom_command(OUTPUT "${_keel_l3_cursor_source}"
    COMMAND "${Python3_EXECUTABLE}" "${_keel_l3_native_runner}" write_cursor_probe
            "${_keel_l3_cursor_script}" "${_keel_l3_cursor_source}"
    DEPENDS "${_keel_l3_native_runner}" "${_keel_l3_cursor_script}"
    VERBATIM)
add_executable(keel_l3_obs_cursor_probe "${_keel_l3_cursor_source}")
target_link_libraries(keel_l3_obs_cursor_probe PRIVATE keel_obs keel_rt keel_rt_obs_stub)
keel_enable_warnings(keel_l3_obs_cursor_probe)
set(_keel_l3_cursor_wrap_calloc 0)
if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    set(_keel_l3_cursor_wrap_calloc 1)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_compile_definitions(keel_l3_obs_cursor_probe PRIVATE KEEL_TEST_WRAP_CALLOC)
    target_link_options(keel_l3_obs_cursor_probe PRIVATE "LINKER:--wrap=calloc")
endif()
add_dependencies(keel_l3_obs_cursor_probe keelc)
add_test(NAME keelc_obs_client_cursor_tests
    COMMAND "${Python3_EXECUTABLE}" "${_keel_l3_native_runner}" obs_client_cursor
            "${_keel_l3_cursor_script}" "$<TARGET_FILE:keel_l3_obs_cursor_probe>"
            "${_keel_public_exe}" "${_keel_l3_cursor_wrap_calloc}")

if(TARGET keel-obsd)
    set(_keel_obsd_test_daemon "$<TARGET_FILE:keel-obsd>")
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
        --keelc "${_keel_public_exe}" --stub-library "$<TARGET_FILE:keel_rt_obs_stub>")
    if(APPLE)
        set_tests_properties(keelc_obsd_mtls_tests PROPERTIES ENVIRONMENT
            "KEEL_OBSD_TEST_APPEND_LIMIT=$<TARGET_FILE:keel_obsd_test_append_limit>;KEEL_OBSD_TEST_BINARY=$<TARGET_FILE:keel-obsd>")
    endif()
endif()

set(_keel_l3_tool_dispatch_args "${_keel_public_exe}")
set(_keel_l3_tooling_ffi_args "${_keel_public_exe}")
if(TARGET keelc-bootstrap)
    # The optional comparisons also need Stage-0 when Stage-1 uses the seed.
    set_target_properties(keelc-bootstrap PROPERTIES EXCLUDE_FROM_ALL FALSE)
    list(APPEND _keel_l3_tool_dispatch_args --stage0-compiler "$<TARGET_FILE:keelc-bootstrap>")
    list(APPEND _keel_l3_tooling_ffi_args --bootstrap "$<TARGET_FILE:keelc-bootstrap>")
    add_test(NAME keelc_bmeta_stage0_comparison
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_lint_check.py"
                "${_keel_public_exe}" "$<TARGET_FILE:keelc-bootstrap>" LintCheckMigrationTests.test_bmeta_body_cutoff)
    add_test(NAME keelc_cgu_codegen_stage0_tests
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_pipeline.py"
                Stage0CguCodegenTests)
    set_tests_properties(keelc_cgu_codegen_stage0_tests PROPERTIES ENVIRONMENT
        "KEELC=$<TARGET_FILE:keelc-bootstrap>;KEEL_STAGE0_LLVM_AS=${KEEL_L3_LLVM_AS}")
    add_test(NAME keelc_llvm_perf_stage0_tests
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_pipeline.py"
                Stage0LlvmPerfTests)
    set_tests_properties(keelc_llvm_perf_stage0_tests PROPERTIES ENVIRONMENT
        "KEELC=$<TARGET_FILE:keelc-bootstrap>;KEEL_STAGE0_LLVM_AS=${KEEL_L3_LLVM_AS};KEEL_STAGE0_PERF_COMPANION=${_keel_public_exe};KEEL_BACKEND_RSP=${_keel_backend_rsp}")
endif()
keel_add_migrated_l3_test(tool_dispatch ${_keel_l3_tool_dispatch_args})
set_tests_properties(keelc_tool_dispatch_tests PROPERTIES TIMEOUT 120)
keel_add_migrated_l3_test(tooling_ffi ${_keel_l3_tooling_ffi_args})

# A test-only entry point lets the migrated test supply a missing build path
# without moving archives that parallel compiler tests may be using.
set(_keel_l3_runtime_search_probe "${CMAKE_CURRENT_BINARY_DIR}/l3_runtime_search_probe.cpp")
file(GENERATE OUTPUT "${_keel_l3_runtime_search_probe}" CONTENT [=[
#include <filesystem>
#include <iostream>
#include <string>
#include <string_view>

namespace keel::codegen::detail {
std::string find_native_runtime_archive(const std::filesystem::path& executable_dir,
                                        const std::filesystem::path& override_path,
                                        const std::filesystem::path& built_path,
                                        std::string_view installed_name, bool main_runtime,
                                        std::string& error_out);
}

int main(int argc, char** argv) {
    if (argc != 6) return 2;
    std::string error;
    const auto archive = keel::codegen::detail::find_native_runtime_archive(
        argv[1], argv[2], argv[3], argv[4], std::string_view(argv[5]) == "1", error);
    if (archive.empty()) {
        std::cerr << error << '\n';
        return 1;
    }
    std::cout << archive << '\n';
    return 0;
}
]=])
add_executable(keel_l3_runtime_search_probe "${_keel_l3_runtime_search_probe}")
target_link_libraries(keel_l3_runtime_search_probe PRIVATE keel_codegen)
keel_enable_warnings(keel_l3_runtime_search_probe)
keel_apply_rpath(keel_l3_runtime_search_probe)
add_test(NAME keelc_native_runtime_search
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_native_runtime_search.py"
            "$<TARGET_FILE:keel_l3_runtime_search_probe>")

if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    keel_add_migrated_l3_test(relocated_crypto
        "${_keel_public_exe}" "${CMAKE_CURRENT_SOURCE_DIR}/std"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/std_crypto_ed25519.keel"
        "$<TARGET_FILE:keel_rt>" "$<TARGET_FILE:keel_crypto_rt>" "$<TARGET_FILE:keel_rt_compact>")
    add_test(NAME keelc_build_system_native COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_native_build.py" "${_keel_public_exe}")
endif()

add_executable(keelc_rt_wasm_json_tests tests/test_rt_wasm_json.c src/runtime/rt_wasm_json.c)
target_include_directories(keelc_rt_wasm_json_tests PRIVATE include)
keel_enable_warnings(keelc_rt_wasm_json_tests)
add_test(NAME keelc_rt_wasm_json_tests COMMAND keelc_rt_wasm_json_tests)

# MSVC enables the runtime headers' C11 atomics in its C11 mode.
set(_keel_runtime_test_c_standard 99)
if(MSVC)
    set(_keel_runtime_test_c_standard 11)
endif()

function(keel_add_runtime_test module)
    set(target keelc_rt_${module}_tests)
    add_executable(${target} tests/rt_c99/test_rt_${module}.c)
    set_target_properties(${target} PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
    target_link_libraries(${target} PRIVATE keel_rt)
    keel_enable_warnings(${target})
    add_test(NAME ${target} COMMAND ${target})
endfunction()

keel_add_runtime_test(carrier_sched)
if(NOT MSVC)
    target_compile_options(keelc_rt_carrier_sched_tests PRIVATE -fexceptions)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_libraries(keelc_rt_carrier_sched_tests PRIVATE m)
endif()
set_tests_properties(keelc_rt_carrier_sched_tests PROPERTIES TIMEOUT 90)
keel_add_runtime_test(sync)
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
} // namespace

int main() {
    test_task_scope_guard_native_unwind();
    return keel_test_rt_sync_c99_main();
}
]=] @ONLY)
target_sources(keelc_rt_sync_tests PRIVATE "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp")
target_compile_definitions(keelc_rt_sync_tests PRIVATE "$<$<COMPILE_LANGUAGE:C>:main=keel_test_rt_sync_c99_main>")
keel_add_runtime_test(io_fs)
keel_add_runtime_test(net_tls)
keel_add_runtime_test(http_tls)
keel_add_runtime_test(os_crypto)
keel_add_runtime_test(core_mem)
keel_add_runtime_test(mem_arena_obs)
keel_add_runtime_test(mem_gc_reclaim)
keel_add_runtime_test(debug)
keel_add_runtime_test(sql)
keel_add_runtime_test(collections)
keel_add_runtime_test(obs_stub)
target_link_libraries(keelc_rt_obs_stub_tests PRIVATE keel_rt_obs_stub)

if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/include/keel/codegen/llvm_mvs_alias.hpp")
    include(cmake/KeelRfc0013.cmake OPTIONAL)
endif()

add_executable(keelc_stackless_coro_tests tests/rt_c99/test_stackless_coro.c)
set_target_properties(keelc_stackless_coro_tests PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
target_link_libraries(keelc_stackless_coro_tests PRIVATE keel_rt keel_codegen)
keel_apply_rpath(keelc_stackless_coro_tests)
add_dependencies(keelc_stackless_coro_tests keelc)
keel_enable_warnings(keelc_stackless_coro_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
add_test(NAME keelc_stackless_coro_tests
         COMMAND keelc_stackless_coro_tests "${_keel_public_exe}"
                 "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/coro_stackless_demo.keel"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
set_tests_properties(keelc_stackless_coro_tests PROPERTIES TIMEOUT 180)

if(UNIX)
    # Keep generated test sources and their relative imports in the build tree.
    set(_keel_import_test_tmp "${CMAKE_CURRENT_BINARY_DIR}/import-test-tmp")
    file(MAKE_DIRECTORY "${_keel_import_test_tmp}")
    foreach(source_test IN ITEMS
            keelc_stage1_check_snapshot keelc_stackless_coro_tests
            keelc_wasm_ai_split_e2e_tests keelc_lint_check_tests)
        if(TEST ${source_test})
            set_property(TEST ${source_test} APPEND PROPERTY
                ENVIRONMENT "TMPDIR=${_keel_import_test_tmp}")
        endif()
    endforeach()
endif()
