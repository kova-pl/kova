# Compilers with the same --version can differ in support for conditional Eq,
# supertrait PartialEq.eq lowering, and scoped callback types. Check both type
# checking and LLVM IR lowering on the actual std source before staging it.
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
    set(_check_combined "${errors}\n${diagnostics}")
    if(_check_combined MATCHES "bridge status 9|failed to load libkova_llvm_bridge|missing symbol in libkova_llvm_bridge")
        message(FATAL_ERROR "Could not load LLVM bridge when checking bootstrap key support with ${compiler} (status ${status}): ${errors}")
    elseif(status STREQUAL "1" OR diagnostics MATCHES "\"severity\"[ \t]*:[ \t]*\"error\""
       OR errors MATCHES "\\[E[0-9]+\\]")
        set(${result} FALSE PARENT_SCOPE)
        return()
    elseif(NOT status STREQUAL "0")
        message(FATAL_ERROR "Could not check bootstrap key support with ${compiler} (status ${status}): ${errors}")
    endif()

    set(_probe_dir "${CMAKE_CURRENT_BINARY_DIR}")
    if(NOT _probe_dir)
        set(_probe_dir "$ENV{TMPDIR}")
    endif()
    if(NOT _probe_dir)
        set(_probe_dir "$ENV{TEMP}")
    endif()
    if(NOT _probe_dir)
        set(_probe_dir "/tmp")
    endif()
    string(RANDOM LENGTH 8 _probe_nonce)
    set(_probe_ll "${_probe_dir}/kova_bootstrap_key_probe_${_probe_nonce}.ll")
    execute_process(
        COMMAND "${CMAKE_COMMAND}" -E env
            "KEEL_INSTALLED_ROOT=${source_root}"
            "KOVA_STD_DIR=${source_root}/std" "KEEL_STD_DIR=${source_root}/std"
            "KOVA_NO_CACHE=1"
            "${compiler}" build "${source_root}/cmake/bootstrap_key_probe.kova"
            --emit-llvm -o "${_probe_ll}"
        WORKING_DIRECTORY "${source_root}"
        RESULT_VARIABLE build_status OUTPUT_VARIABLE build_out ERROR_VARIABLE build_err
        TIMEOUT 20)
    file(REMOVE "${_probe_ll}")
    set(_build_combined "${build_err}\n${build_out}")
    if(build_status STREQUAL "0")
        set(${result} TRUE PARENT_SCOPE)
    elseif(_build_combined MATCHES "bridge status 9|failed to load libkova_llvm_bridge|missing symbol in libkova_llvm_bridge")
        message(FATAL_ERROR "Could not load LLVM bridge when probing bootstrap key IR lowering with ${compiler} (status ${build_status}): ${build_err}")
    elseif(build_status STREQUAL "1" OR build_status MATCHES "timeout"
           OR build_err MATCHES "bridge status 4|unresolved_call|PHI node|\\[E[0-9]+\\]")
        set(${result} FALSE PARENT_SCOPE)
    else()
        message(FATAL_ERROR "Could not probe bootstrap key IR lowering with ${compiler} (status ${build_status}): ${build_err}")
    endif()
endfunction()
