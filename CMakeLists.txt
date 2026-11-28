cmake_minimum_required(VERSION 3.20)
project(keelc VERSION 0.1.0 LANGUAGES C CXX)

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

# 0. runtime: Static native runtime linked into compiled Keel executables
add_library(keel_rt STATIC
    src/runtime/keel_rt.c
    src/runtime/rt_core.c
    src/runtime/rt_mem.c
    src/runtime/rt_types.c
    src/runtime/rt_coro.c
    src/runtime/rt_carrier.c
    src/runtime/rt_stackless.c
    src/runtime/rt_stack.c
    src/runtime/rt_sched.c
    src/runtime/rt_sync.c
    src/runtime/rt_keel_abi.c
    src/runtime/rt_keel_dispatch.c
    src/runtime/rt_io.c
    src/runtime/rt_net_public.c
    src/runtime/rt_tls_dyn.c
    src/runtime/rt_http_tls.c
    src/runtime/rt_collections.c
    src/runtime/rt_fs.c
    src/runtime/rt_os_crypto.c
    src/runtime/rt_debug.c
    src/runtime/rt_sql.c
)
target_include_directories(keel_rt PUBLIC include)
set_target_properties(keel_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)
if(MSVC)
    target_compile_options(keel_rt PRIVATE /Gy)
else()
    # Dynamic-library builds embed this archive. Runtime internals must never
    # become part of the shared library's exported symbol set.
    target_compile_options(keel_rt PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden)
endif()
if(APPLE)
    # The runtime ships inside generated programs, whose deployment target can
    # be older than the compiler host and its LLVM and LLD dependencies.
    if(CMAKE_OSX_DEPLOYMENT_TARGET)
        set(_keel_macos_program_min_version "${CMAKE_OSX_DEPLOYMENT_TARGET}")
    else()
        set(_keel_macos_program_min_version "14.0")
        target_compile_options(keel_rt PRIVATE "-mmacosx-version-min=${_keel_macos_program_min_version}")
    endif()
