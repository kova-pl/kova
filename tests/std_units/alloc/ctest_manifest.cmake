add_test(NAME kova_std_unit_alloc
    COMMAND "${CMAKE_COMMAND}" -E env "KOVA_BIN=${_keel_public_exe}"
            bash "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh")
