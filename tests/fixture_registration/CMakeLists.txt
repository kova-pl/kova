if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
    cmake_minimum_required(VERSION 3.20)
    project(keel_fixture_registration LANGUAGES NONE)
    set(KEELC_BIN "" CACHE FILEPATH "Keel compiler executable for fixture registration")
    get_filename_component(_fixture_registration_default_source
        "${CMAKE_CURRENT_LIST_DIR}/../.." ABSOLUTE)
    set(FIXTURE_REGISTRATION_SOURCE_DIR "${_fixture_registration_default_source}" CACHE PATH
        "Repository root containing tests/fixtures")
    if(KEELC_BIN)
        set(FIXTURE_REGISTRATION_COMPILER "${KEELC_BIN}")
    endif()
    enable_testing()
endif()

include("${CMAKE_CURRENT_LIST_DIR}/register.cmake")
