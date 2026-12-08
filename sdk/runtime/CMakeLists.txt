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
    $<BUILD_INTERFACE:${_keel_sdk_root}/runtime/abi/include>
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
if(APPLE)
    # CMake's install-time ranlib can rewrite the archive index timestamp.
    # Preserve the exact built bytes covered by the pairing digest.
    install(CODE "file(COPY_FILE \"$<TARGET_FILE:keel_runtime_sdk>\"
        \"\$ENV{DESTDIR}\${CMAKE_INSTALL_PREFIX}/${CMAKE_INSTALL_LIBDIR}/$<TARGET_FILE_NAME:keel_runtime_sdk>\"
        ONLY_IF_DIFFERENT)" COMPONENT RuntimeSDK)
endif()
set(_keel_sdk_stage "${_keel_sdk_binary}/$<CONFIG>/include")
install(FILES "${_keel_sdk_stage}/keel/runtime_sdk.h"
    DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/keel" COMPONENT RuntimeSDK)
set(_keel_sdk_headers rt_alloc.h rt_mem.h rt_types.h rt_collections.h)
foreach(_header IN LISTS _keel_sdk_headers)
    install(FILES "${_keel_sdk_stage}/keel/runtime/${_header}"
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

# Snapshot the public headers and their pairing with this archive when it is
# built. Installation must neither read current source headers nor bless changed
# build artifacts by recalculating their digests.
configure_file("${_keel_sdk_source}/pairing.cmake.in" "${_keel_sdk_binary}/pairing.cmake" @ONLY)
set_property(TARGET keel_runtime_sdk APPEND PROPERTY LINK_DEPENDS
    "${_keel_sdk_binary}/pairing.cmake")
set(_keel_sdk_pairing "${_keel_sdk_binary}/$<CONFIG>/KeelRuntimePairing.cmake")
set(_keel_sdk_byproducts "${_keel_sdk_stage}/keel/runtime_sdk.h")
foreach(_header IN LISTS _keel_sdk_headers)
    list(APPEND _keel_sdk_byproducts "${_keel_sdk_stage}/keel/runtime/${_header}")
endforeach()
add_custom_command(TARGET keel_runtime_sdk POST_BUILD
    COMMAND "${CMAKE_COMMAND}"
        "-Darchive=$<TARGET_FILE:keel_runtime_sdk>"
        "-Darchive_name=$<TARGET_FILE_NAME:keel_runtime_sdk>"
        "-Dstage=${_keel_sdk_stage}" "-Dmanifest=${_keel_sdk_pairing}"
        -P "${_keel_sdk_binary}/pairing.cmake"
    BYPRODUCTS "${_keel_sdk_pairing}" ${_keel_sdk_byproducts}
    VERBATIM)
install(FILES "${_keel_sdk_pairing}"
    DESTINATION "${_keel_sdk_cmake_dir}" COMPONENT RuntimeSDK
    RENAME "KeelRuntimePairing-$<IF:$<BOOL:$<CONFIG>>,$<LOWER_CASE:$<CONFIG>>,noconfig>.cmake")

if(NOT CMAKE_CROSSCOMPILING)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_test(NAME keelc_runtime_sdk_installed
        COMMAND "${Python3_EXECUTABLE}" "${_keel_sdk_root}/tests/dwu/021/run_tests.py"
            --build-dir "${CMAKE_BINARY_DIR}" --config "$<CONFIG>"
            --cmake "${CMAKE_COMMAND}" --cc "${CMAKE_C_COMPILER}"
            --arch "${CMAKE_OSX_ARCHITECTURES}"
            --sysroot "${CMAKE_OSX_SYSROOT}"
            --include-dir "${CMAKE_INSTALL_INCLUDEDIR}"
            --package-dir "${_keel_sdk_cmake_dir}"
            --archive-path "${CMAKE_INSTALL_LIBDIR}/$<TARGET_FILE_NAME:keel_runtime_sdk>")
    set_tests_properties(keelc_runtime_sdk_installed PROPERTIES
        LABELS "runtime;sdk;dwu-021" TIMEOUT 120)
    add_test(NAME keelc_runtime_sdk_pairing
        COMMAND "${Python3_EXECUTABLE}" -B "${_keel_sdk_root}/tests/dwu/021/test_pairing.py"
            --cmake "${CMAKE_COMMAND}" --cc "${CMAKE_C_COMPILER}"
            --arch "${CMAKE_OSX_ARCHITECTURES}" --sysroot "${CMAKE_OSX_SYSROOT}")
    set_tests_properties(keelc_runtime_sdk_pairing PROPERTIES
        LABELS "runtime;sdk;dwu-021" TIMEOUT 120)
endif()
