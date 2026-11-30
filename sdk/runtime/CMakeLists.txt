cmake_minimum_required(VERSION 3.23)
if(NOT TARGET keel_rt_core_objects OR NOT TARGET keel_rt_sys_objects)
    message(FATAL_ERROR "Add sdk/runtime after the native runtime object targets, or use sdk/runtime/register.cmake")
endif()

include(GNUInstallDirs)
include(CMakePackageConfigHelpers)
foreach(_dir IN ITEMS CMAKE_INSTALL_LIBDIR CMAKE_INSTALL_INCLUDEDIR)
    if(IS_ABSOLUTE "${${_dir}}" OR "${${_dir}}" MATCHES "(^|/)\\.\\.(/|$)")
        message(FATAL_ERROR "Runtime SDK requires ${_dir} relative to the install prefix")
    endif()
endforeach()
set(_keel_sdk_source "${CMAKE_CURRENT_LIST_DIR}")
set(_keel_sdk_binary "${CMAKE_BINARY_DIR}/sdk/runtime")
file(MAKE_DIRECTORY "${_keel_sdk_binary}")
get_filename_component(_keel_sdk_root "${_keel_sdk_source}/../.." ABSOLUTE)
set(_keel_sdk_cmake_dir "${CMAKE_INSTALL_LIBDIR}/cmake/KeelRuntime")

# Reuse exactly the native runtime objects and their platform options. Do not
# link keel_rt as well: it contains the same objects.
add_library(keel_runtime_sdk STATIC "${_keel_sdk_source}/abi.c"
    $<TARGET_OBJECTS:keel_rt_core_objects>
    $<TARGET_OBJECTS:keel_rt_sys_objects>)
add_library(KeelRuntime::Runtime ALIAS keel_runtime_sdk)
set_target_properties(keel_runtime_sdk PROPERTIES
    OUTPUT_NAME keel_runtime EXPORT_NAME Runtime POSITION_INDEPENDENT_CODE ON
    C_STANDARD 11 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
target_compile_features(keel_runtime_sdk PUBLIC c_std_11)
target_include_directories(keel_runtime_sdk PUBLIC
    $<BUILD_INTERFACE:${_keel_sdk_source}/include>
    $<BUILD_INTERFACE:${_keel_sdk_root}/include>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}>)
if(WIN32)
    target_link_libraries(keel_runtime_sdk PUBLIC ws2_32)
    if(MSVC)
        # rt_mem.h exposes C11 atomics to both the archive and C consumers.
        target_compile_options(keel_runtime_sdk PUBLIC
            "$<$<COMPILE_LANGUAGE:C>:/experimental:c11atomics>"
            "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endif()
else()
    find_package(Threads REQUIRED)
    target_link_libraries(keel_runtime_sdk PUBLIC Threads::Threads ${CMAKE_DL_LIBS})
endif()

install(TARGETS keel_runtime_sdk EXPORT KeelRuntimeTargets
    ARCHIVE DESTINATION "${CMAKE_INSTALL_LIBDIR}" COMPONENT RuntimeSDK)
install(FILES "${_keel_sdk_source}/include/keel/runtime_sdk.h"
    DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/keel" COMPONENT RuntimeSDK)
set(_keel_sdk_headers rt_alloc.h rt_mem.h rt_types.h rt_collections.h)
foreach(_header IN LISTS _keel_sdk_headers)
    install(FILES "${_keel_sdk_root}/include/keel/runtime/${_header}"
        DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/keel/runtime" COMPONENT RuntimeSDK)
endforeach()
install(EXPORT KeelRuntimeTargets NAMESPACE KeelRuntime::
    DESTINATION "${_keel_sdk_cmake_dir}" COMPONENT RuntimeSDK)
configure_package_config_file("${_keel_sdk_source}/KeelRuntimeConfig.cmake.in"
    "${_keel_sdk_binary}/KeelRuntimeConfig.cmake"
    INSTALL_DESTINATION "${_keel_sdk_cmake_dir}")
write_basic_package_version_file("${_keel_sdk_binary}/KeelRuntimeConfigVersion.cmake"
    VERSION 1.0.0 COMPATIBILITY SameMajorVersion)
install(FILES "${_keel_sdk_binary}/KeelRuntimeConfig.cmake"
    "${_keel_sdk_binary}/KeelRuntimeConfigVersion.cmake"
    DESTINATION "${_keel_sdk_cmake_dir}" COMPONENT RuntimeSDK)

# Record the delivered archive and headers together at install time. Config
# validates every digest before exposing an imported runtime target.
configure_file("${_keel_sdk_source}/pairing.cmake.in" "${_keel_sdk_binary}/pairing.cmake" @ONLY)
install(SCRIPT "${_keel_sdk_binary}/pairing.cmake" COMPONENT RuntimeSDK)

if(NOT CMAKE_CROSSCOMPILING)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_test(NAME keelc_runtime_sdk_installed
        COMMAND "${Python3_EXECUTABLE}" "${_keel_sdk_root}/tests/dwu/021/run_tests.py"
            --build-dir "${CMAKE_BINARY_DIR}" --config "$<CONFIG>"
            --cmake "${CMAKE_COMMAND}" --cc "${CMAKE_C_COMPILER}"
            --arch "${CMAKE_OSX_ARCHITECTURES}"
            --sysroot "${CMAKE_OSX_SYSROOT}"
            --include-dir "${CMAKE_INSTALL_INCLUDEDIR}")
    set_tests_properties(keelc_runtime_sdk_installed PROPERTIES
        LABELS "runtime;sdk;dwu-021" TIMEOUT 120)
endif()