endif()
if(WIN32)
    target_link_libraries(keel_rt PUBLIC ws2_32)
    target_compile_definitions(keel_rt PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
    if(MSVC)
        target_compile_options(keel_rt PRIVATE /utf-8 /experimental:c11atomics)
        target_compile_definitions(keel_rt PRIVATE _CRT_SECURE_NO_WARNINGS)
    endif()
else()
    find_package(Threads REQUIRED)
    target_link_libraries(keel_rt PUBLIC Threads::Threads ${CMAKE_DL_LIBS})
endif()

# 1. common: Source, Span, DiagEngine, Arena
add_library(keel_common STATIC src/common/diag.cpp)
target_include_directories(keel_common PUBLIC include)
keel_enable_warnings(keel_common)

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

# 4. ir: Typed Mid-level IR, LIFO defer/context lowering & error union widening
add_library(keel_ir STATIC src/ir/lower.cpp src/ir/analysis.cpp)
target_link_libraries(keel_ir PUBLIC keel_sema)
keel_enable_warnings(keel_ir)

# 5. codegen: LLVM 23 + Embedded LLD 23 Native Backend (ELF / Mach-O / COFF)
add_library(keel_codegen STATIC src/codegen/llvm_backend.cpp src/codegen/llvm_stackless.cpp)
target_link_libraries(keel_codegen PUBLIC keel_ir)
target_include_directories(keel_codegen SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND ${LLVM_DEFINITIONS})
target_compile_definitions(keel_codegen PRIVATE
    ${LLVM_DEFINITIONS_LIST}
    KEEL_RT_LIB_PATH="$<TARGET_FILE:keel_rt>"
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
            lto demangle option debuginfodwarf binaryformat remarks passes
        )
        if("LLVMDTLTO" IN_LIST LLVM_AVAILABLE_LIBS OR "dtlto" IN_LIST LLVM_AVAILABLE_LIBS)
            list(APPEND _keel_llvm_components dtlto)
        endif()
        llvm_map_components_to_libnames(keel_llvm_libs ${_keel_llvm_components})
    endif()

    find_library(KEEL_LLD_DRIVER_STATIC NAMES ${_keel_lld_driver_static} PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    find_library(KEEL_LLD_COMMON_STATIC NAMES liblldCommon.a lldCommon.lib PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    if(KEEL_LLD_DRIVER_STATIC AND KEEL_LLD_COMMON_STATIC)
        target_link_libraries(keel_codegen PRIVATE
            ${KEEL_LLD_DRIVER_STATIC}
            ${KEEL_LLD_COMMON_STATIC}
            ${keel_llvm_libs}
        )
    elseif(TARGET ${_keel_lld_driver_target} AND TARGET lldCommon)
        target_link_libraries(keel_codegen PRIVATE
            ${_keel_lld_driver_target}
            lldCommon
            ${keel_llvm_libs}
        )
    else()
        find_library(KEEL_LLD_DRIVER_FALLBACK NAMES ${_keel_lld_driver_static} ${_keel_lld_driver_target} PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_COMMON_FALLBACK NAMES liblldCommon.a lldCommon PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        target_link_libraries(keel_codegen PRIVATE
            ${KEEL_LLD_DRIVER_FALLBACK}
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
add_dependencies(keel_codegen keel_rt)
keel_enable_warnings(keel_codegen)

# 5.5 build: Manifest (keel.mod / keel.work), fingerprint & Step DAG
add_library(keel_build STATIC src/build/manifest.cpp src/build/step_dag.cpp src/build/options.cpp
    src/build/bmeta_bin.cpp)
target_link_libraries(keel_build PUBLIC keel_frontend)
keel_enable_warnings(keel_build)

# 6. driver: CLI pipeline orchestration (check / build / run / fmt / init)
add_library(keel_driver STATIC src/driver/driver.cpp src/driver/loader.cpp src/driver/host_process.cpp
    src/driver/stage1_bridge.cpp)
target_link_libraries(keel_driver PUBLIC keel_codegen keel_build keel_comptime)
keel_enable_warnings(keel_driver)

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
set(KEELC_BOOTSTRAP "" CACHE FILEPATH
    "Optional path to an existing keelc binary to bootstrap stage1 without building the C++ Stage-0 seed")
option(KEEL_BOOTSTRAP_FROM_SEED
    "Bootstrap Stage-1 from bootstrap/stage1_seed.kir via C-ABI backend without building the C++ Stage-0 frontend binary"
    OFF)
set(KEEL_BOOTSTRAP_SEED "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir" CACHE FILEPATH
    "Path to the Stage-1 KIR bootstrap seed used when KEEL_BOOTSTRAP_FROM_SEED is ON")

if(KEELC_BOOTSTRAP AND KEEL_BOOTSTRAP_FROM_SEED)
    message(FATAL_ERROR "Specify at most one of KEELC_BOOTSTRAP or KEEL_BOOTSTRAP_FROM_SEED=ON")
endif()

set(_keel_bootstrap_exclude_from_all "")
set(_keel_seed_boot_exclude_from_all EXCLUDE_FROM_ALL)
set(_keel_stage1_bootstrap_env "")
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
    set(_keel_stage1_bootstrap_env
        "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}")
    message(STATUS "Bootstrapping Stage-1 with prebuilt keelc: ${KEELC_BOOTSTRAP}")
elseif(KEEL_BOOTSTRAP_FROM_SEED)
    if(NOT EXISTS "${KEEL_BOOTSTRAP_SEED}")
        message(FATAL_ERROR "KEEL_BOOTSTRAP_SEED does not point to an existing file: ${KEEL_BOOTSTRAP_SEED}")
    endif()
    set(_keel_bootstrap_exclude_from_all EXCLUDE_FROM_ALL)
    set(_keel_seed_boot_exclude_from_all "")
    set(_keel_stage1_bootstrap_command "${_keel_seed_exe}")
    set(_keel_stage1_bootstrap_dep "${_keel_seed_exe}")
    set(_keel_stage1_bootstrap_flags --self-link)
    set(_keel_stage1_bootstrap_env
        "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}")
    message(STATUS "Bootstrapping Stage-1 from KIR seed (Stage-0 frontend skipped): ${KEEL_BOOTSTRAP_SEED}")
else()
    set(_keel_stage1_bootstrap_command keelc-bootstrap)
    set(_keel_stage1_bootstrap_dep keelc-bootstrap)
    set(_keel_stage1_bootstrap_flags "")
endif()

add_executable(keelc-bootstrap ${_keel_bootstrap_exclude_from_all} src/main.cpp)
target_link_libraries(keelc-bootstrap PRIVATE keel_driver)
keel_enable_warnings(keelc-bootstrap)
keel_apply_rpath(keelc-bootstrap)

add_executable(keelc-seed-boot ${_keel_seed_boot_exclude_from_all} bootstrap/boot_from_kir.c)
target_link_libraries(keelc-seed-boot PRIVATE keel_driver)
keel_enable_warnings(keelc-seed-boot)
keel_apply_rpath(keelc-seed-boot)

set(_keel_stage1_dir "${CMAKE_CURRENT_BINARY_DIR}/stage1-bin")
set(_keel_stage1_exe "${_keel_stage1_dir}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_public_exe "${CMAKE_CURRENT_BINARY_DIR}/keelc${CMAKE_EXECUTABLE_SUFFIX}")
set(_keel_stage1_alias "${CMAKE_CURRENT_BINARY_DIR}/keelc-stage1${CMAKE_EXECUTABLE_SUFFIX}")

if(KEEL_BOOTSTRAP_FROM_SEED)
    add_custom_command(
        OUTPUT "${_keel_seed_exe}"
        BYPRODUCTS "${_keel_backend_rsp}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_seed_dir}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_BINARY_DIR}" "${CMAKE_CXX_COMPILER}"
        COMMAND "${CMAKE_COMMAND}" -E env "KEEL_BACKEND_RSP=${_keel_backend_rsp}"
                "$<TARGET_FILE:keelc-seed-boot>"
                "${KEEL_BOOTSTRAP_SEED}"
                "${_keel_seed_exe}"
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        DEPENDS keelc-seed-boot "${KEEL_BOOTSTRAP_SEED}" keel_codegen keel_driver keel_rt
                scripts/gen_backend_rsp.py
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
        DEPENDS ${_keel_stage1_sources} "${_keel_seed_exe}" keel_codegen keel_driver keel_rt
        VERBATIM
        COMMENT "Bootstrapping the self-hosted keelc from Stage-1 KIR seed"
    )
else()
    add_custom_command(
        OUTPUT "${_keel_stage1_exe}"
        BYPRODUCTS "${_keel_backend_rsp}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_stage1_dir}"
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_BINARY_DIR}" "${CMAKE_CXX_COMPILER}"
        COMMAND ${_keel_stage1_bootstrap_env} ${_keel_stage1_bootstrap_command}
                build "stage1/keelc_s1.keel"
                -o "${_keel_stage1_exe}"
                ${_keel_stage1_bootstrap_flags}
                # Keep the bootstrap seed at -O0 in Debug builds, and optimize the
                # self-hosted compiler for Release/RelWithDebInfo (single- and
                # multi-config generators).
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS ${_keel_stage1_sources} ${_keel_stage1_bootstrap_dep} keel_codegen keel_driver keel_rt
                scripts/gen_backend_rsp.py
        VERBATIM
        COMMENT "Bootstrapping the self-hosted keelc"
    )
endif()
# Keep the tracked output in a subdirectory so the Ninja phony target can
# share the public executable's basename. Recreate either public copy on demand.
if(UNIX)
    add_custom_target(keelc ALL
        COMMAND "${CMAKE_COMMAND}" -E rm -f "${_keel_public_exe}" "${_keel_stage1_alias}"
        COMMAND "${CMAKE_COMMAND}" -E create_hardlink "${_keel_stage1_exe}" "${_keel_public_exe}"
        COMMAND "${CMAKE_COMMAND}" -E create_hardlink "${_keel_stage1_exe}" "${_keel_stage1_alias}"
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
install(FILES "$<TARGET_FILE:keel_rt>" DESTINATION lib RENAME libkeel_rt.a)
install(DIRECTORY std/ DESTINATION std)
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage1_seed.kir")
    install(DIRECTORY bootstrap/ DESTINATION bootstrap)
endif()

# Tests
enable_testing()

add_executable(keelc_frontend_tests tests/test_frontend.cpp)
target_link_libraries(keelc_frontend_tests PRIVATE keel_frontend keel_driver)
target_compile_definitions(keelc_frontend_tests PRIVATE
    KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests"
)
keel_enable_warnings(keelc_frontend_tests)
add_test(NAME keelc_frontend_tests COMMAND keelc_frontend_tests)

add_executable(keelc_pipeline_tests tests/test_pipeline.cpp)
target_link_libraries(keelc_pipeline_tests PRIVATE keel_driver)
target_compile_definitions(keelc_pipeline_tests PRIVATE
    KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests"
    KEELC_EXAMPLE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/examples"
    KEEL_VERIFY_LLVM_IR=1
)
keel_enable_warnings(keelc_pipeline_tests)
keel_apply_rpath(keelc_pipeline_tests)
add_test(NAME keelc_pipeline_tests COMMAND keelc_pipeline_tests)

add_executable(keelc_build_system_tests tests/test_build_system.cpp)
target_link_libraries(keelc_build_system_tests PRIVATE keel_build)
keel_enable_warnings(keelc_build_system_tests)
add_test(NAME keelc_build_system_tests COMMAND keelc_build_system_tests)

add_executable(keelc_runtime_tests tests/test_runtime.cpp)
target_link_libraries(keelc_runtime_tests PRIVATE keel_rt)
keel_enable_warnings(keelc_runtime_tests)
add_test(NAME keelc_runtime_tests COMMAND keelc_runtime_tests)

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

add_executable(keelc_tooling_ffi_tests tests/test_tooling_ffi.cpp)
target_link_libraries(keelc_tooling_ffi_tests PRIVATE keel_driver)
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
target_link_libraries(keelc_doc_tool_tests PRIVATE keel_driver)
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
target_link_libraries(keelc_lint_check_tests PRIVATE keel_driver)
add_dependencies(keelc_lint_check_tests keelc)
keel_enable_warnings(keelc_lint_check_tests)
keel_apply_rpath(keelc_lint_check_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/lint-check-tests")
add_test(NAME keelc_lint_check_tests COMMAND keelc_lint_check_tests "${_keel_public_exe}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/lint-check-tests")

add_executable(keelc_cgu_codegen_tests tests/test_cgu_codegen.cpp)
target_link_libraries(keelc_cgu_codegen_tests PRIVATE keel_driver)
target_include_directories(keelc_cgu_codegen_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(keelc_cgu_codegen_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_cgu_codegen_tests)
keel_apply_rpath(keelc_cgu_codegen_tests)
add_test(NAME keelc_cgu_codegen_tests COMMAND keelc_cgu_codegen_tests)

add_executable(keelc_dwarf_debug_tests tests/test_dwarf_debug.cpp)
target_link_libraries(keelc_dwarf_debug_tests PRIVATE keel_driver)
target_compile_definitions(keelc_dwarf_debug_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_dwarf_debug_tests)
keel_apply_rpath(keelc_dwarf_debug_tests)
add_test(NAME keelc_dwarf_debug_tests COMMAND keelc_dwarf_debug_tests)

add_executable(keelc_llvm_perf_tests tests/test_llvm_perf.cpp)
target_link_libraries(keelc_llvm_perf_tests PRIVATE keel_driver)
target_include_directories(keelc_llvm_perf_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
target_compile_definitions(keelc_llvm_perf_tests PRIVATE KEEL_VERIFY_LLVM_IR=1)
keel_enable_warnings(keelc_llvm_perf_tests)
keel_apply_rpath(keelc_llvm_perf_tests)
add_test(NAME keelc_llvm_perf_tests COMMAND keelc_llvm_perf_tests)

add_executable(keelc_stackless_coro_tests tests/test_stackless_coro.cpp)
target_link_libraries(keelc_stackless_coro_tests PRIVATE keel_rt)
add_dependencies(keelc_stackless_coro_tests keelc)
keel_enable_warnings(keelc_stackless_coro_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
add_test(NAME keelc_stackless_coro_tests
         COMMAND keelc_stackless_coro_tests "${_keel_public_exe}"
                 "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/coro_stackless_demo.keel"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
set_tests_properties(keelc_stackless_coro_tests PROPERTIES TIMEOUT 180)
