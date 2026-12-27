# Compilers with the same --version can differ in support for conditional Eq
# and scoped callback types. Check the actual std source before staging it.
function(kova_bootstrap_probe_keys compiler source_root result)
    execute_process(
        COMMAND "${CMAKE_COMMAND}" -E env
            "KEEL_INSTALLED_ROOT=${source_root}"
            "KOVA_STD_DIR=${source_root}/std" "KEEL_STD_DIR=${source_root}/std"
            "KOVA_NO_CACHE=1"
            "${compiler}" check "${source_root}/cmake/bootstrap_key_probe.kova" --format=json
        WORKING_DIRECTORY "${source_root}"
        RESULT_VARIABLE status OUTPUT_VARIABLE diagnostics ERROR_VARIABLE errors
        TIMEOUT 30)
    if(status STREQUAL "0" AND NOT diagnostics MATCHES "\"severity\"[ \t]*:[ \t]*\"error\""
       AND NOT errors MATCHES "\\[E[0-9]+\\]")
        set(${result} TRUE PARENT_SCOPE)
    elseif(status STREQUAL "1" OR diagnostics MATCHES "\"severity\"[ \t]*:[ \t]*\"error\""
           OR errors MATCHES "\\[E[0-9]+\\]")
        set(${result} FALSE PARENT_SCOPE)
    else()
        message(FATAL_ERROR "Could not check bootstrap key support with ${compiler} (status ${status}): ${errors}")
    endif()
endfunction()
