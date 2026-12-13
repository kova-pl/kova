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

# Resolve the imported link closure as well as explicitly selected archives.
function(keel_toolchain_sdk_inputs result)
    set(queue ${ARGN})
    set(inputs "")
    foreach(directory IN LISTS LLVM_INCLUDE_DIRS LLD_INCLUDE_DIRS _keel_bridge_cxx_includes)
        if(NOT IS_DIRECTORY "${directory}")
            set(${result} "" PARENT_SCOPE)
            return()
        endif()
        # libc++ has extensionless headers. LLVM can ship symlinked header trees.
        file(GLOB_RECURSE headers FOLLOW_SYMLINKS CONFIGURE_DEPENDS "${directory}/*")
        list(APPEND inputs ${headers})
    endforeach()
    foreach(directory IN ITEMS "${LLVM_DIR}" "${LLD_DIR}")
        file(GLOB configs CONFIGURE_DEPENDS "${directory}/*.cmake")
        list(APPEND inputs ${configs})
    endforeach()

    set(visited "")
    while(queue)
        list(POP_FRONT queue library)
        if(library MATCHES "^\\$<(LINK_ONLY|TARGET_NAME_IF_EXISTS):([^<>]+)>$")
            set(library "${CMAKE_MATCH_2}")
        endif()
        if(library IN_LIST visited)
            continue()
        endif()
        list(APPEND visited "${library}")
        if(TARGET "${library}")
            get_target_property(imported "${library}" IMPORTED)
            if(NOT imported)
                set(${result} "" PARENT_SCOPE)
                return()
            endif()
            get_target_property(configs "${library}" IMPORTED_CONFIGURATIONS)
            set(properties IMPORTED_LOCATION IMPORTED_LINK_INTERFACE_LIBRARIES
                IMPORTED_LINK_DEPENDENT_LIBRARIES INTERFACE_LINK_LIBRARIES)
            foreach(config IN LISTS configs)
                list(APPEND properties IMPORTED_LOCATION_${config}
                    IMPORTED_LINK_INTERFACE_LIBRARIES_${config} IMPORTED_LINK_DEPENDENT_LIBRARIES_${config})
            endforeach()
            foreach(property IN LISTS properties)
                get_target_property(dependencies "${library}" "${property}")
                if(dependencies)
                    list(APPEND queue ${dependencies})
                endif()
            endforeach()
        elseif(IS_ABSOLUTE "${library}" AND EXISTS "${library}" AND NOT IS_DIRECTORY "${library}")
            list(APPEND inputs "${library}")
        elseif(library MATCHES "^(m|dl|pthread|rt|atomic|c\\+\\+)$")
            # Resolve host libraries in the selected sysroot or compiler search path.
            unset(_keel_sdk_host_library)
            unset(_keel_sdk_host_library CACHE)
            find_library(_keel_sdk_host_library NAMES "${library}"
                HINTS "${_keel_macos_sdk}/usr/lib" ${CMAKE_CXX_IMPLICIT_LINK_DIRECTORIES})
            if(_keel_sdk_host_library)
                list(APPEND inputs "${_keel_sdk_host_library}")
            elseif(APPLE AND library MATCHES "^(m|dl|pthread|rt)$" AND
                   EXISTS "${_keel_macos_sdk}/usr/lib/libSystem.tbd")
                list(APPEND inputs "${_keel_macos_sdk}/usr/lib/libSystem.tbd")
            else()
                set(${result} "" PARENT_SCOPE)
                return()
            endif()
            unset(_keel_sdk_host_library CACHE)
        elseif(NOT library STREQUAL "-pthread")
            # An unresolved link expression does not qualify for automatic reuse.
            message(STATUS "Kova toolchain cache disabled for unresolved link input: ${library}")
            set(${result} "" PARENT_SCOPE)
            return()
        endif()
    endwhile()
    set(${result} "${inputs}" PARENT_SCOPE)
endfunction()

function(keel_toolchain_cache kind filename language)
    cmake_parse_arguments(CACHE "FINGERPRINT_ONLY" "" "INPUTS;OPTIONS" ${ARGN})
    set(inputs "")
    foreach(input IN ITEMS ${CACHE_INPUTS} "${CMAKE_CURRENT_FUNCTION_LIST_FILE}" "${_keel_toolchain_cache_script}")
        # A file can be reached through both LLVM's include directory and
        # an SDK-relative libc++ include path. Ninja collapses ".." in both.
        cmake_path(NORMAL_PATH input OUTPUT_VARIABLE normalized)
        list(APPEND inputs "${normalized}")
    endforeach()
    list(REMOVE_DUPLICATES inputs)
    list(SORT inputs)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${inputs})

    string(TOUPPER "${CMAKE_BUILD_TYPE}" config)
    set(fingerprint "${kind}\n${filename}\n")
    foreach(option IN LISTS CACHE_OPTIONS)
        string(REPLACE "${CMAKE_SOURCE_DIR}/" "<source>/" option "${option}")
        string(APPEND fingerprint "${option}\n")
    endforeach()
    foreach(variable IN ITEMS CMAKE_SYSTEM_NAME CMAKE_SYSTEM_PROCESSOR CMAKE_OSX_ARCHITECTURES
            CMAKE_OSX_DEPLOYMENT_TARGET CMAKE_OSX_SYSROOT CMAKE_SYSROOT
            CMAKE_SYSROOT_COMPILE CMAKE_SYSROOT_LINK CMAKE_BUILD_TYPE
            CMAKE_${language}_COMPILER CMAKE_${language}_COMPILER_ID
            CMAKE_${language}_COMPILER_VERSION CMAKE_${language}_COMPILER_TARGET
            CMAKE_${language}_COMPILER_EXTERNAL_TOOLCHAIN CMAKE_${language}_STANDARD
            CMAKE_${language}_FLAGS CMAKE_${language}_FLAGS_${config}
            CMAKE_${language}_STANDARD_LIBRARIES
            CMAKE_EXE_LINKER_FLAGS CMAKE_EXE_LINKER_FLAGS_${config}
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
    set(entries "")
    foreach(input IN LISTS inputs)
        file(RELATIVE_PATH relative "${CMAKE_SOURCE_DIR}" "${input}")
        if(relative MATCHES "^\\.\\.(/|$)")
            set(identity "${input}")
        else()
            set(identity "<source>/${relative}")
        endif()
        file(SHA256 "${input}" digest)
        list(APPEND entries "${identity}\t${digest}")
        string(APPEND manifest "${digest}\t${input}\n")
    endforeach()
    list(SORT entries)
    string(JOIN "\n" input_fingerprint ${entries})
    string(APPEND fingerprint "${input_fingerprint}")
    string(SHA256 key "${fingerprint}")
    set(_keel_${kind}_cache_key "${key}" PARENT_SCOPE)
    if(CACHE_FINGERPRINT_ONLY)
        return()
    endif()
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
