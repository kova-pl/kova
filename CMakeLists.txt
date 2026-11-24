cmake_minimum_required(VERSION 3.20)
project(keelc VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

function(keel_enable_warnings target)
    target_compile_options(${target} PRIVATE
        $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra -Wpedantic>
        $<$<CXX_COMPILER_ID:MSVC>:/W4>
    )
endfunction()

# 1. common: Source, Span, DiagEngine, Arena
add_library(keel_common STATIC src/common/diag.cpp)
target_include_directories(keel_common PUBLIC include)
keel_enable_warnings(keel_common)

# 2. frontend: Token, Lexer+ASI, AST, LL(1)+Pratt Parser
add_library(keel_frontend STATIC
    src/frontend/lexer.cpp
    src/frontend/parser.cpp
)
target_link_libraries(keel_frontend PUBLIC keel_common)
keel_enable_warnings(keel_frontend)

# 3. sema: TypePool, SymbolTable, Name Resolution & Type Checker
add_library(keel_sema STATIC src/sema/checker.cpp)
target_link_libraries(keel_sema PUBLIC keel_frontend)
keel_enable_warnings(keel_sema)

# 4. ir: Mid-level IR & LIFO defer lowering
add_library(keel_ir STATIC src/ir/lower.cpp)
target_link_libraries(keel_ir PUBLIC keel_sema)
keel_enable_warnings(keel_ir)

# 5. codegen: Fast Debug C11 Native Backend
add_library(keel_codegen STATIC src/codegen/c_backend.cpp)
target_link_libraries(keel_codegen PUBLIC keel_ir)
keel_enable_warnings(keel_codegen)

# 6. driver: CLI pipeline orchestration (check / build / run)
add_library(keel_driver STATIC src/driver/driver.cpp)
target_link_libraries(keel_driver PUBLIC keel_codegen)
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
