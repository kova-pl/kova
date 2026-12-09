# Only local single-config builds use the automatic cache. Explicit prebuilt
# inputs continue to use their existing validation and staging rules.
set(_keel_default_cache_dir "$ENV{KOVA_CACHE_DIR}")
if(NOT _keel_default_cache_dir)
    set(_keel_default_cache_dir "$ENV{HOME}/.cache/kova")
endif()
set(KOVA_CACHE_DIR "${_keel_default_cache_dir}" CACHE PATH "Root of the Kova build cache")
if(NOT KOVA_CACHE_DIR)
    set(KOVA_CACHE_DIR "${_keel_default_cache_dir}")
endif()
get_filename_component(KOVA_CACHE_DIR "${KOVA_CACHE_DIR}" ABSOLUTE BASE_DIR "${CMAKE_BINARY_DIR}")
set(_keel_toolchain_cache_script "${CMAKE_CURRENT_LIST_DIR}/../scripts/toolchain_cache.py")

function(keel_toolchain_cache kind filename language)
    cmake_parse_arguments(CACHE "" "" "INPUTS;OPTIONS" ${ARGN})
    set(inputs ${CACHE_INPUTS} "${CMAKE_CURRENT_FUNCTION_LIST_FILE}" "${_keel_toolchain_cache_script}")
    list(REMOVE_DUPLICATES inputs)
    list(SORT inputs)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${inputs})

    string(TOUPPER "${CMAKE_BUILD_TYPE}" config)
    set(fingerprint "${kind}\n${filename}\n${CACHE_OPTIONS}\n")
    foreach(variable IN ITEMS CMAKE_SYSTEM_NAME CMAKE_SYSTEM_PROCESSOR CMAKE_OSX_ARCHITECTURES
            CMAKE_OSX_DEPLOYMENT_TARGET CMAKE_OSX_SYSROOT CMAKE_SYSROOT
            CMAKE_SYSROOT_COMPILE CMAKE_SYSROOT_LINK CMAKE_BUILD_TYPE
            CMAKE_${language}_COMPILER CMAKE_${language}_COMPILER_ID
            CMAKE_${language}_COMPILER_VERSION CMAKE_${language}_COMPILER_TARGET
            CMAKE_${language}_COMPILER_EXTERNAL_TOOLCHAIN CMAKE_${language}_STANDARD
            CMAKE_${language}_FLAGS CMAKE_${language}_FLAGS_${config}
            CMAKE_LINKER CMAKE_SHARED_LINKER_FLAGS CMAKE_SHARED_LINKER_FLAGS_${config}
            CMAKE_AR CMAKE_RANLIB CMAKE_STATIC_LINKER_FLAGS CMAKE_STATIC_LINKER_FLAGS_${config}
            CMAKE_POSITION_INDEPENDENT_CODE CMAKE_INTERPROCEDURAL_OPTIMIZATION
            CMAKE_INTERPROCEDURAL_OPTIMIZATION_${config})
        # Swarm supplies checkout-relative debug/source mappings. Normalize
        # their source prefixes so identical builds in sibling checkouts share.
        set(value "${${variable}}")
        foreach(mapping IN ITEMS -ffile-prefix-map -fdebug-prefix-map -fmacro-prefix-map)
            string(REPLACE "${mapping}=${CMAKE_SOURCE_DIR}/" "${mapping}=<source>/"
                value "${value}")
            string(REPLACE "${mapping}=${CMAKE_SOURCE_DIR}=" "${mapping}=<source>="
                value "${value}")
        endforeach()
        string(APPEND fingerprint "${variable}=${value}\n")
    endforeach()
    set(manifest "")
    foreach(input IN LISTS inputs)
        file(RELATIVE_PATH relative "${CMAKE_SOURCE_DIR}" "${input}")
        file(SHA256 "${input}" digest)
        string(APPEND fingerprint "${digest}\t${relative}\n")
        string(APPEND manifest "${digest}\t${input}\n")
    endforeach()
    string(SHA256 key "${fingerprint}")
    set(entry "${KOVA_CACHE_DIR}/toolchains/${kind}/${key}")
    set(receipt "${entry}/metadata.json")
    set(artifact "${entry}/${filename}")
    set(hit FALSE)
    if(EXISTS "${receipt}" OR EXISTS "${artifact}")
        execute_process(COMMAND "${Python3_EXECUTABLE}" "${_keel_toolchain_cache_script}"
            check "${artifact}" COMMAND_ERROR_IS_FATAL ANY)
        set(hit TRUE)
        message(STATUS "Kova toolchain cache hit (${kind}): ${key}")
    else()
        message(STATUS "Kova toolchain cache miss (${kind}): ${key}")
    endif()
    set(manifest_file "${CMAKE_CURRENT_BINARY_DIR}/${kind}.cache-inputs")
    file(CONFIGURE OUTPUT "${manifest_file}" CONTENT "${key}\n${manifest}" @ONLY)
    set(_keel_${kind}_cache_hit "${hit}" PARENT_SCOPE)
    set(_keel_${kind}_cache_artifact "${artifact}" PARENT_SCOPE)
    set(_keel_${kind}_cache_manifest "${manifest_file}" PARENT_SCOPE)
    set(_keel_${kind}_cache_key "${key}" PARENT_SCOPE)
endfunction()

function(keel_publish_toolchain_cache target kind)
    # Force a new archive/link if CMake selects a different key but the
    # target's output filename is fixed (the runtime archive).
    set_property(TARGET ${target} APPEND PROPERTY LINK_DEPENDS "${_keel_${kind}_cache_manifest}")
    add_custom_command(TARGET ${target} POST_BUILD
        COMMAND "${Python3_EXECUTABLE}" "${_keel_toolchain_cache_script}" publish
            "${_keel_${kind}_cache_artifact}" "$<TARGET_FILE:${target}>"
            "${_keel_${kind}_cache_manifest}"
        VERBATIM)
endfunction()
