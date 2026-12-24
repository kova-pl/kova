# Core CTest registration and shared test harness setup.
include(cmake/KovaTestRegistration.cmake)

# Extended compiler, runtime, and conformance test suites.
include(cmake/KovaTestSuites.cmake)

# Temporary bridge until PR-ZK2 updates cmake/KovaTestSuites.cmake directly.
if(EXISTS "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp")
    file(READ "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp" _kova_sync_unwind_src)
    string(REPLACE "#include \"keel/runtime/" "#include \"kova/runtime/" _kova_sync_unwind_src "${_kova_sync_unwind_src}")
    file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp"
        CONTENT "@_kova_sync_unwind_src@" @ONLY)
endif()
