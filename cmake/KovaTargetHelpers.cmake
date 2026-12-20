# Keep runtime lookup independent of cache publication and output placement.
if(_keel_selected_bridge_dir)
    set(_keel_bridge_rpath_dir "${_keel_selected_bridge_dir}")
elseif(KEEL_SHARED_LLVM_BRIDGE AND UNIX)
    set(_keel_bridge_rpath_dir "${CMAKE_CURRENT_BINARY_DIR}")
endif()

function(keel_apply_rpath target)
    if(KEEL_SHARED_LLVM_BRIDGE AND UNIX)
        keel_apply_shared_bridge_rpath(${target})
    elseif(NOT KEEL_LAZY_LLVM_BRIDGE AND _keel_rpaths AND UNIX)
        set_target_properties(${target} PROPERTIES
            BUILD_RPATH "${_keel_rpaths}"
            INSTALL_RPATH "${_keel_rpaths}"
        )
    endif()
endfunction()

function(keel_apply_host_link_options target)
    if(APPLE)
        target_link_options(${target} PRIVATE -Wl,-stack_size,0x2000000)
    endif()
    if(NOT KOVA_STATIC_TOOLCHAIN)
        keel_apply_rpath(${target})
    elseif(UNIX)
        list(GET LLVM_LIBRARY_DIRS 0 libdir)
        set(archives "${libdir}/libc++.a" "${libdir}/libc++abi.a")
        if(APPLE)
            # Keep static C++ definitions from interposing on macOS 26+ typed
            # allocation. gen_backend_rsp.py carries these pairs into both
            # embedded LLD response files from the kova-seed-boot link line.
            target_link_options(${target} PRIVATE -Wl,-dead_strip
                "-Wl,-unexported_symbol,__Z*"
                "-Wl,-unexported_symbol,___cxa_*"
                "-Wl,-unexported_symbol,___gxx_*")
        else()
            list(APPEND archives "${libdir}/libunwind.a")
            target_link_options(${target} PRIVATE -Wl,--gc-sections)
        endif()
        foreach(archive IN LISTS archives)
            if(NOT EXISTS "${archive}")
                message(FATAL_ERROR "Static LLVM SDK is missing ${archive}")
            endif()
        endforeach()
        target_link_options(${target} PRIVATE -nostdlib++)
        target_link_libraries(${target} PRIVATE ${archives})
    endif()
endfunction()


