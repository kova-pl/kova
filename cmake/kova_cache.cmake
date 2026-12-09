# Use a cache directory produced for the same target, toolchain and build type.
set(KEEL_PREBUILT_RUNTIME_DIR "" CACHE PATH
    "Directory containing prebuilt native runtime archives and optional Wasm packs")
set(KEEL_PREBUILT_STAGE1_COMPILER "" CACHE FILEPATH
    "Existing Stage-1 executable to publish directly without self-compilation")
option(KEEL_USE_CCACHE "Auto-detect sccache or ccache for C and C++ compilation" OFF)

function(keel_enable_compiler_cache)
    if(KEEL_USE_CCACHE)
        find_program(_keel_compiler_cache NAMES sccache ccache)
        if(_keel_compiler_cache)
            foreach(lang IN ITEMS C CXX)
                if(NOT DEFINED CMAKE_${lang}_COMPILER_LAUNCHER)
                    set(CMAKE_${lang}_COMPILER_LAUNCHER "${_keel_compiler_cache}" PARENT_SCOPE)
                endif()
            endforeach()
        endif()
    endif()
endfunction()

function(keel_stage_cached_file source destination)
    if(NOT source STREQUAL destination)
        add_custom_command(OUTPUT "${destination}"
            COMMAND "${CMAKE_COMMAND}" -E copy "${source}" "${destination}"
            DEPENDS "${source}" ${ARGN}
            VERBATIM)
    endif()
endfunction()

function(keel_import_runtime_archives)
    if(NOT IS_DIRECTORY "${KEEL_PREBUILT_RUNTIME_DIR}")
        message(FATAL_ERROR
            "KEEL_PREBUILT_RUNTIME_DIR is not a directory: ${KEEL_PREBUILT_RUNTIME_DIR}")
    endif()
    set(required keel_rt keel_rt_sys keel_rt_compact keel_crypto_rt keel_rt_obs_stub)
    set(staged "")
    set(imported "")
    foreach(target IN ITEMS ${required} keel_rt_core)
        set(filename "${CMAKE_STATIC_LIBRARY_PREFIX}${target}${CMAKE_STATIC_LIBRARY_SUFFIX}")
        set(source "")
        foreach(candidate IN ITEMS "${filename}" "lib${target}.a" "${target}.lib")
            set(path "${KEEL_PREBUILT_RUNTIME_DIR}/${candidate}")
            if(EXISTS "${path}" AND NOT IS_DIRECTORY "${path}")
                set(source "${path}")
                break()
            endif()
        endforeach()
        if(NOT source)
            if(target IN_LIST required)
                message(FATAL_ERROR
                    "KEEL_PREBUILT_RUNTIME_DIR is missing ${filename}: ${KEEL_PREBUILT_RUNTIME_DIR}")
            endif()
            continue()
        endif()

        # The compiler also discovers these archives beside its public executable.
        set(destination "${CMAKE_CURRENT_BINARY_DIR}/${filename}")
        keel_stage_cached_file("${source}" "${destination}")
        list(APPEND staged "${destination}")
        list(APPEND imported "${target}")
        add_library(${target} STATIC IMPORTED GLOBAL)
        set_target_properties(${target} PROPERTIES
            IMPORTED_LOCATION "${destination}"
            INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include")
    endforeach()
    add_custom_target(keel_prebuilt_runtime ALL DEPENDS ${staged})
    foreach(target IN LISTS imported)
        add_dependencies(${target} keel_prebuilt_runtime)
    endforeach()
endfunction()

function(keel_stage_cached_wasm_archives result)
    file(GLOB packs LIST_DIRECTORIES FALSE CONFIGURE_DEPENDS
        "${KEEL_PREBUILT_RUNTIME_DIR}/libkeel_rt_*_wasm32*.a"
        "${KEEL_PREBUILT_RUNTIME_DIR}/libkeel_rt_*_wasm64*.a"
        "${KEEL_PREBUILT_RUNTIME_DIR}/libkeel_rt_wasip2.a")
    set(staged "")
    foreach(source IN LISTS packs)
        get_filename_component(filename "${source}" NAME)
        set(destination "${CMAKE_CURRENT_BINARY_DIR}/${filename}")
        keel_stage_cached_file("${source}" "${destination}")
        list(APPEND staged "${destination}")
    endforeach()
    # Register the platform's Wasm tests when its cached pack set is complete.
    foreach(arch IN ITEMS wasm32 wasm64)
        set(complete TRUE)
        foreach(pack IN ITEMS micro gc collections bytes err json debug task math core trace)
            if(NOT "${CMAKE_CURRENT_BINARY_DIR}/libkeel_rt_${pack}_${arch}.a" IN_LIST staged)
                set(complete FALSE)
            endif()
        endforeach()
        foreach(pack IN ITEMS micro gc collections bytes err json debug task math)
            if(NOT "${CMAKE_CURRENT_BINARY_DIR}/libkeel_rt_${pack}_${arch}_pic.a" IN_LIST staged)
                set(complete FALSE)
            endif()
        endforeach()
        set(KEEL_HAS_RUNTIME_${arch} "${complete}" PARENT_SCOPE)
    endforeach()
    if("${CMAKE_CURRENT_BINARY_DIR}/libkeel_rt_wasip2.a" IN_LIST staged)
        set(KEEL_HAS_RUNTIME_wasip2 TRUE PARENT_SCOPE)
    endif()
    set(${result} "${staged}" PARENT_SCOPE)
endfunction()
