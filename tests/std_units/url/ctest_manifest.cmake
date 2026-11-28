function(keel_register_std_unit_url_test)
    add_test(NAME keelc_std_unit_url
        COMMAND bash "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/run_tests.sh"
                     "${_keel_public_exe}")
endfunction()

# Allow CMAKE_PROJECT_keelc_INCLUDE to load this before the compiler path is set.
cmake_language(DEFER CALL keel_register_std_unit_url_test)
