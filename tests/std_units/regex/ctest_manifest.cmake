add_test(NAME keelc_std_unit_regex
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(keelc_std_unit_regex PROPERTIES TIMEOUT 120)
