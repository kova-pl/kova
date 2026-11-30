# RFC-0013 (KOV-22 / Issue #100): MVS & Modal Ownership LLVM 23 IR Contracts
# Minimal integration hook for CMakeLists.txt:
#   include(cmake/KeelRfc0013.cmake)

if(TARGET keel_codegen AND NOT TARGET keelc_llvm_ir_contracts_tests)
    add_executable(keelc_llvm_ir_contracts_tests tests/test_llvm_ir_contracts.cpp)
    target_link_libraries(keelc_llvm_ir_contracts_tests PRIVATE keel_codegen)
    target_include_directories(keelc_llvm_ir_contracts_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(COMMAND keel_enable_warnings)
        keel_enable_warnings(keelc_llvm_ir_contracts_tests)
    endif()
    if(COMMAND keel_apply_rpath)
        keel_apply_rpath(keelc_llvm_ir_contracts_tests)
    endif()
    add_test(NAME keelc_llvm_ir_contracts_tests COMMAND keelc_llvm_ir_contracts_tests)
endif()
