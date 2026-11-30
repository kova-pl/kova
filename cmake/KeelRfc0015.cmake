# RFC-0015 (KOV-24 / Issue #104): Frontend Generic Equivalence Coalescing, Safe-Thunk ICF & Parallel CAS Codegen
# Minimal integration hook for CMakeLists.txt:
#   include(cmake/KeelRfc0015.cmake)

if(TARGET keel_codegen AND NOT TARGET keelc_generic_coalescing_tests)
    add_executable(keelc_generic_coalescing_tests tests/test_generic_coalescing.cpp)
    target_link_libraries(keelc_generic_coalescing_tests PRIVATE keel_codegen)
    target_include_directories(keelc_generic_coalescing_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(COMMAND keel_enable_warnings)
        keel_enable_warnings(keelc_generic_coalescing_tests)
    endif()
    if(COMMAND keel_apply_rpath)
        keel_apply_rpath(keelc_generic_coalescing_tests)
    endif()
    add_test(NAME keelc_generic_coalescing_tests COMMAND keelc_generic_coalescing_tests)
endif()
