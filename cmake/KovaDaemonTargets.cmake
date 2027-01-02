if(_keel_compiler_only)
    return()
endif()

# Build the native daemon on all supported compiler hosts. Its trusted UDS
# deployment mode is available where the POSIX obs transport is present.
if(UNIX OR WIN32)
    set(_keel_obsd_dir "${CMAKE_CURRENT_BINARY_DIR}/obsd-bin")
    set(_keel_obsd_exe "${_keel_obsd_dir}/kova-obsd${CMAKE_EXECUTABLE_SUFFIX}")
    set(KEEL_OBSD_EXECUTABLE "${CMAKE_CURRENT_BINARY_DIR}/kova-obsd${CMAKE_EXECUTABLE_SUFFIX}")
    add_custom_command(
        OUTPUT "${_keel_obsd_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_obsd_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_exe}" build "${_keel_obsd_entry}"
                "--link-lib=$<TARGET_FILE:kova_rt_obs_stub>" ${_keel_obsd_tls_args} -o "${_keel_obsd_exe}"
                "$<$<CONFIG:Debug>:--opt=0>$<$<NOT:$<CONFIG:Debug>>:--release>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS "${_keel_stage1_exe}" "${_keel_backend_rsp}" ${_keel_stage1_dll} ${_keel_bootstrap_source_deps}
            kova_rt kova_rt_compact kova_crypto_rt kova_rt_obs_stub kova_rt_core ${_keel_static_tls_inputs}
        JOB_POOL keel_stage1_compile
        VERBATIM
        COMMENT "Building the pure-Kova kova-obsd"
    )
    add_custom_target(kova-obsd ALL
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_obsd_exe}" "${KEEL_OBSD_EXECUTABLE}"
        DEPENDS "${_keel_obsd_exe}"
        VERBATIM
    )
    # Keep the historical build target spelling for benchmark callers.
    add_custom_target(keel-obsd)
    add_dependencies(keel-obsd kova-obsd)
    if(KEEL_PREBUILT_STAGE1_COMPILER)
        add_dependencies(kova-obsd kova)
    endif()
    install(PROGRAMS "${_keel_obsd_exe}" DESTINATION bin)
endif()

if(KOVA_BUILD_THIN_CLIENT AND CMAKE_C_COMPILER_LOADED)
    add_executable(kova_thin runtime/native/kova_thin_client.c)
    set_target_properties(kova_thin PROPERTIES
        OUTPUT_NAME kova-thin
        C_STANDARD 11
        C_STANDARD_REQUIRED ON
        C_EXTENSIONS OFF
    )
    if(MSVC)
        target_compile_options(kova_thin PRIVATE /W3 /utf-8)
    else()
        target_compile_options(kova_thin PRIVATE -Wall -Wextra -Werror -Wpedantic)
    endif()
    if(WIN32)
        target_compile_definitions(kova_thin PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX _CRT_SECURE_NO_WARNINGS)
        target_link_libraries(kova_thin PRIVATE ws2_32)
    endif()
    install(TARGETS kova_thin RUNTIME DESTINATION bin)
endif()

install(FILES "$<TARGET_FILE:kova_rt>" DESTINATION lib RENAME libkova_rt.a)
install(FILES "$<TARGET_FILE:kova_crypto_rt>" DESTINATION lib RENAME libkova_crypto_rt.a)
install(FILES "$<TARGET_FILE:kova_rt_compact>" DESTINATION lib RENAME libkova_rt_compact.a)
if(TARGET kova_rt_alloc_mimalloc)
    install(FILES "$<TARGET_FILE:kova_rt_alloc_mimalloc>" DESTINATION lib RENAME libkova_rt_alloc_mimalloc.a)
    install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/third_party/mimalloc/LICENSE" DESTINATION share/licenses RENAME mimalloc-LICENSE.txt)
endif()
install(FILES "$<TARGET_FILE:kova_rt_obs_stub>" DESTINATION lib RENAME libkova_rt_obs_stub.a)
if(_keel_wasm_archives)
    install(FILES ${_keel_wasm_archives} DESTINATION lib)
endif()
install(DIRECTORY std/ DESTINATION std)
install(DIRECTORY runtime/wasm runtime/web DESTINATION runtime)
set(_kova_std_index_script "${CMAKE_CURRENT_SOURCE_DIR}/scripts/generate_std_capability_index.py")
set(_kova_std_policy "${CMAKE_CURRENT_SOURCE_DIR}/contracts/std_core_manifest.json")
set(_kova_std_index_dir "${CMAKE_CURRENT_BINARY_DIR}/index")
set(_kova_std_index "${_kova_std_index_dir}/std_capability_index.json")
set(_kova_std_index_files "${_kova_std_index_dir}/std_capability_files.txt")
list(JOIN _kova_query_inputs "\n" _kova_std_index_sources)
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/kova_std_index_sources.txt"
    CONTENT "@_kova_std_index_sources@\n" @ONLY)
