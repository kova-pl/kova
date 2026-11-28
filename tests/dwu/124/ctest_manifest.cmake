add_test(NAME keelc_dwu_124_rpc_core
    COMMAND bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
set_tests_properties(keelc_dwu_124_rpc_core PROPERTIES TIMEOUT 120)
if(_keel_public_exe)
    set_property(TEST keelc_dwu_124_rpc_core APPEND PROPERTY
        ENVIRONMENT "KEELC_BIN=${_keel_public_exe}")
endif()
