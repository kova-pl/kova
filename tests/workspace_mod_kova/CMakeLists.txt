# Standalone CMake fragment for KOV-18 unified mod.kova & Workspace governance tests.
# Can be included from top-level CMakeLists.txt via:
#   include(tests/workspace_mod_kova/CMakeLists.txt)

add_executable(keelc_workspace_mod_kova_tests
    ${CMAKE_CURRENT_LIST_DIR}/test_workspace_mod_kova.cpp
)
target_link_libraries(keelc_workspace_mod_kova_tests PRIVATE keel_build)
if(COMMAND keel_enable_warnings)
    keel_enable_warnings(keelc_workspace_mod_kova_tests)
endif()
add_test(NAME keelc_workspace_mod_kova_tests COMMAND keelc_workspace_mod_kova_tests)
