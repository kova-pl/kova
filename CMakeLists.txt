cmake_minimum_required(VERSION 3.20)
project(keelc VERSION 0.1.0 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_C_STANDARD 11)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Locate LLVM 23 & LLD 23 (static libraries so `keelc` has zero runtime LLVM/LLD .so dependency)
find_package(LLVM REQUIRED CONFIG HINTS "/usr/lib/llvm-23/lib/cmake/llvm" NO_DEFAULT_PATH)
if(LLVM_VERSION_MAJOR LESS 23)
    message(FATAL_ERROR "LLVM 23+ is required, found ${LLVM_PACKAGE_VERSION}")
endif()
find_package(LLD REQUIRED CONFIG HINTS "/usr/lib/llvm-23/lib/cmake/lld" NO_DEFAULT_PATH)
message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (static) + LLD (${LLD_DIR})")

function(keel_enable_warnings target)
    target_compile_options(${target} PRIVATE
        $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra -Wpedantic>
        $<$<CXX_COMPILER_ID:MSVC>:/W4>
    )
endfunction()

# 0. runtime: Static native runtime linked into compiled Keel executables
add_library(keel_rt STATIC src/runtime/keel_rt.c src/runtime/rt_core.c src/runtime/rt_mem.c src/runtime/rt_types.c src/runtime/rt_coro.c)
target_include_directories(keel_rt PUBLIC include)
set_target_properties(keel_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)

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

# 5. codegen: Static LLVM 23 + Embedded LLD 23 Native Backend
add_library(keel_codegen STATIC src/codegen/llvm_backend.cpp)
target_link_libraries(keel_codegen PUBLIC keel_ir)
target_include_directories(keel_codegen SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND ${LLVM_DEFINITIONS})
target_compile_definitions(keel_codegen PRIVATE
    ${LLVM_DEFINITIONS_LIST}
    KEEL_RT_LIB_PATH="$<TARGET_FILE:keel_rt>"
)
llvm_map_components_to_libnames(keel_llvm_libs
    core ${LLVM_TARGETS_TO_BUILD} support target targetparser mc object bitwriter
    lto dtlto demangle option debuginfodwarf binaryformat remarks
)
find_library(KEEL_LLD_ELF_STATIC NAMES liblldELF.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
find_library(KEEL_LLD_COMMON_STATIC NAMES liblldCommon.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
target_link_libraries(keel_codegen PRIVATE
    ${KEEL_LLD_ELF_STATIC}
    ${KEEL_LLD_COMMON_STATIC}
    ${keel_llvm_libs}
)
target_link_options(keel_codegen INTERFACE -Wl,--as-needed)
add_dependencies(keel_codegen keel_rt)
keel_enable_warnings(keel_codegen)

# 5.5 build: Manifest (keel.mod / keel.work), fingerprint & Step DAG
add_library(keel_build STATIC src/build/manifest.cpp src/build/step_dag.cpp src/build/options.cpp)
target_link_libraries(keel_build PUBLIC keel_frontend)
keel_enable_warnings(keel_build)

# 6. driver: CLI pipeline orchestration (check / build / run / fmt / init)
add_library(keel_driver STATIC src/driver/driver.cpp src/driver/loader.cpp)
target_link_libraries(keel_driver PUBLIC keel_codegen keel_build keel_comptime)
keel_enable_warnings(keel_driver)

# CLI binary
add_executable(keelc src/main.cpp)
target_link_libraries(keelc PRIVATE keel_driver)
keel_enable_warnings(keelc)

# Tests
enable_testing()

add_executable(keelc_frontend_tests tests/test_frontend.cpp)
target_link_libraries(keelc_frontend_tests PRIVATE keel_frontend)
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
)
keel_enable_warnings(keelc_pipeline_tests)
add_test(NAME keelc_pipeline_tests COMMAND keelc_pipeline_tests)

add_executable(keelc_runtime_tests tests/test_runtime.cpp)
target_link_libraries(keelc_runtime_tests PRIVATE keel_rt)
keel_enable_warnings(keelc_runtime_tests)
add_test(NAME keelc_runtime_tests COMMAND keelc_runtime_tests)
