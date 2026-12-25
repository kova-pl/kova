cmake_minimum_required(VERSION 3.23)
if(NOT TARGET kova_rt_core_objects OR NOT TARGET kova_rt_sys_objects)
    message(FATAL_ERROR "Add sdk/runtime after the native runtime object targets, or use sdk/runtime/register.cmake")
endif()

include(GNUInstallDirs)
include(CMakePackageConfigHelpers)
foreach(_dir IN ITEMS CMAKE_INSTALL_LIBDIR CMAKE_INSTALL_INCLUDEDIR)
    if(IS_ABSOLUTE "${${_dir}}" OR "${${_dir}}" MATCHES "(^|/)\\.\\.(/|$)")
        message(FATAL_ERROR "Runtime SDK requires ${_dir} relative to the install prefix")
    endif()
endforeach()
set(_kova_sdk_source "${CMAKE_CURRENT_LIST_DIR}")
set(_kova_sdk_binary "${CMAKE_BINARY_DIR}/sdk/runtime")
file(MAKE_DIRECTORY "${_kova_sdk_binary}")
get_filename_component(_kova_sdk_root "${_kova_sdk_source}/../.." ABSOLUTE)
set(_kova_sdk_cmake_dir "${CMAKE_INSTALL_LIBDIR}/cmake/KovaRuntime")

# Reuse exactly the native runtime objects and their platform options. Do not
# link kova_rt as well: it contains the same objects.
add_library(kova_runtime_sdk STATIC "${_kova_sdk_source}/abi.c"
    $<TARGET_OBJECTS:kova_rt_core_objects>
    $<TARGET_OBJECTS:kova_rt_sys_objects>)
add_library(KovaRuntime::Runtime ALIAS kova_runtime_sdk)
set_target_properties(kova_runtime_sdk PROPERTIES
    OUTPUT_NAME kova_runtime EXPORT_NAME Runtime POSITION_INDEPENDENT_CODE ON
    C_STANDARD 11 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
target_compile_features(kova_runtime_sdk PUBLIC c_std_11)
target_include_directories(kova_runtime_sdk PUBLIC
    $<BUILD_INTERFACE:${_kova_sdk_source}/include>
    $<BUILD_INTERFACE:${_kova_sdk_root}/runtime/abi/include>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}>)
