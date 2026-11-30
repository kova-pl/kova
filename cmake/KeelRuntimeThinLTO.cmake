# RFC-0014 (KOV-23 / Issue #102): Hermetic Clang-23 FatLTO Runtime, Cross-C-ABI ThinLTO & Compact Unwind
# Minimal integration hooks for CMakeLists.txt:
#   include(cmake/KeelRuntimeThinLTO.cmake)
#   keel_configure_runtime_unwind_and_fatlto(keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)

option(KEEL_REQUIRE_FATLTO_RT "Require hermetic Clang-23 FatLTO runtime archives (enabled in release dist CI)" OFF)
option(KEEL_ENABLE_FATLTO_RT "Build hot runtime kernel with hermetic Clang-23 -flto=thin -ffat-lto-objects" ON)

set(KEEL_RT_HOT_BASENAMES
    rt_mem_arena.c
    rt_mem_island.c
    rt_types_core.c
    rt_bytes.c
    rt_collections.c
    rt_sync.c
    rt_stackless.c
)

set(KEEL_RT_SYS_COLD_BASENAMES
    rt_io.c
    rt_net_public.c
    rt_http_tls.c
    rt_tls_dyn.c
    rt_fs.c
    rt_sql.c
    rt_debug.c
    rt_os_crypto.c
)

set(KEEL_HERMETIC_CLANG_MATCHED FALSE)
if(KEEL_ENABLE_FATLTO_RT AND DEFINED LLVM_TOOLS_BINARY_DIR)
    find_program(KEEL_HERMETIC_CLANG23
        NAMES "clang-${LLVM_VERSION_MAJOR}" clang-23 clang
        PATHS "${LLVM_TOOLS_BINARY_DIR}"
        NO_DEFAULT_PATH
    )
    if(KEEL_HERMETIC_CLANG23)
        execute_process(
            COMMAND "${KEEL_HERMETIC_CLANG23}" --version
            OUTPUT_VARIABLE _keel_clang_ver_out
            ERROR_QUIET
            OUTPUT_STRIP_TRAILING_WHITESPACE
        )
        if(_keel_clang_ver_out MATCHES "clang version ${LLVM_VERSION_MAJOR}\\.")
            set(KEEL_HERMETIC_CLANG_MATCHED TRUE)
            message(STATUS "[RFC-0014] Matched hermetic Clang ${LLVM_VERSION_MAJOR} for FatLTO runtime: ${KEEL_HERMETIC_CLANG23}")
        endif()
    endif()
endif()

if(KEEL_REQUIRE_FATLTO_RT AND NOT KEEL_HERMETIC_CLANG_MATCHED)
    message(FATAL_ERROR "[RFC-0014] KEEL_REQUIRE_FATLTO_RT=ON requires Clang ${LLVM_VERSION_MAJOR} in ${LLVM_TOOLS_BINARY_DIR}")
elseif(KEEL_ENABLE_FATLTO_RT AND NOT KEEL_HERMETIC_CLANG_MATCHED)
    message(STATUS "[RFC-0014] Hermetic Clang-${LLVM_VERSION_MAJOR} not active for C target; falling back to native .o runtime archive")
endif()

function(keel_configure_runtime_unwind_and_fatlto rt_core_target rt_sys_target rt_compact_target)
    foreach(_tgt IN ITEMS ${rt_core_target} ${rt_sys_target} ${rt_compact_target})
        if(TARGET ${_tgt})
            get_target_property(_existing_opts ${_tgt} COMPILE_OPTIONS)
            if(_existing_opts)
                list(REMOVE_ITEM _existing_opts "-fexceptions")
                set_target_properties(${_tgt} PROPERTIES COMPILE_OPTIONS "${_existing_opts}")
            endif()
            target_compile_options(${_tgt} PRIVATE
                -fno-exceptions
                -ffunction-sections
                -fdata-sections
            )
        endif()
    endforeach()

    # Compact release runtime: zero .eh_frame, non-leaf frame pointers for Crash Packet v2,
    # and strip static allocation tracking table (eliminating 352 KiB .bss footprint, Issue #92).
    if(TARGET ${rt_compact_target})
        target_compile_options(${rt_compact_target} PRIVATE
            -fno-unwind-tables
            -fno-asynchronous-unwind-tables
            -fno-omit-frame-pointer
        )
        if(CMAKE_C_COMPILER_ID MATCHES "Clang")
            target_compile_options(${rt_compact_target} PRIVATE -mno-omit-leaf-frame-pointer)
        endif()
        target_compile_definitions(${rt_compact_target} PRIVATE KEEL_DISABLE_STATIC_ALLOC_TRACK=1)
    endif()

    # Apply FatLTO flags only when CMAKE_C_COMPILER is Clang matching LLVM_VERSION_MAJOR.
    if(KEEL_HERMETIC_CLANG_MATCHED AND CMAKE_C_COMPILER_ID MATCHES "Clang" AND
       CMAKE_C_COMPILER_VERSION VERSION_GREATER_EQUAL "${LLVM_VERSION_MAJOR}.0" AND
       CMAKE_C_COMPILER_VERSION VERSION_LESS "$<MATH:EXPR,${LLVM_VERSION_MAJOR}+1>.0")
        foreach(_hot_tgt IN ITEMS ${rt_core_target} ${rt_compact_target})
            if(TARGET ${_hot_tgt})
                get_target_property(_srcs ${_hot_tgt} SOURCES)
                foreach(_src IN LISTS _srcs)
                    get_filename_component(_base "${_src}" NAME)
                    if(_base IN_LIST KEEL_RT_HOT_BASENAMES)
                        set_property(SOURCE "${_src}" APPEND PROPERTY COMPILE_OPTIONS
                            "-flto=thin" "-ffat-lto-objects")
                    elseif(_base STREQUAL "rt_wasm_core.c")
                        # Freestanding late-libcall barrier (RFC-0014 §6.2): never emit into .llvm.lto
                        set_property(SOURCE "${_src}" APPEND PROPERTY COMPILE_OPTIONS "-fno-builtin")
                    endif()
                endforeach()
            endif()
        endforeach()
    endif()
endfunction()

if(TARGET keel_codegen AND NOT TARGET keelc_runtime_thinlto_unwind_tests)
    add_executable(keelc_runtime_thinlto_unwind_tests tests/test_runtime_thinlto_unwind.cpp)
    target_link_libraries(keelc_runtime_thinlto_unwind_tests PRIVATE keel_codegen)
    target_include_directories(keelc_runtime_thinlto_unwind_tests SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(COMMAND keel_enable_warnings)
        keel_enable_warnings(keelc_runtime_thinlto_unwind_tests)
    endif()
    if(COMMAND keel_apply_rpath)
        keel_apply_rpath(keelc_runtime_thinlto_unwind_tests)
    endif()
    add_test(NAME keelc_runtime_thinlto_unwind_tests COMMAND keelc_runtime_thinlto_unwind_tests)
endif()
