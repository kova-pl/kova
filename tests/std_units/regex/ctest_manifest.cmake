add_test(NAME keelc_std_unit_regex
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(keelc_std_unit_regex PROPERTIES
    ENVIRONMENT "KEELC_BIN=${_keel_public_exe}"
    TIMEOUT 120)
