cmake_minimum_required(VERSION 3.20)
project(keelc VERSION 0.2.0 LANGUAGES C CXX)

set(KEELC_BOOTSTRAP "" CACHE FILEPATH
    "Optional path to an existing keelc binary to bootstrap stage1 without building the C++ Stage-0 seed")
option(KEEL_BOOTSTRAP_FROM_SEED
    "Bootstrap Stage-1 from bootstrap/stage1_seed.kir via C-ABI backend without building the C++ Stage-0 frontend binary"
    ON)
option(KEEL_LEGACY_STAGE0 "Enable the legacy C++ source bootstrap and its compiler comparisons" OFF)
set(KEEL_BOOTSTRAP_SEED "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir" CACHE FILEPATH
    "Path to the Stage-1 KIR bootstrap seed used when KEEL_BOOTSTRAP_FROM_SEED is ON")

if(KEELC_BOOTSTRAP AND KEEL_BOOTSTRAP_FROM_SEED)
    message(FATAL_ERROR "Specify at most one of KEELC_BOOTSTRAP or KEEL_BOOTSTRAP_FROM_SEED=ON")
endif()

if(NOT KEEL_BOOTSTRAP_FROM_SEED AND NOT KEEL_LEGACY_STAGE0 AND NOT KEELC_BOOTSTRAP)
    message(FATAL_ERROR "Enable KEEL_BOOTSTRAP_FROM_SEED or set KEELC_BOOTSTRAP when KEEL_LEGACY_STAGE0 is OFF")
endif()

set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Cross-platform LLVM 23 & LLD 23 discovery (Linux x86_64 / macOS arm64 / Windows x86_64)
set(_keel_llvm_hints "")
set(_keel_lld_hints "")
if(DEFINED ENV{LLVM_ROOT} AND NOT "$ENV{LLVM_ROOT}" STREQUAL "")
    list(APPEND _keel_llvm_hints "$ENV{LLVM_ROOT}/lib/cmake/llvm")
    list(APPEND _keel_lld_hints  "$ENV{LLVM_ROOT}/lib/cmake/lld")
endif()
if(DEFINED ENV{LLD_ROOT} AND NOT "$ENV{LLD_ROOT}" STREQUAL "")
    list(APPEND _keel_lld_hints "$ENV{LLD_ROOT}/lib/cmake/lld")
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
find_package(LLD REQUIRED CONFIG HINTS ${_keel_lld_hints})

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

