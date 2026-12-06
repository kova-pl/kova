# E(core-ctest-entry): include once after enable_testing() and core tests.
# May also be used with add_subdirectory(cmake/dwu_tests).
find_package(Python3 REQUIRED COMPONENTS Interpreter)
# Public KOVA_* settings take precedence; retain existing CMake callers.
foreach(_kova_dwu_setting SOURCE_DIR MANIFEST COMPILER BASH)
    if(NOT DEFINED KOVA_DWU_${_kova_dwu_setting} AND DEFINED KEEL_DWU_${_kova_dwu_setting})
        set(KOVA_DWU_${_kova_dwu_setting} "${KEEL_DWU_${_kova_dwu_setting}}")
    endif()
endforeach()
find_program(KOVA_DWU_BASH NAMES bash REQUIRED)
if(NOT DEFINED KOVA_DWU_SOURCE_DIR)
    set(KOVA_DWU_SOURCE_DIR "${CMAKE_SOURCE_DIR}")
endif()
if(NOT DEFINED KOVA_DWU_MANIFEST)
    set(KOVA_DWU_MANIFEST "${CMAKE_CURRENT_LIST_DIR}/suites.json")
endif()
if(NOT DEFINED KOVA_DWU_COMPILER)
    if(DEFINED _kova_public_exe)
        set(KOVA_DWU_COMPILER "${_kova_public_exe}")
    else()
        set(KOVA_DWU_COMPILER "${_keel_public_exe}")
    endif()
endif()
if(NOT KOVA_DWU_COMPILER)
    message(FATAL_ERROR "DWU tests require KOVA_DWU_COMPILER (KEEL_DWU_COMPILER fallback) or a public compiler")
endif()
set(_kova_dwu_gate "${CMAKE_CURRENT_LIST_DIR}/gate.py")
set(_kova_dwu_args --source-dir "${KOVA_DWU_SOURCE_DIR}" --manifest "${KOVA_DWU_MANIFEST}")
execute_process(COMMAND "${Python3_EXECUTABLE}" -B "${_kova_dwu_gate}" ${_kova_dwu_args} --list
    RESULT_VARIABLE _kova_dwu_result OUTPUT_VARIABLE _kova_dwu_ids
    ERROR_VARIABLE _kova_dwu_error OUTPUT_STRIP_TRAILING_WHITESPACE)
if(NOT _kova_dwu_result STREQUAL "0")
    message(FATAL_ERROR "DWU manifest: ${_kova_dwu_error}")
endif()
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${KOVA_DWU_MANIFEST}")
foreach(_kova_dwu_id IN LISTS _kova_dwu_ids)
    add_test(NAME keel_dwu_${_kova_dwu_id}
        COMMAND "${Python3_EXECUTABLE}" -B "${_kova_dwu_gate}" ${_kova_dwu_args}
            --suite "${_kova_dwu_id}" --compiler "${KOVA_DWU_COMPILER}" --bash "${KOVA_DWU_BASH}")
    set_tests_properties(keel_dwu_${_kova_dwu_id} PROPERTIES
        LABELS "dwu;dwu-${_kova_dwu_id}" TIMEOUT 600
        WORKING_DIRECTORY "${KOVA_DWU_SOURCE_DIR}")
endforeach()
add_test(NAME keel_dwu_manifest
    COMMAND "${Python3_EXECUTABLE}" -B "${_kova_dwu_gate}" ${_kova_dwu_args}
        --build-dir "${CMAKE_BINARY_DIR}" --ctest "${CMAKE_CTEST_COMMAND}" --config "$<CONFIG>")
set_tests_properties(keel_dwu_manifest PROPERTIES LABELS "dwu;dwu-026" TIMEOUT 30)
