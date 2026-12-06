cmake_minimum_required(VERSION 3.23)
project(keel_obs_loopback LANGUAGES NONE)
enable_testing()
find_package(Python3 REQUIRED COMPONENTS Interpreter)
find_program(OPENSSL_EXECUTABLE NAMES openssl
    HINTS /opt/homebrew/opt/openssl@3/bin /usr/local/opt/openssl@3/bin REQUIRED)

set(KEELC_EXECUTABLE "" CACHE FILEPATH "Kova compiler with the host_obs_cli entry point")
set(KEEL_OBSD_EXECUTABLE "" CACHE FILEPATH "Pure-Kova keel-obsd executable")
foreach(_binary IN ITEMS KEELC_EXECUTABLE KEEL_OBSD_EXECUTABLE)
    if(NOT IS_ABSOLUTE "${${_binary}}" OR NOT EXISTS "${${_binary}}" OR IS_DIRECTORY "${${_binary}}")
        message(FATAL_ERROR "Set ${_binary} to the absolute path to the Kova executable")
    endif()
endforeach()

set(_obs_args --keelc "${KEELC_EXECUTABLE}" --obsd "${KEEL_OBSD_EXECUTABLE}"
    --openssl "${OPENSSL_EXECUTABLE}")
add_test(NAME dwu054_loopback COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_LIST_DIR}/run_tests.py" ${_obs_args})
add_test(NAME dwu054_cursor COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_LIST_DIR}/../../migrated_l3/test_obs_client_cursor.py" ${_obs_args})
set_tests_properties(dwu054_loopback dwu054_cursor PROPERTIES LABELS "obs;dwu-054" TIMEOUT 120)
