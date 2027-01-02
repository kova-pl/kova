# LLVM/LLD are used through the native bridge.
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND ${LLVM_DEFINITIONS})
if(APPLE)
    set(_keel_macos_sdk "${CMAKE_OSX_SYSROOT}")
    if(NOT _keel_macos_sdk)
        execute_process(
            COMMAND xcrun --show-sdk-path
            OUTPUT_VARIABLE _keel_macos_sdk
            OUTPUT_STRIP_TRAILING_WHITESPACE
            ERROR_QUIET
        )
    endif()
endif()

# Select host platform LLD driver library
if(NOT _keel_prebuilt_shared_bridge)
if(APPLE)
    set(_keel_lld_driver_target lldMachO)
    set(_keel_lld_driver_static liblldMachO.a)
elseif(WIN32)
    set(_keel_lld_driver_target lldCOFF)
    set(_keel_lld_driver_static lldCOFF)
else()
    set(_keel_lld_driver_target lldELF)
    set(_keel_lld_driver_static liblldELF.a)
endif()

option(KEEL_LINK_LLVM_DYLIB
    "Link against shared libLLVM instead of static LLVM archives for fast local builds (default OFF keeps static release builds)"
    OFF)

set(_keel_rpaths "")
if(_keel_auto_lazy_bridge AND UNIX AND NOT WIN32
   AND NOT KOVA_STATIC_TOOLCHAIN AND NOT KEEL_SHARED_LLVM_BRIDGE
   AND NOT _keel_compiler_only AND NOT KEEL_PREBUILT_LLVM_BRIDGE
   AND (_keel_lld_is_shared OR KEEL_LINK_LLVM_DYLIB))
    set(KEEL_LAZY_LLVM_BRIDGE ON)
endif()
if(KEEL_LAZY_LLVM_BRIDGE AND (WIN32 OR KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE
                              OR _keel_compiler_only OR KEEL_PREBUILT_LLVM_BRIDGE))
    set(KEEL_LAZY_LLVM_BRIDGE OFF)
endif()
if(KEEL_LAZY_LLVM_BRIDGE)
    message(STATUS "Lazy LLVM/LLD bridge enabled (dlopen libkova_llvm_bridge)")
endif()
if(KEEL_SHARED_LLVM_BRIDGE AND (_keel_lld_is_shared OR KEEL_LINK_LLVM_DYLIB))
    message(FATAL_ERROR "KEEL_SHARED_LLVM_BRIDGE requires static LLVM and LLD libraries")
