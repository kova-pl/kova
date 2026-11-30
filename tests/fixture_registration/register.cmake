# Register the standard-library demos as CTest cases that compare stdout.
#
# Include this after enable_testing(). Set FIXTURE_REGISTRATION_COMPILER or rely
# on _keel_public_exe when called from the repository root.

include_guard(GLOBAL)

find_package(Python3 REQUIRED COMPONENTS Interpreter)

if(NOT DEFINED FIXTURE_REGISTRATION_SOURCE_DIR)
    set(FIXTURE_REGISTRATION_SOURCE_DIR "${CMAKE_SOURCE_DIR}")
endif()
if(NOT DEFINED FIXTURE_REGISTRATION_COMPILER)
    set(FIXTURE_REGISTRATION_COMPILER "${_keel_public_exe}")
endif()
if(NOT FIXTURE_REGISTRATION_COMPILER)
    message(FATAL_ERROR "Fixture registration requires FIXTURE_REGISTRATION_COMPILER or _keel_public_exe")
endif()

set(_fixture_registration_runner "${CMAKE_CURRENT_LIST_DIR}/run_fixture.py")
foreach(_fixture_registration_name IN ITEMS
        std_core_backend_demo std_ergonomics_demo std_net_demo std_services_demo)
    add_test(NAME keel_fixture_${_fixture_registration_name}
        COMMAND "${Python3_EXECUTABLE}" -B "${_fixture_registration_runner}"
            --compiler "${FIXTURE_REGISTRATION_COMPILER}"
            --source-dir "${FIXTURE_REGISTRATION_SOURCE_DIR}"
            --fixture "${_fixture_registration_name}")
    set_tests_properties(keel_fixture_${_fixture_registration_name} PROPERTIES
        LABELS "fixtures;standard-library;dwu-062" TIMEOUT 600
        WORKING_DIRECTORY "${FIXTURE_REGISTRATION_SOURCE_DIR}")
endforeach()
