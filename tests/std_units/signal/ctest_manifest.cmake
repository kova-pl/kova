add_test(NAME kova_std_unit_signal
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(kova_std_unit_signal PROPERTIES TIMEOUT 60)
if(_keel_public_exe)
    set_property(TEST kova_std_unit_signal APPEND PROPERTY
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe}")
endif()
