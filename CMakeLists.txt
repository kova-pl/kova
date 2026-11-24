cmake_minimum_required(VERSION 3.20)
project(keelc VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

add_library(keelc_core STATIC
    src/diag.cpp
    src/lexer.cpp
    src/parser.cpp
)
target_include_directories(keelc_core PUBLIC include)
target_compile_options(keelc_core PRIVATE
    $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra -Wpedantic>
    $<$<CXX_COMPILER_ID:MSVC>:/W4>
)

add_executable(keelc src/main.cpp)
target_link_libraries(keelc PRIVATE keelc_core)

enable_testing()
add_executable(keelc_tests tests/test_frontend.cpp)
target_link_libraries(keelc_tests PRIVATE keelc_core)
target_compile_definitions(keelc_tests PRIVATE
    KEELC_FIXTURE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests"
)
add_test(NAME keelc_frontend_tests COMMAND keelc_tests)
