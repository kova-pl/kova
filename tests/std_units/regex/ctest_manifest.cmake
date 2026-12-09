add_test(NAME kova_std_unit_regex
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(kova_std_unit_regex PROPERTIES
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 120)
