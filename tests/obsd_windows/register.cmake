# E(obsd-ctest-registration): include after enable_testing() in the main build,
# or use this directory's standalone project without LLVM/compiler bootstrap.
find_package(Threads REQUIRED)
find_package(Python3 REQUIRED COMPONENTS Interpreter)
find_program(OPENSSL_EXECUTABLE NAMES openssl REQUIRED)
get_filename_component(_obsd_root "${CMAKE_CURRENT_LIST_DIR}/../.." ABSOLUTE)

add_library(obsd_windows_runtime STATIC "${_obsd_root}/src/runtime/rt_obs_stub.c")
target_include_directories(obsd_windows_runtime PUBLIC
    "${_obsd_root}/include" "${_obsd_root}/src/runtime")
set_target_properties(obsd_windows_runtime PROPERTIES C_STANDARD 11 C_STANDARD_REQUIRED ON)
if(NOT WIN32)
    # Exercise the same TLS engine locally; this is not Windows acceptance.
    target_compile_definitions(obsd_windows_runtime PRIVATE KEEL_OBS_TEST_WINDOWS_TRANSPORT)
endif()
add_library(obsd_windows_client STATIC
    "${_obsd_root}/src/obs/obs_client.cpp"
    "${_obsd_root}/src/obs/mtls_transport.cpp")
target_compile_features(obsd_windows_client PUBLIC cxx_std_23)
target_include_directories(obsd_windows_client PUBLIC "${_obsd_root}/include")
target_link_libraries(obsd_windows_client PRIVATE Threads::Threads ${CMAKE_DL_LIBS})

# Share DWU-054's real runtime probe and TLS assertions, including OpenLease /
# CloseLease and certificate, token and build-ID rejection. Never run the POSIX
# daemon test's Windows skip branch as evidence for this gate.
add_executable(obsd_windows_probe "${_obsd_root}/tests/dwu/054/probe.cpp")
target_link_libraries(obsd_windows_probe PRIVATE
    obsd_windows_runtime obsd_windows_client Threads::Threads)
if(WIN32)
    target_link_libraries(obsd_windows_client PRIVATE ws2_32)
    foreach(_obsd_target IN ITEMS obsd_windows_runtime obsd_windows_client obsd_windows_probe)
        target_compile_definitions(${_obsd_target} PRIVATE
            WIN32_LEAN_AND_MEAN NOMINMAX _CRT_SECURE_NO_WARNINGS)
    endforeach()
endif()
foreach(_obsd_target IN ITEMS obsd_windows_runtime obsd_windows_probe)
    if(MSVC)
        target_compile_options(${_obsd_target} PRIVATE /W4 /WX
            "$<$<COMPILE_LANGUAGE:C>:/experimental:c11atomics>")
    else()
        target_compile_options(${_obsd_target} PRIVATE -Wall -Wextra -Wpedantic -Werror)
    endif()
endforeach()

set(_obsd_platform_args)
if(WIN32)
    list(APPEND _obsd_platform_args --require-windows)
endif()
add_test(NAME obsd_mtls_tests COMMAND "${Python3_EXECUTABLE}" -B
    "${CMAKE_CURRENT_LIST_DIR}/run_tests.py"
    "$<TARGET_FILE:obsd_windows_probe>" "${OPENSSL_EXECUTABLE}" ${_obsd_platform_args})
set_tests_properties(obsd_mtls_tests PROPERTIES
    LABELS "obs;dwu-081" TIMEOUT 120
    PASS_REGULAR_EXPRESSION "obsd_mtls_tests: authenticated control and rejection checks passed"
    FAIL_REGULAR_EXPRESSION "[Ss][Kk][Ii][Pp];No tests were found;Ran 0 tests")
