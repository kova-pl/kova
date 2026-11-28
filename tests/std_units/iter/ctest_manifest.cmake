# Use the parent build's compiler when defined. KEELC_BIN can override it.
add_test(NAME keelc_std_unit_iter
    COMMAND "${CMAKE_CURRENT_LIST_DIR}/run_tests.sh" "${_keel_public_exe}")