endif()
if(_keel_lld_is_shared)
    # Match shared LLD with shared libLLVM to avoid duplicate cl::opt registration
    if(TARGET LLVM)
        set(_keel_llvm_link_libs LLVM)
    else()
        find_library(_keel_llvm_dylib NAMES LLVM LLVM-23 PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        set(_keel_llvm_link_libs ${_keel_llvm_dylib})
    endif()
    set(_keel_llvm_toolchain_libs
        ${_keel_lld_driver_target}
        lldWasm
        lldCommon
        ${_keel_llvm_link_libs}
    )
    get_target_property(_lld_loc lldCommon IMPORTED_LOCATION_RELEASE)
    if(NOT _lld_loc)
        get_target_property(_lld_loc lldCommon IMPORTED_LOCATION)
    endif()
    if(_lld_loc)
        get_filename_component(_lld_lib_dir "${_lld_loc}" DIRECTORY)
        list(APPEND _keel_rpaths "${_lld_lib_dir}")
    endif()
    list(APPEND _keel_rpaths ${LLVM_LIBRARY_DIRS})
else()
    if(KEEL_LINK_LLVM_DYLIB AND NOT WIN32)
        if(TARGET LLVM)
            set(keel_llvm_libs LLVM)
        else()
            find_library(_keel_llvm_dylib NAMES LLVM-${LLVM_VERSION_MAJOR} LLVM PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
            set(keel_llvm_libs ${_keel_llvm_dylib})
        endif()
        if(TARGET ZLIB::ZLIB)
            list(APPEND keel_llvm_libs ZLIB::ZLIB)
        endif()
        if(TARGET zstd::libzstd_shared)
            list(APPEND keel_llvm_libs zstd::libzstd_shared)
        elseif(TARGET zstd::libzstd_static)
            list(APPEND keel_llvm_libs zstd::libzstd_static)
        endif()
        list(APPEND _keel_rpaths ${LLVM_LIBRARY_DIRS})
    else()
        # Note: distro static liblldELF.a calls llvm::InitializeAllTargets() for LTO,
        # so default to ${LLVM_TARGETS_TO_BUILD}; custom single-arch LLVM/LLD builds
        # can override -DKEEL_LLVM_TARGETS=X86 (or AArch64).
        if(NOT (KEEL_LLVM_RELEASE AND CMAKE_BUILD_TYPE STREQUAL "Release"))
            set(KEEL_LLVM_TARGETS "${LLVM_TARGETS_TO_BUILD}" CACHE STRING
                "LLVM target components linked into the static bridge")
        endif()
        set(_keel_llvm_components
            core ${KEEL_LLVM_TARGETS} support target targetparser mc object bitwriter
            lto demangle option debuginfodwarf binaryformat remarks passes symbolize
        )
        # Linking lldCOFF by archive path bypasses its imported target dependencies.
        if(WIN32)
            list(APPEND _keel_llvm_components libdriver windowsdriver windowsmanifest)
        endif()
        if("LLVMDTLTO" IN_LIST LLVM_AVAILABLE_LIBS OR "dtlto" IN_LIST LLVM_AVAILABLE_LIBS)
            list(APPEND _keel_llvm_components dtlto)
        endif()
        llvm_map_components_to_libnames(keel_llvm_libs ${_keel_llvm_components})
    endif()

    find_library(KEEL_LLD_DRIVER_STATIC NAMES ${_keel_lld_driver_static} PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    find_library(KEEL_LLD_COMMON_STATIC NAMES liblldCommon.a lldCommon.lib PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    find_library(KEEL_LLD_WASM_STATIC NAMES liblldWasm.a lldWasm.lib PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH)
    if(KEEL_LLD_DRIVER_STATIC AND KEEL_LLD_COMMON_STATIC AND KEEL_LLD_WASM_STATIC)
        set(_keel_llvm_toolchain_libs
            ${KEEL_LLD_DRIVER_STATIC}
            ${KEEL_LLD_WASM_STATIC}
            ${KEEL_LLD_COMMON_STATIC}
            ${keel_llvm_libs}
        )
    elseif(TARGET ${_keel_lld_driver_target} AND TARGET lldCommon AND TARGET lldWasm)
        set(_keel_llvm_toolchain_libs
            ${_keel_lld_driver_target}
            lldWasm
            lldCommon
            ${keel_llvm_libs}
        )
    else()
        find_library(KEEL_LLD_DRIVER_FALLBACK NAMES ${_keel_lld_driver_static} ${_keel_lld_driver_target} PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_WASM_FALLBACK NAMES lldWasm PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        find_library(KEEL_LLD_COMMON_FALLBACK NAMES liblldCommon.a lldCommon PATHS ${LLVM_LIBRARY_DIRS} REQUIRED)
        set(_keel_llvm_toolchain_libs
            ${KEEL_LLD_DRIVER_FALLBACK}
            ${KEEL_LLD_WASM_FALLBACK}
            ${KEEL_LLD_COMMON_FALLBACK}
            ${keel_llvm_libs}
        )
    endif()
endif()

option(KOVA_LLVM_BRIDGE_JIT
    "Build optional LLVM JITLink hotpatch and ORC JIT execution support (kova_llvm_jit)"
    ON)

set(_keel_has_llvm_jitlink FALSE)
if(KOVA_LLVM_BRIDGE_JIT AND ("LLVMJITLink" IN_LIST LLVM_AVAILABLE_LIBS OR "jitlink" IN_LIST LLVM_AVAILABLE_LIBS))
    set(_keel_has_llvm_jitlink TRUE)
endif()
set(_keel_bridge_libs ${_keel_llvm_toolchain_libs})
if(NOT _keel_lld_is_shared AND (NOT KEEL_LINK_LLVM_DYLIB OR WIN32))
    set(_keel_extra_bridge_components asmparser bitreader bitwriter ${KEEL_LLVM_TARGETS})
    if(KOVA_LLVM_BRIDGE_JIT AND _keel_has_llvm_jitlink)
        list(APPEND _keel_extra_bridge_components jitlink)
    endif()
    llvm_map_components_to_libnames(_keel_bridge_components ${_keel_extra_bridge_components})
    list(REMOVE_ITEM _keel_bridge_components ${_keel_bridge_libs})
    list(APPEND _keel_bridge_libs ${_keel_bridge_components})
endif()
endif()

if(KEEL_SHARED_LLVM_BRIDGE)
    include(cmake/KovaSharedLlvmBridge.cmake)
    if(NOT _keel_prebuilt_shared_bridge)
        keel_select_shared_bridge_cxx_runtime()
    endif()
endif()
if(_keel_development_config AND NOT _keel_compiler_only AND NOT _keel_prebuilt_shared_bridge)
    kova_toolchain_sdk_inputs(_keel_bridge_sdk_inputs ${_keel_bridge_libs} ${_keel_bridge_cxx_libs})
endif()
if(_keel_bridge_sdk_inputs)
    file(GLOB_RECURSE _keel_bridge_sources CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge/*")
    list(APPEND _keel_bridge_sources "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/hotpatch_reloc_core.h")
    if(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_filename "${CMAKE_SHARED_LIBRARY_PREFIX}kova_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
    else()
        set(_keel_bridge_filename "${CMAKE_STATIC_LIBRARY_PREFIX}kova_llvm_bridge${CMAKE_STATIC_LIBRARY_SUFFIX}")
        set(_keel_bridge_cache_mode FINGERPRINT_ONLY)
    endif()
    kova_toolchain_cache(llvm-bridge "${_keel_bridge_filename}" CXX ${_keel_bridge_cache_mode}
        INPUTS ${_keel_bridge_sources} ${_keel_bridge_sdk_inputs} "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt"
            ${KEEL_PREBUILT_LLVM_BRIDGE}
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/KovaSharedLlvmBridge.cmake"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/kova_llvm_bridge.exports"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/kova_llvm_bridge.map"
        OPTIONS "${LLVM_PACKAGE_VERSION}" "${LLVM_DIR}" "${LLD_DIR}"
            "KOVA_LLVM_BRIDGE_JIT=${KOVA_LLVM_BRIDGE_JIT}"
            ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS} ${LLVM_DEFINITIONS_LIST}
            "${LLVM_ENABLE_RTTI}" ${LLVM_TARGETS_TO_BUILD} ${_keel_bridge_libs} ${_keel_bridge_cxx_libs})
    if(_keel_llvm-bridge_cache_hit)
        get_filename_component(_keel_selected_bridge_dir "${_keel_llvm-bridge_cache_artifact}" DIRECTORY)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_selected_bridge_dir "${CMAKE_CURRENT_BINARY_DIR}/llvm-bridge/${_keel_llvm-bridge_cache_key}")
    endif()
elseif(_keel_prebuilt_shared_bridge)
    set(_keel_llvm-bridge_cache_key prebuilt-shared)
endif()
if(_keel_prebuilt_shared_bridge)
    keel_import_shared_llvm_bridge()
elseif(_keel_llvm-bridge_cache_hit)
    keel_import_shared_llvm_bridge("${_keel_llvm-bridge_cache_artifact}")
else()
if(KEEL_PREBUILT_LLVM_BRIDGE)
    if(NOT EXISTS "${KEEL_PREBUILT_LLVM_BRIDGE}" OR IS_DIRECTORY "${KEEL_PREBUILT_LLVM_BRIDGE}")
        message(FATAL_ERROR "KEEL_PREBUILT_LLVM_BRIDGE must point to a bridge archive")
    endif()
    add_library(kova_llvm_bridge STATIC IMPORTED)
    set_target_properties(kova_llvm_bridge PROPERTIES
        IMPORTED_LOCATION "${KEEL_PREBUILT_LLVM_BRIDGE}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge")
    if(UNIX AND KOVA_STATIC_TOOLCHAIN)
        set(_keel_bridge_cxx_runtime "")
    elseif(APPLE)
        set(_keel_bridge_cxx_runtime c++)
    elseif(WIN32)
        set(_keel_bridge_cxx_runtime "$<IF:${_keel_win_crt_static},libcpmt,msvcprt>${_keel_win_crt_suffix}.lib")
    else()
        set(_keel_bridge_cxx_runtime stdc++)
    endif()
    target_link_libraries(kova_llvm_bridge INTERFACE ${_keel_bridge_libs} "${_keel_bridge_cxx_runtime}")
else()
    if(KEEL_LAZY_LLVM_BRIDGE)
        set(_keel_bridge_impl_target kova_llvm_bridge_shared)
        add_library(kova_llvm_bridge_shared SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_impl_target kova_llvm_bridge)
        add_library(kova_llvm_bridge SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    else()
        set(_keel_bridge_impl_target kova_llvm_bridge)
        add_library(kova_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge.cpp)
    endif()
    target_sources(${_keel_bridge_impl_target} PRIVATE
        compiler/backend/llvm/bridge/pir_types.cpp
        compiler/backend/llvm/bridge/pir_lower.cpp
        compiler/backend/llvm/bridge/pir_lower_expr.cpp
        compiler/backend/llvm/bridge/pir_lower_agg.cpp
        compiler/backend/llvm/bridge/pir_lower_control.cpp
        compiler/backend/llvm/bridge/pir_lower_rt.cpp
        compiler/backend/llvm/bridge/pir_dwarf.cpp
    )
    if(APPLE)
        target_sources(${_keel_bridge_impl_target} PRIVATE compiler/backend/llvm/bridge/macho_stack.c)
    endif()
    target_include_directories(${_keel_bridge_impl_target} PUBLIC compiler/backend/llvm/bridge)
    target_include_directories(${_keel_bridge_impl_target} SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
    target_compile_definitions(${_keel_bridge_impl_target} PRIVATE ${LLVM_DEFINITIONS_LIST})
    if(KOVA_LLVM_BRIDGE_JIT)
        add_library(kova_llvm_jit OBJECT compiler/backend/llvm/bridge/llvm_bridge_jit.cpp)
        if(KEEL_LAZY_LLVM_BRIDGE OR KEEL_SHARED_LLVM_BRIDGE)
            set_target_properties(kova_llvm_jit PROPERTIES POSITION_INDEPENDENT_CODE ON)
        endif()
        target_include_directories(kova_llvm_jit PRIVATE compiler/backend/llvm/bridge runtime/native)
        target_include_directories(kova_llvm_jit SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
        target_compile_definitions(kova_llvm_jit PRIVATE ${LLVM_DEFINITIONS_LIST} KOVA_LLVM_BRIDGE_JIT=1)
        if(_keel_has_llvm_jitlink)
            target_compile_definitions(kova_llvm_jit PRIVATE KOVA_LLVM_BRIDGE_HAS_JITLINK)
        endif()
        if(DEFINED LLVM_ENABLE_RTTI AND NOT LLVM_ENABLE_RTTI)
            if(MSVC)
                target_compile_options(kova_llvm_jit PRIVATE /GR-)
            else()
                target_compile_options(kova_llvm_jit PRIVATE -fno-rtti)
            endif()
        endif()
        keel_enable_warnings(kova_llvm_jit)
        target_sources(${_keel_bridge_impl_target} PRIVATE $<TARGET_OBJECTS:kova_llvm_jit>)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KOVA_LLVM_BRIDGE_JIT=1)
    endif()
    if(APPLE AND CMAKE_OSX_DEPLOYMENT_TARGET AND (KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE OR KEEL_LAZY_LLVM_BRIDGE))
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE
            KOVA_MACOS_DEPLOYMENT_TARGET="${CMAKE_OSX_DEPLOYMENT_TARGET}")
    endif()
    if("WebAssembly" IN_LIST LLVM_TARGETS_TO_BUILD)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KOVA_LLVM_BRIDGE_HAS_WASM)
    endif()
    if(DEFINED LLVM_ENABLE_RTTI AND NOT LLVM_ENABLE_RTTI)
        # ObjectOutput derives from LLVM's raw_fd_ostream.
        if(MSVC)
            target_compile_options(${_keel_bridge_impl_target} PRIVATE /GR-)
        else()
            target_compile_options(${_keel_bridge_impl_target} PRIVATE -fno-rtti)
        endif()
    endif()
    target_link_libraries(${_keel_bridge_impl_target} PRIVATE ${_keel_bridge_libs})
    keel_enable_warnings(${_keel_bridge_impl_target})
    if(KEEL_LAZY_LLVM_BRIDGE)
        set_target_properties(kova_llvm_bridge_shared PROPERTIES
            OUTPUT_NAME kova_llvm_bridge
            LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}")
        if(APPLE)
            set_target_properties(kova_llvm_bridge_shared PROPERTIES
                MACOSX_RPATH ON INSTALL_NAME_DIR "@rpath" BUILD_WITH_INSTALL_NAME_DIR ON)
            target_link_options(kova_llvm_bridge_shared PRIVATE "LINKER:-dead_strip")
        endif()
        if(_keel_rpaths AND UNIX)
            set_target_properties(kova_llvm_bridge_shared PROPERTIES
                BUILD_RPATH "${_keel_rpaths}"
                INSTALL_RPATH "${_keel_rpaths}")
        endif()
        add_library(kova_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge_lazy.c)
        target_include_directories(kova_llvm_bridge PUBLIC compiler/backend/llvm/bridge)
        target_compile_definitions(kova_llvm_bridge PRIVATE
            KOVA_LLVM_BRIDGE_LIB_NAME="$<TARGET_FILE_NAME:kova_llvm_bridge_shared>"
            KOVA_LLVM_BRIDGE_DEFAULT_PATH="$<TARGET_FILE:kova_llvm_bridge_shared>")
        if(APPLE AND CMAKE_OSX_DEPLOYMENT_TARGET)
            target_compile_definitions(kova_llvm_bridge PRIVATE
                KOVA_MACOS_DEPLOYMENT_TARGET="${CMAKE_OSX_DEPLOYMENT_TARGET}")
        endif()
        if(UNIX AND NOT APPLE)
            target_link_libraries(kova_llvm_bridge INTERFACE ${CMAKE_DL_LIBS} pthread)
        endif()
        keel_enable_warnings(kova_llvm_bridge)
        add_dependencies(kova_llvm_bridge kova_llvm_bridge_shared)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        keel_configure_shared_llvm_bridge()
        if(_keel_selected_bridge_dir)
            set_target_properties(kova_llvm_bridge PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${_keel_selected_bridge_dir}")
            kova_publish_toolchain_cache(kova_llvm_bridge llvm-bridge)
        endif()
    endif()
endif()
endif()