add_custom_command(OUTPUT "${_kova_std_index}" "${_kova_std_index_files}"
    COMMAND "${CMAKE_COMMAND}" -E env "KOVA_BIN=${_keel_stage1_exe}"
        "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
        "${Python3_EXECUTABLE}" "${_kova_std_index_script}" --out "${_kova_std_index_dir}"
    DEPENDS "${_keel_stage1_exe}" "${_kova_std_index_script}" "${_kova_std_policy}" ${_kova_query_inputs}
        scripts/std_visibility.py compiler/driver_std.kova
        scripts/audit_std_core_boundaries.py "${CMAKE_CURRENT_BINARY_DIR}/kova_std_index_sources.txt"
    JOB_POOL keel_stage1_compile
    VERBATIM
    COMMENT "Generating the offline std capability index")
add_custom_target(std-capability-index DEPENDS "${_kova_std_index}" "${_kova_std_index_files}")
add_dependencies(kova std-capability-index)
string(CONFIGURE [=[
    if(EXISTS "@_kova_std_index_files@")
        file(STRINGS "@_kova_std_index_files@" _index_files)
        foreach(_file IN LISTS _index_files)
            get_filename_component(_directory "${_file}" DIRECTORY)
            file(INSTALL DESTINATION "${CMAKE_INSTALL_PREFIX}/index/${_directory}"
                TYPE FILE FILES "@_kova_std_index_dir@/${_file}")
        endforeach()
    endif()
]=] _kova_std_index_install @ONLY)
install(CODE "${_kova_std_index_install}")

set(KOVA_STD_TARGETS "" CACHE STRING "Semicolon-separated target triples for std-precompile (default: host)")
set(_kova_std_targets ${KOVA_STD_TARGETS})
if(NOT _kova_std_targets)
    if(_keel_musl_triple)
        set(_kova_std_targets "${_keel_musl_triple}")
    elseif(APPLE)
        set(_kova_std_targets "${CMAKE_SYSTEM_PROCESSOR}-apple-darwin")
    elseif(CMAKE_C_COMPILER_TARGET)
        set(_kova_std_targets "${CMAKE_C_COMPILER_TARGET}")
    elseif(KEEL_WASM_CLANG)
        execute_process(COMMAND "${KEEL_WASM_CLANG}" -dumpmachine
            OUTPUT_VARIABLE _kova_std_targets OUTPUT_STRIP_TRAILING_WHITESPACE)
    endif()
endif()
set(_kova_std_sdk "${CMAKE_CURRENT_BINARY_DIR}/std-sdk")
set(_kova_std_precompile "${CMAKE_CURRENT_SOURCE_DIR}/scripts/precompile_std.py")
set(_kova_std_archives)
if(KEEL_WASM_AR AND KEEL_WASM_CLANG AND _kova_std_targets)
    list(REMOVE_DUPLICATES _kova_std_targets)
    foreach(triple IN LISTS _kova_std_targets)
        if(NOT triple MATCHES "^[A-Za-z0-9_]+(-[A-Za-z0-9_.]+)(-[A-Za-z0-9_.]+)+$")
            message(FATAL_ERROR "Invalid KOVA_STD_TARGETS triple: ${triple}")
        endif()
        set(archive "${_kova_std_sdk}/kova-std-${triple}.tar.gz")
        add_custom_command(OUTPUT "${archive}"
            BYPRODUCTS "${_kova_std_sdk}/std/cache/${triple}/packages.json"
            COMMAND "${Python3_EXECUTABLE}" "${_kova_std_precompile}"
                --out "${_kova_std_sdk}" --target "${triple}" --kova "${_keel_public_exe}"
                --ar "${KEEL_WASM_AR}" --clang "${KEEL_WASM_CLANG}" --index "${_kova_std_index_dir}"
            DEPENDS kova "${_keel_stage1_exe}" "${_kova_std_precompile}" "${_kova_std_index}" "${_kova_std_index_files}"
                ${_keel_std_sources} ${_keel_tier0_sources}
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            COMMENT "Precompiling std batteries for ${triple}"
            VERBATIM)
        list(APPEND _kova_std_archives "${archive}")
    endforeach()
    add_custom_target(std-precompile DEPENDS ${_kova_std_archives})
    install(DIRECTORY "${_kova_std_sdk}/std/cache/" DESTINATION std/cache OPTIONAL
        PATTERN ".*.lock" EXCLUDE)
endif()
install(DIRECTORY x/ DESTINATION x FILES_MATCHING PATTERN "*.kova")
install(DIRECTORY runtime/ DESTINATION runtime FILES_MATCHING PATTERN "*.kova" PATTERN "*.def")
install(DIRECTORY runtime/abi/include/kova/runtime DESTINATION include/kova)
if(_kova_seed_bitcode AND _kova_seed_cbpir)
    install(FILES "${_kova_seed_bitcode}" "${_kova_seed_cbpir}"
        "${_kova_seed_manifest}" DESTINATION bootstrap)
else()
    install(FILES "${_kova_seed_manifest}" DESTINATION bootstrap)
endif()