set(_keel_rt_core_sources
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
    list(APPEND _keel_rt_core_sources ${_keel_wasm_json_sources} ${_keel_wasm_loader_source})
endif()

add_library(keel_rt_core_objects OBJECT ${_keel_rt_core_sources})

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
set(_keel_rt_sys_sources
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
add_library(keel_rt_sys_objects OBJECT ${_keel_rt_sys_sources})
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
add_library(keel_rt_shared SHARED ${_keel_rt_core_sources} ${_keel_rt_sys_sources})
target_compile_definitions(keel_rt_shared PRIVATE KEEL_RT_SHARED=1)
set_target_properties(keel_rt_shared PROPERTIES
    INSTALL_NAME_DIR "@rpath"
    BUILD_WITH_INSTALL_NAME_DIR ON
    BUILD_WITH_INSTALL_RPATH ON
    WINDOWS_EXPORT_ALL_SYMBOLS ON
)
if(APPLE)
    target_link_options(keel_rt_shared PRIVATE "LINKER:-exported_symbol,_keel_*")
elseif(UNIX)
    set(_keel_rt_exports "${CMAKE_CURRENT_BINARY_DIR}/keel_rt_shared.map")
    file(GENERATE OUTPUT "${_keel_rt_exports}" CONTENT "{ global: keel_*; local: *; };\n")
    target_link_options(keel_rt_shared PRIVATE "LINKER:--version-script=${_keel_rt_exports}" "LINKER:-z,defs")
    set_property(TARGET keel_rt_shared APPEND PROPERTY LINK_DEPENDS "${_keel_rt_exports}")
endif()
add_library(keel_crypto_rt STATIC src/runtime/rt_ed25519.c)
keel_enable_warnings(keel_crypto_rt)
foreach(runtime_archive IN ITEMS keel_rt_core keel_rt_sys keel_rt keel_crypto_rt)
    target_include_directories(${runtime_archive} PUBLIC include)
endforeach()
foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects keel_crypto_rt keel_rt_shared)
    target_include_directories(${runtime_objects} PRIVATE include)
    set_target_properties(${runtime_objects} PROPERTIES POSITION_INDEPENDENT_CODE ON)
    if(MSVC)
        target_compile_options(${runtime_objects} PRIVATE /Gy)
    else()
        target_compile_options(${runtime_objects} PRIVATE -ffunction-sections -fdata-sections)
        if(NOT runtime_objects STREQUAL "keel_rt_shared")
            target_compile_options(${runtime_objects} PRIVATE -fvisibility=hidden)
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
            target_compile_definitions(${runtime_objects} PRIVATE _CRT_SECURE_NO_WARNINGS)
        endif()
    endif()
endforeach()
if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
    target_link_options(keel_rt_shared PRIVATE "-mmacosx-version-min=${_keel_macos_program_min_version}")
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
target_link_libraries(keel_rt_shared PRIVATE ${_keel_rt_system_libraries})
target_include_directories(keel_rt_shared PUBLIC include)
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
    KEEL_RT_SHARED_PATH="$<TARGET_FILE:keel_rt_shared>"
    KEEL_RT_SHARED_LINK_PATH="$<TARGET_LINKER_FILE:keel_rt_shared>"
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
    target_link_libraries(keel_codegen PRIVATE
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
        set(KEEL_LLVM_TARGETS "${LLVM_TARGETS_TO_BUILD}" CACHE STRING
            "LLVM target components linked into static keel_codegen")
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
        target_link_libraries(keel_codegen PRIVATE
            ${KEEL_LLD_DRIVER_STATIC}
            ${KEEL_LLD_WASM_STATIC}
            ${KEEL_LLD_COMMON_STATIC}
            ${keel_llvm_libs}
        )
    elseif(TARGET ${_keel_lld_driver_target} AND TARGET lldCommon AND TARGET lldWasm)
        target_link_libraries(keel_codegen PRIVATE
            ${_keel_lld_driver_target}
            lldWasm
            lldCommon
            ${keel_llvm_libs}
        )
    else()
        find_library(KEEL_LLD_DRIVER_FALLBACK NAMES ${_keel_lld_driver_static} ${_keel_lld_driver_target} PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_WASM_FALLBACK NAMES lldWasm PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_COMMON_FALLBACK NAMES liblldCommon.a lldCommon PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        target_link_libraries(keel_codegen PRIVATE
            ${KEEL_LLD_DRIVER_FALLBACK}
            ${KEEL_LLD_WASM_FALLBACK}
            ${KEEL_LLD_COMMON_FALLBACK}
            ${keel_llvm_libs}
        )
    endif()
endif()

if(MSVC)
    target_compile_definitions(keel_codegen PRIVATE KEEL_WIN_CRT_DEBUG=$<CONFIG:Debug>)
endif()

if(UNIX AND NOT APPLE)
    target_link_options(keel_codegen INTERFACE -Wl,--as-needed)
    if("dl" IN_LIST CMAKE_DL_LIBS)
        target_compile_definitions(keel_codegen PRIVATE KEEL_LINK_LIBDL)
    endif()
endif()
add_dependencies(keel_codegen keel_rt keel_rt_shared keel_rt_compact keel_crypto_rt)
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

# Private source bootstrap seed
find_package(Python3 REQUIRED COMPONENTS Interpreter)
file(GLOB_RECURSE _keel_stage1_sources CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/stage1/*.keel")
set(_keel_backend_rsp "${CMAKE_CURRENT_BINARY_DIR}/keel_backend_libs.rsp")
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

if(KEEL_LEGACY_STAGE0)
    add_executable(keelc-bootstrap ${_keel_bootstrap_exclude_from_all} src/main.cpp)
    target_link_libraries(keelc-bootstrap PRIVATE keel_driver)
    keel_enable_warnings(keelc-bootstrap)
    keel_apply_rpath(keelc-bootstrap)
endif()

add_executable(keelc-seed-boot bootstrap/boot_from_kir.c)
target_link_libraries(keelc-seed-boot PRIVATE keel_host_driver)
keel_enable_warnings(keelc-seed-boot)
keel_apply_rpath(keelc-seed-boot)

set(_keel_stage1_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-bin")
set(_keel_stage1_exe "${_keel_stage1_dir}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_public_exe "${CMAKE_CURRENT_BINARY_DIR}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_stage1_alias "${CMAKE_CURRENT_BINARY_DIR}/keelc-stage1${CMAKE_EXECUTABLE_SUFFIX}")

add_custom_command(
    OUTPUT "${_keel_backend_rsp}"
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
            "${CMAKE_CURRENT_BINARY_DIR}" "${CMAKE_CXX_COMPILER}"
    DEPENDS keelc-seed-boot scripts/gen_backend_rsp.py
    VERBATIM
    COMMENT "Extracting linker inputs from keelc-seed-boot"
)

if(KEEL_BOOTSTRAP_FROM_SEED)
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
    add_custom_command(
        OUTPUT "${_keel_stage1_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_bootstrap_command}"
                build "stage1/keelc_s1.keel"
                -o "${_keel_stage1_exe}"
                ${_keel_stage1_bootstrap_flags}
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS ${_keel_stage1_sources} "${_keel_seed_exe}" "${_keel_backend_rsp}"
        VERBATIM
        COMMENT "Bootstrapping the self-hosted keelc from Stage-1 KIR seed"
    )
else()
    add_custom_command(
        OUTPUT "${_keel_stage1_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_bootstrap_command}"
                build "stage1/keelc_s1.keel"
                -o "${_keel_stage1_exe}"
                ${_keel_stage1_bootstrap_flags}
                # Keep the bootstrap seed at -O0 in Debug builds, and optimize the
                # self-hosted compiler for Release/RelWithDebInfo (single- and
                # multi-config generators).
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS ${_keel_stage1_sources} ${_keel_stage1_bootstrap_dep} "${_keel_backend_rsp}"
        VERBATIM
        COMMENT "Bootstrapping the self-hosted keelc"
    )
endif()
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

install(TARGETS keel_rt_shared LIBRARY DESTINATION lib RUNTIME DESTINATION lib ARCHIVE DESTINATION lib)
install(FILES "$<TARGET_FILE:keel_rt>" DESTINATION lib RENAME libkeel_rt.a)
install(FILES "$<TARGET_FILE:keel_crypto_rt>" DESTINATION lib RENAME libkeel_crypto_rt.a)
install(FILES "$<TARGET_FILE:keel_rt_compact>" DESTINATION lib RENAME libkeel_rt_compact.a)
install(FILES "$<TARGET_FILE:keel_rt_obs_stub>" DESTINATION lib RENAME libkeel_rt_obs_stub.a)
if(_keel_wasm_archives)
    install(FILES ${_keel_wasm_archives} DESTINATION lib)
endif()
install(DIRECTORY std/ DESTINATION std
    PATTERN "keel-ui-resume*.mjs" EXCLUDE)
install(DIRECTORY x/ DESTINATION x)
install(DIRECTORY include/keel/runtime DESTINATION include/keel)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir")
    install(DIRECTORY bootstrap/ DESTINATION bootstrap)
endif()

# Tests
enable_testing()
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

option(KEEL_ENABLE_VIEW_BACKEND "Build the modular view backend, dev tools, and their tests" OFF)
option(KEEL_ENABLE_UI_SIM "Build the retained UI pipeline and headless simulator" OFF)
option(KEEL_ENABLE_GTK4_NATIVE "Link ui.host_gtk4 against the system GTK 4 and Pango" OFF)
if(KEEL_ENABLE_VIEW_BACKEND OR KEEL_ENABLE_UI_SIM)
    install(FILES
        std/wasm/loader/keel-ui-resume.mjs
        std/wasm/loader/keel-ui-resume.src.mjs
        DESTINATION std/wasm/loader)

    add_library(keel_kview_rt STATIC
        src/runtime/rt_kview_vm.c
        src/runtime/rt_view_sandbox.c
    )
    target_include_directories(keel_kview_rt PUBLIC include)
    target_link_libraries(keel_kview_rt PRIVATE keel_crypto_rt)
    set_target_properties(keel_kview_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)
    keel_enable_warnings(keel_kview_rt)
    install(FILES "$<TARGET_FILE:keel_kview_rt>" DESTINATION lib RENAME libkeel_kview_rt.a)

    add_test(NAME keelc_kview_runtime_link COMMAND "${_keel_public_exe}" run
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/kview_runtime_link.keel"
        "--link-lib=$<TARGET_FILE:keel_kview_rt>")

    add_library(keel_view_backend STATIC
        src/view_backend/view_hir.cpp
        src/view_backend/html_emitter.cpp
        src/view_backend/kview_wire.cpp
        src/view_backend/kview_verifier.cpp
    )
    target_include_directories(keel_view_backend PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/include")
    target_compile_features(keel_view_backend PUBLIC cxx_std_20)
    keel_enable_warnings(keel_view_backend)
endif()

if(KEEL_ENABLE_VIEW_BACKEND)
    add_library(keel_dev STATIC
        src/dev/redbox_stream.cpp
        src/dev/fast_refresh.cpp
        src/dev/dev_daemon.cpp
    )
    target_link_libraries(keel_dev PUBLIC keel_view_backend keel_obs PRIVATE keel_rt ${CMAKE_DL_LIBS})
    keel_enable_warnings(keel_dev)
    target_link_libraries(keel_host_driver PRIVATE keel_dev)
    target_compile_definitions(keel_host_driver PRIVATE KEEL_HAS_DEV_TOOLS=1)
    if(KEEL_LEGACY_STAGE0)
        target_link_libraries(keel_driver PRIVATE keel_dev)
        target_compile_definitions(keel_driver PRIVATE KEEL_HAS_DEV_TOOLS=1)
    endif()

    foreach(suite IN ITEMS dev_redbox_stream dev_fast_refresh dev_daemon)
        set(target keelc_${suite}_tests)
        add_executable(${target} tests/test_${suite}.cpp)
        target_link_libraries(${target} PRIVATE keel_dev)
        keel_enable_warnings(${target})
        add_test(NAME ${target} COMMAND ${target})
    endforeach()
    set_tests_properties(keelc_dev_daemon_tests PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")

    add_executable(keelc_view_wire_tests tests/test_view_wire.cpp)
    target_link_libraries(keelc_view_wire_tests PRIVATE keel_view_backend)
    keel_enable_warnings(keelc_view_wire_tests)
    add_test(NAME keelc_view_wire_tests COMMAND keelc_view_wire_tests)
    add_test(NAME keelc_stage1_ui_views
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_ui_views.py"
                "${_keel_public_exe}" "$<TARGET_FILE:keelc_view_wire_tests>"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance")

    add_executable(keel_stage1_state_snap_migration tests/test_stage1_state_snap_migration.cpp)
    target_link_libraries(keel_stage1_state_snap_migration PRIVATE keel_dev keel_rt ${CMAKE_DL_LIBS})
    keel_enable_warnings(keel_stage1_state_snap_migration)
    add_test(NAME keelc_stage1_state_snap
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stage1_state_snap.py"
                "${_keel_public_exe}" "$<TARGET_FILE:keel_stage1_state_snap_migration>")

    add_executable(keelc_view_ssr_html_tests tests/test_view_ssr_html.cpp)
    target_link_libraries(keelc_view_ssr_html_tests PRIVATE keel_view_backend)
    target_compile_definitions(keelc_view_ssr_html_tests PRIVATE $<$<CONFIG:Release>:KEEL_SSR_BENCHMARK>)
    keel_enable_warnings(keelc_view_ssr_html_tests)
    add_test(NAME keelc_view_ssr_html_tests COMMAND keelc_view_ssr_html_tests)

    add_executable(keelc_rt_kview_vm_tests tests/test_rt_kview_vm.cpp)
    target_link_libraries(keelc_rt_kview_vm_tests PRIVATE keel_kview_rt keel_view_backend)
    keel_enable_warnings(keelc_rt_kview_vm_tests)
    add_test(NAME keelc_rt_kview_vm_tests COMMAND keelc_rt_kview_vm_tests)

    add_executable(keelc_ed25519_sandbox_tests tests/test_ed25519_sandbox.cpp)
    target_link_libraries(keelc_ed25519_sandbox_tests PRIVATE keel_kview_rt)
    keel_enable_warnings(keelc_ed25519_sandbox_tests)
    add_test(NAME keelc_ed25519_sandbox_tests COMMAND keelc_ed25519_sandbox_tests)
endif()

add_executable(keelc_ed25519_tests tests/test_ed25519.cpp)
target_link_libraries(keelc_ed25519_tests PRIVATE keel_crypto_rt)
keel_enable_warnings(keelc_ed25519_tests)
add_test(NAME keelc_ed25519_tests COMMAND keelc_ed25519_tests)
add_test(NAME keelc_std_crypto_ed25519 COMMAND "${_keel_public_exe}" run
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/std_crypto_ed25519.keel")

if(KEEL_ENABLE_UI_SIM)
    add_library(keel_ui STATIC src/ui/layout_pipeline.cpp src/ui/sim_window.cpp)
    target_link_libraries(keel_ui PUBLIC keel_view_backend)
    keel_enable_warnings(keel_ui)

    add_library(keel_ui_host_gtk4 STATIC src/ui_host/gtk4/gtk4_host.cpp)
    target_link_libraries(keel_ui_host_gtk4 PUBLIC keel_ui)
    keel_enable_warnings(keel_ui_host_gtk4)
    if(KEEL_ENABLE_GTK4_NATIVE)
        find_package(PkgConfig REQUIRED)
        pkg_check_modules(KEEL_GTK4 REQUIRED IMPORTED_TARGET gtk4)
        target_link_libraries(keel_ui_host_gtk4 PUBLIC PkgConfig::KEEL_GTK4)
        target_compile_definitions(keel_ui_host_gtk4 PUBLIC KEEL_HAVE_GTK4=1)
    endif()

    add_executable(keel_ui_sim src/ui/sim_main.cpp)
    target_link_libraries(keel_ui_sim PRIVATE keel_ui)
    keel_enable_warnings(keel_ui_sim)

    add_executable(keel_ui_sim_pipeline_tests tests/test_ui_sim_pipeline.cpp)
    target_link_libraries(keel_ui_sim_pipeline_tests PRIVATE keel_ui)
    keel_enable_warnings(keel_ui_sim_pipeline_tests)
    add_test(NAME keel_ui_sim_pipeline_tests COMMAND keel_ui_sim_pipeline_tests)

    add_executable(keel_ui_host_gtk4_tests tests/test_ui_host_gtk4.cpp)
    target_link_libraries(keel_ui_host_gtk4_tests PRIVATE keel_ui_host_gtk4)
    keel_enable_warnings(keel_ui_host_gtk4_tests)
    add_test(NAME keel_ui_host_gtk4_tests COMMAND keel_ui_host_gtk4_tests)

    if(APPLE)
        enable_language(OBJCXX)
        add_library(keel_ui_host_macos STATIC src/ui_host/macos/macos_host.mm)
        set_target_properties(keel_ui_host_macos PROPERTIES
            OBJCXX_STANDARD 20 OBJCXX_STANDARD_REQUIRED ON OBJCXX_EXTENSIONS OFF)
        target_compile_options(keel_ui_host_macos PRIVATE -fobjc-arc)
        target_link_libraries(keel_ui_host_macos PUBLIC keel_ui
            PRIVATE "-framework Cocoa" "-framework QuartzCore" "-framework CoreText")
        keel_enable_warnings(keel_ui_host_macos)

        add_executable(keel_ui_host_macos_tests tests/test_ui_host_macos.mm)
        set_target_properties(keel_ui_host_macos_tests PROPERTIES
            OBJCXX_STANDARD 20 OBJCXX_STANDARD_REQUIRED ON OBJCXX_EXTENSIONS OFF)
        target_compile_options(keel_ui_host_macos_tests PRIVATE -fobjc-arc)
        target_link_libraries(keel_ui_host_macos_tests PRIVATE keel_ui_host_macos)
        keel_enable_warnings(keel_ui_host_macos_tests)
        add_test(NAME keel_ui_host_macos_tests COMMAND keel_ui_host_macos_tests)
    endif()

    add_library(keel_ui_host_win32 STATIC src/ui_host/win32/win32_host.cpp)
    target_link_libraries(keel_ui_host_win32 PUBLIC keel_ui)
    target_compile_features(keel_ui_host_win32 PUBLIC cxx_std_20)
    if(WIN32)
        target_link_libraries(keel_ui_host_win32 PRIVATE d2d1 dwrite dcomp dwmapi ole32)
    endif()
    keel_enable_warnings(keel_ui_host_win32)

    add_executable(keel_ui_host_win32_tests tests/test_ui_host_win32.cpp)
    target_link_libraries(keel_ui_host_win32_tests PRIVATE keel_ui_host_win32)
    keel_enable_warnings(keel_ui_host_win32_tests)
    add_test(NAME keel_ui_host_win32_tests COMMAND keel_ui_host_win32_tests)
endif()

find_program(KEEL_NODE_EXECUTABLE NAMES node nodejs)
if(KEEL_NODE_EXECUTABLE)
    execute_process(COMMAND "${KEEL_NODE_EXECUTABLE}" -e
        "require('node:test'); if (typeof Response !== 'function') process.exit(1)"
        RESULT_VARIABLE _keel_node_test_support ERROR_QUIET)
    if(_keel_node_test_support STREQUAL "0")
        add_test(NAME keelc_wasm_loader_node_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_loader.mjs")
        if(KEEL_ENABLE_VIEW_BACKEND)
            add_test(NAME keelc_wasm_ui_resume COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_ui_resume.mjs")
            set_tests_properties(keelc_wasm_ui_resume PROPERTIES
                ENVIRONMENT "KEEL_SSR_TEST_BINARY=$<TARGET_FILE:keelc_view_ssr_html_tests>")
        endif()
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

if(KEEL_LEGACY_STAGE0)
    add_executable(keelc_frontend_tests tests/test_frontend.cpp)
    target_link_libraries(keelc_frontend_tests PRIVATE keel_frontend keel_driver)
    target_compile_definitions(keelc_frontend_tests PRIVATE
        KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests"
    )
    add_dependencies(keelc_frontend_tests keelc keelc-bootstrap)
    keel_enable_warnings(keelc_frontend_tests)
    add_test(NAME keelc_frontend_tests COMMAND keelc_frontend_tests)

    add_executable(keelc_pipeline_tests tests/test_pipeline.cpp)
    target_link_libraries(keelc_pipeline_tests PRIVATE keel_driver)
    target_compile_definitions(keelc_pipeline_tests PRIVATE
        KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests"
        KEELC_EXAMPLE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/examples"
        KEEL_VERIFY_LLVM_IR=1
    )
    add_dependencies(keelc_pipeline_tests keelc keelc-bootstrap)
    keel_enable_warnings(keelc_pipeline_tests)
    keel_apply_rpath(keelc_pipeline_tests)
    add_test(NAME keelc_pipeline_tests COMMAND keelc_pipeline_tests)
endif()

add_executable(keelc_build_system_tests tests/test_build_system.cpp)
target_link_libraries(keelc_build_system_tests PRIVATE keel_build)
keel_enable_warnings(keelc_build_system_tests)
add_test(NAME keelc_build_system_tests COMMAND keelc_build_system_tests)
if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_test(NAME keelc_build_system_native COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_native_build.py" "${_keel_public_exe}")
endif()

add_executable(keelc_wasm_size_timings_tests tests/test_wasm_size_timings.cpp)
target_link_libraries(keelc_wasm_size_timings_tests PRIVATE keel_build)
keel_enable_warnings(keelc_wasm_size_timings_tests)
add_test(NAME keelc_wasm_size_timings_tests COMMAND keelc_wasm_size_timings_tests)

add_executable(keelc_governance_cli_tests tests/test_governance_cli.cpp)
target_link_libraries(keelc_governance_cli_tests PRIVATE keel_host_driver)
target_compile_definitions(keelc_governance_cli_tests PRIVATE KEEL_HOST_ONLY=1)
keel_enable_warnings(keelc_governance_cli_tests)
keel_apply_rpath(keelc_governance_cli_tests)
add_dependencies(keelc_governance_cli_tests keelc)
add_test(NAME keelc_governance_cli_tests COMMAND keelc_governance_cli_tests "${_keel_public_exe}")

add_executable(keelc_tool_dispatch_tests tests/test_tool_dispatch.cpp)
target_include_directories(keelc_tool_dispatch_tests PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src/driver")
add_dependencies(keelc_tool_dispatch_tests keelc)
keel_enable_warnings(keelc_tool_dispatch_tests)
add_test(NAME keelc_tool_dispatch_tests
    COMMAND keelc_tool_dispatch_tests "${_keel_public_exe}")
set_tests_properties(keelc_tool_dispatch_tests PROPERTIES TIMEOUT 120)
if(KEEL_LEGACY_STAGE0)
    add_dependencies(keelc_tool_dispatch_tests keelc-bootstrap)
    add_test(NAME keelc_tool_dispatch_stage0_tests
        COMMAND keelc_tool_dispatch_tests --stage0 "$<TARGET_FILE:keelc-bootstrap>")
    set_tests_properties(keelc_tool_dispatch_stage0_tests PROPERTIES TIMEOUT 120)
endif()

foreach(suite IN ITEMS wasm_split obs_manifest_gov ephemeral_probe obs_client_cursor)
    set(target keelc_${suite}_tests)
    add_executable(${target} tests/test_${suite}.cpp)
    keel_enable_warnings(${target})
endforeach()
target_link_libraries(keelc_wasm_split_tests PRIVATE keel_build)
target_link_libraries(keelc_obs_manifest_gov_tests PRIVATE keel_host_driver)
target_compile_definitions(keelc_obs_manifest_gov_tests PRIVATE KEEL_HOST_ONLY=1)
keel_apply_rpath(keelc_obs_manifest_gov_tests)
add_dependencies(keelc_obs_manifest_gov_tests keelc)
target_link_libraries(keelc_ephemeral_probe_tests PRIVATE keel_build)
add_dependencies(keelc_ephemeral_probe_tests keelc)
target_link_libraries(keelc_obs_client_cursor_tests PRIVATE keel_obs keel_rt keel_rt_obs_stub)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_compile_definitions(keelc_obs_client_cursor_tests PRIVATE KEEL_TEST_WRAP_CALLOC)
    target_link_options(keelc_obs_client_cursor_tests PRIVATE "LINKER:--wrap=calloc")
endif()
add_dependencies(keelc_obs_client_cursor_tests keelc)
add_test(NAME keelc_wasm_split_tests COMMAND keelc_wasm_split_tests)
add_test(NAME keelc_obs_manifest_gov_tests COMMAND keelc_obs_manifest_gov_tests "${_keel_public_exe}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/coro_stackless_demo.keel")
add_test(NAME keelc_ephemeral_probe_tests COMMAND keelc_ephemeral_probe_tests
    "${CMAKE_CURRENT_BINARY_DIR}/ephemeral-probe-tests" "${_keel_public_exe}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/rfc6_p1_sensitive_anchors.keel")
add_test(NAME keelc_obs_client_cursor_tests COMMAND keelc_obs_client_cursor_tests "${_keel_public_exe}")

add_executable(keelc_obs_agent_stream_tests tests/test_obs_agent_stream.cpp)
target_link_libraries(keelc_obs_agent_stream_tests PRIVATE keel_obs)
keel_enable_warnings(keelc_obs_agent_stream_tests)
add_test(NAME keelc_obs_agent_stream_tests COMMAND keelc_obs_agent_stream_tests)

if(UNIX)
    add_executable(keelc_obsd_mtls_tests tests/test_obsd_mtls.cpp)
    target_link_libraries(keelc_obsd_mtls_tests PRIVATE keel_obs keel_rt_obs_stub Threads::Threads)
    keel_enable_warnings(keelc_obsd_mtls_tests)
    add_test(NAME keelc_obsd_mtls_tests COMMAND keelc_obsd_mtls_tests)
endif()

add_executable(keelc_runtime_tests tests/test_runtime.cpp)
target_link_libraries(keelc_runtime_tests PRIVATE keel_rt)
keel_enable_warnings(keelc_runtime_tests)
add_test(NAME keelc_runtime_tests COMMAND keelc_runtime_tests)

add_executable(keelc_rt_wasm_json_tests tests/test_rt_wasm_json.c src/runtime/rt_wasm_json.c)
target_include_directories(keelc_rt_wasm_json_tests PRIVATE include)
keel_enable_warnings(keelc_rt_wasm_json_tests)
add_test(NAME keelc_rt_wasm_json_tests COMMAND keelc_rt_wasm_json_tests)

function(keel_add_runtime_test module)
    set(target keelc_rt_${module}_tests)
    add_executable(${target} tests/test_rt_${module}.cpp)
    target_link_libraries(${target} PRIVATE keel_rt)
    keel_enable_warnings(${target})
    add_test(NAME ${target} COMMAND ${target})
endfunction()

keel_add_runtime_test(carrier_sched)
set_tests_properties(keelc_rt_carrier_sched_tests PROPERTIES TIMEOUT 90)
keel_add_runtime_test(sync)
keel_add_runtime_test(io_fs)
keel_add_runtime_test(net_tls)
keel_add_runtime_test(http_tls)
keel_add_runtime_test(os_crypto)
keel_add_runtime_test(core_mem)
keel_add_runtime_test(debug)
keel_add_runtime_test(sql)
keel_add_runtime_test(collections)
keel_add_runtime_test(obs_stub)
target_link_libraries(keelc_rt_obs_stub_tests PRIVATE keel_rt_obs_stub)

add_executable(keelc_tooling_ffi_tests tests/test_tooling_ffi.cpp)
target_link_libraries(keelc_tooling_ffi_tests PRIVATE keel_host_driver)
target_include_directories(keelc_tooling_ffi_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(keelc_tooling_ffi_tests PRIVATE
    KEEL_VERIFY_LLVM_IR=1
    KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures")
target_link_libraries(keelc_tooling_ffi_tests PRIVATE ${CMAKE_DL_LIBS})
add_dependencies(keelc_tooling_ffi_tests keelc)
keel_enable_warnings(keelc_tooling_ffi_tests)
keel_apply_rpath(keelc_tooling_ffi_tests)
# The driver uses fixed names for temporary run artifacts.
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/tooling-ffi-tests")
add_test(NAME keelc_tooling_ffi_tests COMMAND keelc_tooling_ffi_tests "${_keel_public_exe}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/tooling-ffi-tests")

add_executable(keelc_doc_tool_tests tests/test_doc_tool.cpp)
target_link_libraries(keelc_doc_tool_tests PRIVATE keel_host_driver)
target_compile_definitions(keelc_doc_tool_tests PRIVATE KEEL_HOST_ONLY=1)
target_include_directories(keelc_doc_tool_tests PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src/driver")
target_compile_definitions(keelc_doc_tool_tests PRIVATE
    KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures"
)
add_dependencies(keelc_doc_tool_tests keelc)
keel_enable_warnings(keelc_doc_tool_tests)
keel_apply_rpath(keelc_doc_tool_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/doc-tool-tests")
add_test(NAME keelc_doc_tool_tests
         COMMAND keelc_doc_tool_tests "${_keel_public_exe}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/doc-tool-tests")

add_executable(keelc_lint_check_tests tests/test_lint_check.cpp)
target_link_libraries(keelc_lint_check_tests PRIVATE keel_host_driver)
target_compile_definitions(keelc_lint_check_tests PRIVATE KEEL_HOST_ONLY=1)
add_dependencies(keelc_lint_check_tests keelc)
keel_enable_warnings(keelc_lint_check_tests)
keel_apply_rpath(keelc_lint_check_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/lint-check-tests")
add_test(NAME keelc_lint_check_tests COMMAND keelc_lint_check_tests "${_keel_public_exe}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/lint-check-tests")
if(KEEL_LEGACY_STAGE0)
    add_dependencies(keelc_lint_check_tests keelc-bootstrap)
    add_test(NAME keelc_bmeta_stage0_comparison
        COMMAND keelc_lint_check_tests "${_keel_public_exe}" "$<TARGET_FILE:keelc-bootstrap>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/lint-check-tests")
endif()

add_executable(keelc_ui_fmt_lint_tests tests/test_ui_fmt_lint.cpp)
target_link_libraries(keelc_ui_fmt_lint_tests PRIVATE keel_host_driver)
target_compile_definitions(keelc_ui_fmt_lint_tests PRIVATE KEEL_HOST_ONLY=1)
add_dependencies(keelc_ui_fmt_lint_tests keelc)
keel_enable_warnings(keelc_ui_fmt_lint_tests)
keel_apply_rpath(keelc_ui_fmt_lint_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/ui-fmt-lint-tests")
add_test(NAME keelc_ui_fmt_lint_tests COMMAND keelc_ui_fmt_lint_tests "${_keel_public_exe}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/ui-fmt-lint-tests")

add_executable(keelc_cgu_codegen_tests tests/test_cgu_codegen.cpp)
target_link_libraries(keelc_cgu_codegen_tests PRIVATE keel_codegen)
target_include_directories(keelc_cgu_codegen_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(keelc_cgu_codegen_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_cgu_codegen_tests)
keel_apply_rpath(keelc_cgu_codegen_tests)
add_test(NAME keelc_cgu_codegen_tests COMMAND keelc_cgu_codegen_tests)

add_executable(keelc_debug_fast_link_tests tests/test_debug_fast_link.cpp)
target_link_libraries(keelc_debug_fast_link_tests PRIVATE keel_codegen)
target_include_directories(keelc_debug_fast_link_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
keel_enable_warnings(keelc_debug_fast_link_tests)
keel_apply_rpath(keelc_debug_fast_link_tests)
add_dependencies(keelc_debug_fast_link_tests keelc)
set(_keel_debug_fast_link_args
    "${_keel_public_exe}" "${CMAKE_C_COMPILER}" "$<IF:$<BOOL:${MSVC}>,msvc,unix>"
    "${CMAKE_CURRENT_SOURCE_DIR}/include" "$<TARGET_FILE:keel_rt>"
    "${LLVM_TOOLS_BINARY_DIR}" "${CMAKE_CURRENT_BINARY_DIR}")
add_test(NAME keelc_debug_fast_link_tests COMMAND keelc_debug_fast_link_tests ${_keel_debug_fast_link_args})
add_test(NAME keelc_debug_fast_link_shared_dispatch COMMAND keelc_debug_fast_link_tests
    ${_keel_debug_fast_link_args} shared-dispatch)
set_tests_properties(keelc_debug_fast_link_tests keelc_debug_fast_link_shared_dispatch PROPERTIES TIMEOUT 180)

add_executable(keelc_global_cache_tests tests/test_global_cache.cpp)
target_link_libraries(keelc_global_cache_tests PRIVATE keel_codegen)
keel_enable_warnings(keelc_global_cache_tests)
keel_apply_rpath(keelc_global_cache_tests)
add_test(NAME keelc_global_cache_tests COMMAND keelc_global_cache_tests)

add_executable(keelc_dwarf_debug_tests tests/test_dwarf_debug.cpp)
target_link_libraries(keelc_dwarf_debug_tests PRIVATE keel_codegen)
target_compile_definitions(keelc_dwarf_debug_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_dwarf_debug_tests)
keel_apply_rpath(keelc_dwarf_debug_tests)
add_test(NAME keelc_dwarf_debug_tests COMMAND keelc_dwarf_debug_tests)

add_executable(keelc_debug_decode_tests tests/test_debug_decode.cpp)
target_link_libraries(keelc_debug_decode_tests PRIVATE keel_codegen)
target_include_directories(keelc_debug_decode_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
keel_enable_warnings(keelc_debug_decode_tests)
keel_apply_rpath(keelc_debug_decode_tests)
add_test(NAME keelc_debug_decode_tests COMMAND keelc_debug_decode_tests)

add_executable(keelc_llvm_perf_tests tests/test_llvm_perf.cpp)
target_link_libraries(keelc_llvm_perf_tests PRIVATE keel_codegen)
target_include_directories(keelc_llvm_perf_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(keelc_llvm_perf_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_llvm_perf_tests)
keel_apply_rpath(keelc_llvm_perf_tests)
add_test(NAME keelc_llvm_perf_tests COMMAND keelc_llvm_perf_tests)

if(KEEL_LEGACY_STAGE0)
    foreach(suite IN ITEMS tooling_ffi cgu_codegen llvm_perf)
        set(target keelc_${suite}_stage0_tests)
        add_executable(${target} tests/test_${suite}.cpp)
        target_link_libraries(${target} PRIVATE keel_driver)
        target_include_directories(${target} SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
        target_compile_definitions(${target} PRIVATE KEEL_TEST_LEGACY_STAGE0=1 KEEL_VERIFY_LLVM_IR=1)
        keel_enable_warnings(${target})
        keel_apply_rpath(${target})
    endforeach()
    target_compile_definitions(keelc_tooling_ffi_stage0_tests PRIVATE
        KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures")
    target_link_libraries(keelc_tooling_ffi_stage0_tests PRIVATE ${CMAKE_DL_LIBS})
    add_dependencies(keelc_tooling_ffi_stage0_tests keelc keelc-bootstrap)
    add_test(NAME keelc_tooling_ffi_stage0_tests COMMAND keelc_tooling_ffi_stage0_tests "${_keel_public_exe}"
        WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/tooling-ffi-tests")
    add_test(NAME keelc_cgu_codegen_stage0_tests COMMAND keelc_cgu_codegen_stage0_tests)
    add_test(NAME keelc_llvm_perf_stage0_tests COMMAND keelc_llvm_perf_stage0_tests)
endif()

add_executable(keelc_stackless_coro_tests tests/test_stackless_coro.cpp)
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
