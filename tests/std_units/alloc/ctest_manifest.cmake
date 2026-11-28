add_test(NAME keelc_std_unit_alloc
    COMMAND "${CMAKE_COMMAND}" -E env "KEELC_BIN=${_keel_public_exe}"
            bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
