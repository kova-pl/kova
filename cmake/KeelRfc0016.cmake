# RFC-0016 (KOV-25 / Issue #106): Agent Optimization Remarks, Profile Hygiene Gate & BOLT Loop
# Minimal integration hook for CMakeLists.txt:
#   include(cmake/KeelRfc0016.cmake)

option(KEEL_VERIFY_DEBUGLOC "Verify zero dropped DebugLoc across custom Keel LLVM passes" ON)

if(TARGET keel_codegen AND NOT TARGET keelc_remarks_profile_bolt_tests)
    add_executable(keelc_remarks_profile_bolt_tests tests/test_remarks_profile_hygiene_bolt.cpp)
    target_link_libraries(keelc_remarks_profile_bolt_tests PRIVATE keel_codegen)
    target_include_directories(keelc_remarks_profile_bolt_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(KEEL_VERIFY_DEBUGLOC)
        target_compile_definitions(keelc_remarks_profile_bolt_tests PRIVATE KEEL_VERIFY_DEBUGLOC=1)
    endif()
    if(COMMAND keel_enable_warnings)
        keel_enable_warnings(keelc_remarks_profile_bolt_tests)
    endif()
    if(COMMAND keel_apply_rpath)
        keel_apply_rpath(keelc_remarks_profile_bolt_tests)
    endif()
    add_test(NAME keelc_remarks_profile_bolt_tests COMMAND keelc_remarks_profile_bolt_tests)
endif()
