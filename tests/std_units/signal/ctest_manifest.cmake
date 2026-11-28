add_test(NAME keelc_std_unit_signal
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(keelc_std_unit_signal PROPERTIES TIMEOUT 60)
if(_keel_public_exe)
    set_property(TEST keelc_std_unit_signal APPEND PROPERTY
        ENVIRONMENT "KEELC_BIN=${_keel_public_exe}")
endif()
