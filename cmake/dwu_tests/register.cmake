# E(core-ctest-entry): include once after enable_testing() and core tests.
# May also be used with add_subdirectory(cmake/dwu_tests).
find_package(Python3 REQUIRED COMPONENTS Interpreter)
find_program(KEEL_DWU_BASH NAMES bash REQUIRED)
if(NOT DEFINED KEEL_DWU_SOURCE_DIR)
    set(KEEL_DWU_SOURCE_DIR "${CMAKE_SOURCE_DIR}")
endif()
if(NOT DEFINED KEEL_DWU_MANIFEST)
    set(KEEL_DWU_MANIFEST "${CMAKE_CURRENT_LIST_DIR}/suites.json")
endif()
if(NOT DEFINED KEEL_DWU_COMPILER)
    set(KEEL_DWU_COMPILER "${_keel_public_exe}")
endif()
if(NOT KEEL_DWU_COMPILER)
    message(FATAL_ERROR "DWU tests require KEEL_DWU_COMPILER or _keel_public_exe")
endif()
set(_keel_dwu_gate "${CMAKE_CURRENT_LIST_DIR}/gate.py")
set(_keel_dwu_args --source-dir "${KEEL_DWU_SOURCE_DIR}" --manifest "${KEEL_DWU_MANIFEST}")
execute_process(COMMAND "${Python3_EXECUTABLE}" -B "${_keel_dwu_gate}" ${_keel_dwu_args} --list
    RESULT_VARIABLE _keel_dwu_result OUTPUT_VARIABLE _keel_dwu_ids
    ERROR_VARIABLE _keel_dwu_error OUTPUT_STRIP_TRAILING_WHITESPACE)
if(NOT _keel_dwu_result STREQUAL "0")
    message(FATAL_ERROR "DWU manifest: ${_keel_dwu_error}")
endif()
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${KEEL_DWU_MANIFEST}")
foreach(_keel_dwu_id IN LISTS _keel_dwu_ids)
    add_test(NAME keel_dwu_${_keel_dwu_id}
        COMMAND "${Python3_EXECUTABLE}" -B "${_keel_dwu_gate}" ${_keel_dwu_args}
            --suite "${_keel_dwu_id}" --compiler "${KEEL_DWU_COMPILER}" --bash "${KEEL_DWU_BASH}")
    set_tests_properties(keel_dwu_${_keel_dwu_id} PROPERTIES
        LABELS "dwu;dwu-${_keel_dwu_id}" TIMEOUT 600
        WORKING_DIRECTORY "${KEEL_DWU_SOURCE_DIR}")
endforeach()
add_test(NAME keel_dwu_manifest
    COMMAND "${Python3_EXECUTABLE}" -B "${_keel_dwu_gate}" ${_keel_dwu_args}
        --build-dir "${CMAKE_BINARY_DIR}" --ctest "${CMAKE_CTEST_COMMAND}" --config "$<CONFIG>")
set_tests_properties(keel_dwu_manifest PROPERTIES LABELS "dwu;dwu-026" TIMEOUT 30)