if(WIN32)
    target_link_libraries(kova_runtime_sdk PUBLIC ws2_32)
    if(MSVC)
        # rt_mem.h exposes C11 atomics to both the archive and C consumers.
        target_compile_options(kova_runtime_sdk PUBLIC
            "$<$<COMPILE_LANGUAGE:C>:/experimental:c11atomics>"
            "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endif()
else()
    find_package(Threads REQUIRED)
    target_link_libraries(kova_runtime_sdk PUBLIC Threads::Threads ${CMAKE_DL_LIBS})
endif()

install(TARGETS kova_runtime_sdk EXPORT KovaRuntimeTargets
    ARCHIVE DESTINATION "${CMAKE_INSTALL_LIBDIR}" COMPONENT RuntimeSDK)
if(APPLE)
    # CMake's install-time ranlib can rewrite the archive index timestamp.
    # Preserve the exact built bytes covered by the pairing digest.
    install(CODE "file(COPY_FILE \"$<TARGET_FILE:kova_runtime_sdk>\"
        \"\$ENV{DESTDIR}\${CMAKE_INSTALL_PREFIX}/${CMAKE_INSTALL_LIBDIR}/$<TARGET_FILE_NAME:kova_runtime_sdk>\"
        ONLY_IF_DIFFERENT)" COMPONENT RuntimeSDK)
endif()
set(_kova_sdk_stage "${_kova_sdk_binary}/$<CONFIG>/include")
install(FILES "${_kova_sdk_stage}/kova/runtime_sdk.h"
    DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/kova" COMPONENT RuntimeSDK)
set(_kova_sdk_headers rt_alloc.h rt_mem.h rt_types.h rt_collections.h)
foreach(_header IN LISTS _kova_sdk_headers)
    install(FILES "${_kova_sdk_stage}/kova/runtime/${_header}"
        DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/kova/runtime" COMPONENT RuntimeSDK)
endforeach()
install(EXPORT KovaRuntimeTargets NAMESPACE KovaRuntime::
    DESTINATION "${_kova_sdk_cmake_dir}" COMPONENT RuntimeSDK)
configure_package_config_file("${_kova_sdk_source}/KovaRuntimeConfig.cmake.in"
    "${_kova_sdk_binary}/KovaRuntimeConfig.cmake"
    INSTALL_DESTINATION "${_kova_sdk_cmake_dir}")
write_basic_package_version_file("${_kova_sdk_binary}/KovaRuntimeConfigVersion.cmake"
    VERSION 1.0.0 COMPATIBILITY SameMajorVersion)
install(FILES "${_kova_sdk_binary}/KovaRuntimeConfig.cmake"
    "${_kova_sdk_binary}/KovaRuntimeConfigVersion.cmake"
    DESTINATION "${_kova_sdk_cmake_dir}" COMPONENT RuntimeSDK)

# Snapshot the public headers and their pairing with this archive when it is
# built. Installation must neither read current source headers nor bless changed
# build artifacts by recalculating their digests.
configure_file("${_kova_sdk_source}/pairing.cmake.in" "${_kova_sdk_binary}/pairing.cmake" @ONLY)
set_property(TARGET kova_runtime_sdk APPEND PROPERTY LINK_DEPENDS
    "${_kova_sdk_binary}/pairing.cmake")
set(_kova_sdk_merge_cmd)
if(TARGET kova_rt_core)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    set(_kova_sdk_core_stamp "${_kova_sdk_binary}/$<CONFIG>/kova_rt_core_stamp.c")
    add_custom_command(
        OUTPUT "${_kova_sdk_core_stamp}"
        COMMAND "${Python3_EXECUTABLE}" -c
            "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('typedef int kova_runtime_sdk_core_stamp;\\n', encoding='utf-8')"
            "${_kova_sdk_core_stamp}"
        DEPENDS kova_rt_core "$<TARGET_FILE:kova_rt_core>"
        VERBATIM)
    target_sources(kova_runtime_sdk PRIVATE "${_kova_sdk_core_stamp}")
    set(_kova_sdk_merge_cmd
        COMMAND "${Python3_EXECUTABLE}" "${_kova_sdk_root}/scripts/package_sdk_runtime.py"
            "${CMAKE_BINARY_DIR}" "$<TARGET_FILE:kova_runtime_sdk>" "$<TARGET_FILE:kova_rt_core>")
endif()
set(_kova_sdk_pairing "${_kova_sdk_binary}/$<CONFIG>/KovaRuntimePairing.cmake")
set(_kova_sdk_byproducts "${_kova_sdk_stage}/kova/runtime_sdk.h")
foreach(_header IN LISTS _kova_sdk_headers)
    list(APPEND _kova_sdk_byproducts "${_kova_sdk_stage}/kova/runtime/${_header}")
endforeach()
add_custom_command(TARGET kova_runtime_sdk POST_BUILD
    ${_kova_sdk_merge_cmd}
    COMMAND "${CMAKE_COMMAND}"
        "-Darchive=$<TARGET_FILE:kova_runtime_sdk>"
        "-Darchive_name=$<TARGET_FILE_NAME:kova_runtime_sdk>"
        "-Dstage=${_kova_sdk_stage}" "-Dmanifest=${_kova_sdk_pairing}"
        -P "${_kova_sdk_binary}/pairing.cmake"
    BYPRODUCTS "${_kova_sdk_pairing}" ${_kova_sdk_byproducts}
    VERBATIM)
install(FILES "${_kova_sdk_pairing}"
    DESTINATION "${_kova_sdk_cmake_dir}" COMPONENT RuntimeSDK
    RENAME "KovaRuntimePairing-$<IF:$<BOOL:$<CONFIG>>,$<LOWER_CASE:$<CONFIG>>,noconfig>.cmake")

if(NOT CMAKE_CROSSCOMPILING)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_test(NAME kova_runtime_sdk_installed
        COMMAND "${Python3_EXECUTABLE}" "${_kova_sdk_root}/tests/dwu/021/run_tests.py"
            --build-dir "${CMAKE_BINARY_DIR}" --config "$<CONFIG>"
            --cmake "${CMAKE_COMMAND}" --cc "${CMAKE_C_COMPILER}"
            --arch "${CMAKE_OSX_ARCHITECTURES}"
            --sysroot "${CMAKE_OSX_SYSROOT}"
            --include-dir "${CMAKE_INSTALL_INCLUDEDIR}"
            --package-dir "${_kova_sdk_cmake_dir}"
            --archive-path "${CMAKE_INSTALL_LIBDIR}/$<TARGET_FILE_NAME:kova_runtime_sdk>")
    set_tests_properties(kova_runtime_sdk_installed PROPERTIES
        LABELS "runtime;sdk;dwu-021" TIMEOUT 120)
    add_test(NAME kova_runtime_sdk_pairing
        COMMAND "${Python3_EXECUTABLE}" -B "${_kova_sdk_root}/tests/dwu/021/test_pairing.py"
            --cmake "${CMAKE_COMMAND}" --cc "${CMAKE_C_COMPILER}"
            --arch "${CMAKE_OSX_ARCHITECTURES}" --sysroot "${CMAKE_OSX_SYSROOT}")
    set_tests_properties(kova_runtime_sdk_pairing PROPERTIES
        LABELS "runtime;sdk;dwu-021" TIMEOUT 120)
endif()
