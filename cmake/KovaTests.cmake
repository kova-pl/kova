# Several test fixtures use the native SDK's C++ compiler.
if(NOT CMAKE_CXX_COMPILER_LOADED)
    return()
endif()

# Core CTest registration and shared test harness setup.
include(cmake/KovaTestRegistration.cmake)

# Extended compiler, runtime, and conformance test suites.
include(cmake/KovaTestSuites.cmake)
