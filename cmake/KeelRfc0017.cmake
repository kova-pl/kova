# RFC-0017 (KOV-26 / Issue #108): `keelc reduce`, Alive2 Translation Validation & Safe-Bytecode LLDB/MCP Debug
# Minimal integration hook for CMakeLists.txt:
#   include(cmake/KeelRfc0017.cmake)

set(KEEL_TV_DUMP_DIR "" CACHE PATH "Optional directory to dump before/after single-function LLVM IR for Alive2")

if(TARGET keel_codegen AND NOT TARGET keelc_reduce_and_lldb_tests)
    add_executable(keelc_reduce_and_lldb_tests tests/test_keelc_reduce_and_lldb.cpp)
    target_link_libraries(keelc_reduce_and_lldb_tests PRIVATE keel_codegen)
    target_include_directories(keelc_reduce_and_lldb_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(NOT "${KEEL_TV_DUMP_DIR}" STREQUAL "")
        target_compile_definitions(keelc_reduce_and_lldb_tests PRIVATE
            KEEL_TV_DEFAULT_DUMP_DIR="${KEEL_TV_DUMP_DIR}")
    endif()
    if(COMMAND keel_enable_warnings)
        keel_enable_warnings(keelc_reduce_and_lldb_tests)
    endif()
    if(COMMAND keel_apply_rpath)
        keel_apply_rpath(keelc_reduce_and_lldb_tests)
    endif()
    add_test(NAME keelc_reduce_and_lldb_tests COMMAND keelc_reduce_and_lldb_tests)
endif()
