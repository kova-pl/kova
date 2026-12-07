# Include after enable_testing(). The standalone project takes explicit paths;
# the integrated build can pass the paths of its generated Kova executables.
find_package(Python3 REQUIRED COMPONENTS Interpreter)
find_program(OPENSSL_EXECUTABLE NAMES openssl
    HINTS /opt/homebrew/opt/openssl@3/bin /usr/local/opt/openssl@3/bin REQUIRED)

if(NOT DEFINED KEELC_EXECUTABLE)
    set(KEELC_EXECUTABLE "" CACHE FILEPATH "Kova compiler with the host_obs_cli entry point")
endif()
if(NOT DEFINED KEEL_OBSD_EXECUTABLE)
    set(KEEL_OBSD_EXECUTABLE "" CACHE FILEPATH "Pure-Kova keel-obsd executable")
endif()

if(KOVA_EXECUTABLE)
    set(_obsd_compiler "${KOVA_EXECUTABLE}")
elseif(KEELC_EXECUTABLE)
    set(_obsd_compiler "${KEELC_EXECUTABLE}")
elseif(DEFINED _keel_public_exe)
    set(_obsd_compiler "${_keel_public_exe}")
else()
    message(FATAL_ERROR "Set KEELC_EXECUTABLE to the Kova compiler with the obs CLI")
endif()

if(KOVA_OBSD_EXECUTABLE)
    set(_obsd_daemon "${KOVA_OBSD_EXECUTABLE}")
elseif(KEEL_OBSD_EXECUTABLE)
    set(_obsd_daemon "${KEEL_OBSD_EXECUTABLE}")
elseif(TARGET kova-obsd)
    get_target_property(_obsd_target_type kova-obsd TYPE)
    if(NOT _obsd_target_type STREQUAL "EXECUTABLE")
        message(FATAL_ERROR "Set KEEL_OBSD_EXECUTABLE to the generated output of keel-obsd")
    endif()
    set(_obsd_daemon "$<TARGET_FILE:kova-obsd>")
else()
    message(FATAL_ERROR "Set KEEL_OBSD_EXECUTABLE to a native pure-Kova keel-obsd")
endif()

set(_obsd_platform_args)
if(WIN32)
    list(APPEND _obsd_platform_args --require-windows)
endif()
add_test(NAME obsd_mtls_tests COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_LIST_DIR}/../dwu/054/run_tests.py"
    --keelc "${_obsd_compiler}" --obsd "${_obsd_daemon}" --openssl "${OPENSSL_EXECUTABLE}"
    ${_obsd_platform_args})
set_tests_properties(obsd_mtls_tests PROPERTIES
    LABELS "obs;dwu-081" TIMEOUT 120
    PASS_REGULAR_EXPRESSION "obsd_mtls_tests: authenticated control and rejection checks passed")
