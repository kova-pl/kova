# The bridge header is the complete export surface on all three hosts.
function(keel_configure_shared_llvm_bridge)
    set(exports "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/keel_llvm_bridge")
    if(APPLE)
        set_target_properties(keel_llvm_bridge PROPERTIES
            MACOSX_RPATH ON INSTALL_NAME_DIR "@rpath" BUILD_WITH_INSTALL_NAME_DIR ON)
        target_link_options(keel_llvm_bridge PRIVATE
            "LINKER:-exported_symbols_list,${exports}.exports" "LINKER:-dead_strip")
        set_property(TARGET keel_llvm_bridge APPEND PROPERTY LINK_DEPENDS "${exports}.exports")

        list(GET LLVM_LIBRARY_DIRS 0 sdk_lib)
        if(EXISTS "${sdk_lib}/libc++.a" AND EXISTS "${sdk_lib}/libc++abi.a")
            target_compile_options(keel_llvm_bridge PRIVATE -nostdinc++)
            target_include_directories(keel_llvm_bridge SYSTEM PRIVATE "${sdk_lib}/../include/c++/v1")
            target_link_options(keel_llvm_bridge PRIVATE -nostdlib++)
            target_link_libraries(keel_llvm_bridge PRIVATE "${sdk_lib}/libc++.a" "${sdk_lib}/libc++abi.a")
        else()
            target_link_libraries(keel_llvm_bridge PRIVATE c++)
        endif()
    elseif(WIN32)
        set_property(TARGET keel_llvm_bridge PROPERTY WINDOWS_EXPORT_ALL_SYMBOLS OFF)
        target_sources(keel_llvm_bridge PRIVATE "${exports}.def")
        set_property(TARGET keel_llvm_bridge APPEND PROPERTY LINK_DEPENDS "${exports}.def")
    else()
        target_link_options(keel_llvm_bridge PRIVATE "LINKER:--version-script=${exports}.map")
        set_property(TARGET keel_llvm_bridge APPEND PROPERTY LINK_DEPENDS "${exports}.map")
    endif()
endfunction()

function(keel_import_shared_llvm_bridge)
    set(filename "${CMAKE_SHARED_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
    if(NOT EXISTS "${KEEL_PREBUILT_LLVM_BRIDGE}" OR IS_DIRECTORY "${KEEL_PREBUILT_LLVM_BRIDGE}")
        message(FATAL_ERROR "KEEL_PREBUILT_LLVM_BRIDGE must point to a shared bridge library")
    endif()
    set(library "${CMAKE_CURRENT_BINARY_DIR}/${filename}")
    keel_stage_cached_file("${KEEL_PREBUILT_LLVM_BRIDGE}" "${library}")
    set(files "${library}")

    add_library(keel_llvm_bridge SHARED IMPORTED)
    set_target_properties(keel_llvm_bridge PROPERTIES
        IMPORTED_LOCATION "${library}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge")
    if(WIN32)
        if(NOT EXISTS "${KEEL_PREBUILT_LLVM_BRIDGE_IMPLIB}" OR IS_DIRECTORY "${KEEL_PREBUILT_LLVM_BRIDGE_IMPLIB}")
            message(FATAL_ERROR "KEEL_PREBUILT_LLVM_BRIDGE_IMPLIB must point to the shared bridge import library")
        endif()
        set(implib "${CMAKE_CURRENT_BINARY_DIR}/keel_llvm_bridge.lib")
        keel_stage_cached_file("${KEEL_PREBUILT_LLVM_BRIDGE_IMPLIB}" "${implib}")
        list(APPEND files "${implib}")
        set_target_properties(keel_llvm_bridge PROPERTIES IMPORTED_IMPLIB "${implib}")
    elseif(APPLE)
        set_target_properties(keel_llvm_bridge PROPERTIES IMPORTED_SONAME "@rpath/${filename}")
    else()
        set_target_properties(keel_llvm_bridge PROPERTIES IMPORTED_SONAME "${filename}")
    endif()
    add_custom_target(keel_prebuilt_shared_bridge DEPENDS ${files})
    add_dependencies(keel_llvm_bridge keel_prebuilt_shared_bridge)
endfunction()

function(keel_apply_shared_bridge_rpath target)
    if(APPLE)
        set(origin "@loader_path")
    else()
        set(origin "$ORIGIN")
    endif()
    # Use the same relative paths for built and imported bridges.
    set_target_properties(${target} PROPERTIES
        BUILD_WITH_INSTALL_RPATH TRUE INSTALL_RPATH "${origin};${origin}/..")
endfunction()

function(keel_stage_shared_bridge result directory)
    set(${result} "" PARENT_SCOPE)
    if(WIN32 AND KEEL_SHARED_LLVM_BRIDGE AND TARGET keel_llvm_bridge)
        set(dll "${directory}/keel_llvm_bridge.dll")
        add_custom_command(OUTPUT "${dll}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
            COMMAND "${CMAKE_COMMAND}" -E copy "$<TARGET_FILE:keel_llvm_bridge>" "${dll}"
            DEPENDS keel_llvm_bridge "$<TARGET_FILE:keel_llvm_bridge>"
            VERBATIM)
        set(${result} "${dll}" PARENT_SCOPE)
    endif()
endfunction()
