# Cross-platform LLVM 23 & LLD 23 discovery (Linux x86_64 / macOS arm64 / Windows x86_64)
if(NOT _keel_prebuilt_shared_bridge)
set(_keel_llvm_hints "")
set(_keel_lld_hints "")
if(DEFINED ENV{LLD_ROOT} AND NOT "$ENV{LLD_ROOT}" STREQUAL "")
    list(APPEND _keel_lld_hints "$ENV{LLD_ROOT}/lib/cmake/lld")
endif()
if(DEFINED ENV{LLVM_ROOT} AND NOT "$ENV{LLVM_ROOT}" STREQUAL "")
    list(APPEND _keel_llvm_hints "$ENV{LLVM_ROOT}/lib/cmake/llvm")
    list(APPEND _keel_lld_hints  "$ENV{LLVM_ROOT}/lib/cmake/lld")
endif()

if(APPLE)
    list(APPEND _keel_llvm_hints
        "/opt/homebrew/opt/llvm/lib/cmake/llvm"
        "/usr/local/opt/llvm/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "/opt/homebrew/opt/lld/lib/cmake/lld"
        "/opt/homebrew/opt/llvm/lib/cmake/lld"
        "/usr/local/opt/lld/lib/cmake/lld"
        "/usr/local/opt/llvm/lib/cmake/lld"
    )
elseif(WIN32)
    list(APPEND _keel_llvm_hints
        "C:/Program Files/LLVM/lib/cmake/llvm"
        "C:/llvm/lib/cmake/llvm"
        "C:/msys64/clang64/lib/cmake/llvm"
        "C:/msys64/ucrt64/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "C:/Program Files/LLVM/lib/cmake/lld"
        "C:/llvm/lib/cmake/lld"
        "C:/msys64/clang64/lib/cmake/lld"
        "C:/msys64/ucrt64/lib/cmake/lld"
    )

    # The pinned Windows SDK relocates vcpkg's static dependencies beside LLVM.
    # LLVMConfig.cmake resolves ZLIB, zstd, and LibXml2 before importing its
    # targets, so make those packages discoverable before find_package(LLVM).
    function(_keel_require_sdk_path source path root)
        if(NOT IS_ABSOLUTE "${path}" OR NOT EXISTS "${path}")
            message(FATAL_ERROR "${source} must reference an existing SDK path, got '${path}'")
        endif()
        if(POLICY CMP0152)
            cmake_policy(SET CMP0152 NEW)
        endif()
        file(REAL_PATH "${root}" sdk_prefix)
        file(REAL_PATH "${path}" resolved_path)
        if(CMAKE_HOST_WIN32)
            string(TOLOWER "${sdk_prefix}" sdk_prefix)
            string(TOLOWER "${resolved_path}" resolved_path)
        endif()
        cmake_path(IS_PREFIX sdk_prefix "${resolved_path}" NORMALIZE in_sdk)
        if(NOT in_sdk)
            message(FATAL_ERROR "${source} points outside the Windows SDK: '${path}'")
        endif()
    endfunction()

    set(_keel_windows_llvm_root "")
    if(NOT "$ENV{LLVM_ROOT}" STREQUAL "")
        file(TO_CMAKE_PATH "$ENV{LLVM_ROOT}" _keel_windows_llvm_root)
        cmake_path(ABSOLUTE_PATH _keel_windows_llvm_root)
    endif()
    set(_keel_vcpkg_static_prefix "")
    if(VCPKG_INSTALLED_DIR)
        file(TO_CMAKE_PATH "${VCPKG_INSTALLED_DIR}" _keel_vcpkg_installed_dir)
        if(KOVA_STATIC_TOOLCHAIN AND _keel_windows_llvm_root)
            cmake_path(ABSOLUTE_PATH _keel_vcpkg_installed_dir)
            _keel_require_sdk_path(VCPKG_INSTALLED_DIR
                "${_keel_vcpkg_installed_dir}" "${_keel_windows_llvm_root}")
        endif()
        set(_keel_vcpkg_static_prefix "${_keel_vcpkg_installed_dir}/x64-windows-static")
    elseif(_keel_windows_llvm_root)
        set(_keel_vcpkg_static_prefix "${_keel_windows_llvm_root}/vcpkg-installed/x64-windows-static")
    endif()
    if(KOVA_STATIC_TOOLCHAIN)
        if(NOT _keel_vcpkg_static_prefix)
            message(FATAL_ERROR "Windows static toolchain requires VCPKG_INSTALLED_DIR or LLVM_ROOT")
        endif()
        if(NOT IS_DIRECTORY "${_keel_vcpkg_static_prefix}/lib")
            message(FATAL_ERROR "Windows static toolchain SDK is missing ${_keel_vcpkg_static_prefix}/lib")
        endif()
        if(_keel_windows_llvm_root)
            _keel_require_sdk_path("Windows static toolchain vcpkg prefix"
                "${_keel_vcpkg_static_prefix}" "${_keel_windows_llvm_root}")
        endif()
    endif()
    if(_keel_vcpkg_static_prefix AND IS_DIRECTORY "${_keel_vcpkg_static_prefix}/lib")
        function(_keel_require_sdk_target target)
            get_property(configurations TARGET "${target}" PROPERTY IMPORTED_CONFIGURATIONS)
            set(location_properties IMPORTED_LOCATION IMPORTED_IMPLIB)
            foreach(config IN ITEMS RELEASE NOCONFIG ${configurations})
                string(TOUPPER "${config}" config)
                list(APPEND location_properties "IMPORTED_LOCATION_${config}" "IMPORTED_IMPLIB_${config}")
            endforeach()
            list(REMOVE_DUPLICATES location_properties)
            set(has_location FALSE)
            foreach(property IN LISTS location_properties)
                get_target_property(location "${target}" "${property}")
                if(location)
                    _keel_require_sdk_path("${target} ${property}" "${location}" "${_keel_vcpkg_static_prefix}")
                    set(has_location TRUE)
                endif()
            endforeach()
            if(NOT has_location)
                message(FATAL_ERROR "${target} has no imported library location in the Windows SDK")
            endif()
            get_target_property(includes "${target}" INTERFACE_INCLUDE_DIRECTORIES)
            if(includes)
                foreach(include_dir IN LISTS includes)
                    _keel_require_sdk_path("${target} include directory" "${include_dir}" "${_keel_vcpkg_static_prefix}")
                endforeach()
            endif()
        endfunction()

        list(PREPEND CMAKE_PREFIX_PATH "${_keel_vcpkg_static_prefix}")
        set(ZLIB_USE_STATIC_LIBS ON)
        set(ZLIB_ROOT "${_keel_vcpkg_static_prefix}")
        # A cached find result bypasses NO_DEFAULT_PATH, even after the SDK moves.
        foreach(result IN ITEMS _keel_sdk_zlib _keel_sdk_zlib_include
                                _keel_vcpkg_zstd _keel_vcpkg_libxml2 _keel_vcpkg_libxml2_include)
            unset(${result} CACHE)
            set(${result} "${result}-NOTFOUND")
        endforeach()
        find_library(_keel_sdk_zlib NAMES libzs zlibstatic zlib
            PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
        find_path(_keel_sdk_zlib_include NAMES zlib.h
            PATHS "${_keel_vcpkg_static_prefix}/include" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
        _keel_require_sdk_path(ZLIB_LIBRARY "${_keel_sdk_zlib}" "${_keel_vcpkg_static_prefix}")
        _keel_require_sdk_path(ZLIB_INCLUDE_DIR "${_keel_sdk_zlib_include}" "${_keel_vcpkg_static_prefix}")
        unset(ZLIB_LIBRARY)
        unset(ZLIB_INCLUDE_DIR)
        set(ZLIB_LIBRARY "${_keel_sdk_zlib}" CACHE FILEPATH "Windows SDK zlib library" FORCE)
        set(ZLIB_INCLUDE_DIR "${_keel_sdk_zlib_include}" CACHE PATH "Windows SDK zlib headers" FORCE)
        # The vcpkg wrapper and FindZLIB also consult configuration-specific results.
        unset(ZLIB_LIBRARY_RELEASE CACHE)
        unset(ZLIB_LIBRARY_DEBUG CACHE)
        set(ZLIB_LIBRARY_RELEASE "${_keel_sdk_zlib}")
        set(ZLIB_LIBRARY_DEBUG "ZLIB_LIBRARY_DEBUG-NOTFOUND")
        if(NOT TARGET ZLIB::ZLIB)
            find_package(ZLIB MODULE REQUIRED)
        endif()
        _keel_require_sdk_target(ZLIB::ZLIB)

        if(NOT TARGET zstd::libzstd_static)
            unset(zstd_DIR CACHE)
            set(zstd_DIR "zstd_DIR-NOTFOUND")
            find_package(zstd CONFIG QUIET
                PATHS "${_keel_vcpkg_static_prefix}/share/zstd" "${_keel_vcpkg_static_prefix}/lib/cmake/zstd"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH)
        endif()
        if(NOT TARGET zstd::libzstd_static)
            find_library(_keel_vcpkg_zstd NAMES zstd zstd_static
                PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            add_library(zstd::libzstd_static UNKNOWN IMPORTED GLOBAL)
            set_target_properties(zstd::libzstd_static PROPERTIES
                IMPORTED_LOCATION "${_keel_vcpkg_zstd}"
                INTERFACE_INCLUDE_DIRECTORIES "${_keel_vcpkg_static_prefix}/include")
        endif()
        _keel_require_sdk_target(zstd::libzstd_static)

        if(NOT TARGET LibXml2::LibXml2)
            unset(LibXml2_DIR CACHE)
            set(LibXml2_DIR "LibXml2_DIR-NOTFOUND")
            unset(LIBXML2_LIBRARY CACHE)
            set(LIBXML2_LIBRARY "LIBXML2_LIBRARY-NOTFOUND")
            # If the LibXml2 config asks for ZLIB, use the pinned FindZLIB inputs.
            set(_keel_prefer_config "${CMAKE_FIND_PACKAGE_PREFER_CONFIG}")
            set(CMAKE_FIND_PACKAGE_PREFER_CONFIG OFF)
            find_package(LibXml2 CONFIG QUIET
                PATHS "${_keel_vcpkg_static_prefix}/share/libxml2" "${_keel_vcpkg_static_prefix}/lib/cmake/libxml2"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH)
            set(CMAKE_FIND_PACKAGE_PREFER_CONFIG "${_keel_prefer_config}")
        endif()
        if(NOT TARGET LibXml2::LibXml2)
            find_library(_keel_vcpkg_libxml2 NAMES libxml2 xml2
                PATHS "${_keel_vcpkg_static_prefix}/lib" NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            find_path(_keel_vcpkg_libxml2_include NAMES libxml/parser.h
                PATHS "${_keel_vcpkg_static_prefix}/include" "${_keel_vcpkg_static_prefix}/include/libxml2"
                NO_DEFAULT_PATH NO_CMAKE_FIND_ROOT_PATH REQUIRED)
            unset(LIBXML2_LIBRARY)
            unset(LIBXML2_INCLUDE_DIR)
            set(LIBXML2_LIBRARY "${_keel_vcpkg_libxml2}" CACHE FILEPATH "Windows SDK libxml2 library" FORCE)
            set(LIBXML2_INCLUDE_DIR "${_keel_vcpkg_libxml2_include}" CACHE PATH "Windows SDK libxml2 headers" FORCE)
            add_library(LibXml2::LibXml2 UNKNOWN IMPORTED GLOBAL)
            set_target_properties(LibXml2::LibXml2 PROPERTIES
                IMPORTED_LOCATION "${LIBXML2_LIBRARY}"
                INTERFACE_INCLUDE_DIRECTORIES "${LIBXML2_INCLUDE_DIR}")
        endif()
        _keel_require_sdk_target(LibXml2::LibXml2)

        # LLVMConfig repeats these optional searches, including when LLD loads LLVM.
        # The verified targets are already available, so suppress rediscovery.
        set(_keel_windows_sdk_packages ZLIB zstd LibXml2)
        foreach(package IN LISTS _keel_windows_sdk_packages)
            set(_keel_disable_${package} "${CMAKE_DISABLE_FIND_PACKAGE_${package}}")
            set(CMAKE_DISABLE_FIND_PACKAGE_${package} TRUE)
        endforeach()
    endif()
else()
    list(APPEND _keel_llvm_hints
        "/usr/lib/llvm-23/lib/cmake/llvm"
        "/usr/local/lib/cmake/llvm"
    )
    list(APPEND _keel_lld_hints
        "/usr/lib/llvm-23/lib/cmake/lld"
        "/usr/local/lib/cmake/lld"
    )
endif()

if((KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE) AND UNIX)
    set(ZLIB_USE_STATIC_LIBS ON)
    list(PREPEND CMAKE_PREFIX_PATH "$ENV{LLVM_ROOT}")
endif()

find_package(LLVM REQUIRED CONFIG HINTS ${_keel_llvm_hints})
if(LLVM_VERSION_MAJOR LESS 23)
    message(FATAL_ERROR "LLVM 23+ is required, found ${LLVM_PACKAGE_VERSION}")
endif()
# Prefer LLD from the selected LLVM SDK before looking at platform defaults.
find_package(LLD REQUIRED CONFIG HINTS "${LLVM_CMAKE_DIR}/../lld" ${_keel_lld_hints})
foreach(package IN LISTS _keel_windows_sdk_packages)
    set(CMAKE_DISABLE_FIND_PACKAGE_${package} "${_keel_disable_${package}}")
endforeach()

# Prefer the bundled libcrypto for the static musl toolchain. A host build
# can use a separate static OpenSSL installation selected by OPENSSL_ROOT_DIR.
if(NOT _keel_compiler_only)
    if(_keel_musl_triple)
        find_file(_keel_static_ssl libssl.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
        find_file(_keel_static_crypto libcrypto.a PATHS ${LLVM_LIBRARY_DIRS} NO_DEFAULT_PATH REQUIRED)
        get_filename_component(_keel_static_lib_dir "${_keel_static_ssl}" DIRECTORY)
        get_filename_component(_keel_static_sdk_root "${_keel_static_lib_dir}" DIRECTORY)
        set(_keel_static_sdk_include "${_keel_static_sdk_root}/include")
        if(EXISTS "${_keel_static_sdk_include}/openssl/base.h")
            set(_keel_static_aws_lc ON)
        endif()
        if(NOT KEEL_PREBUILT_RUNTIME_DIR)
            if(EXISTS "${_keel_static_sdk_include}/openssl/evp.h")
                set(_keel_crypto_includes "${_keel_static_sdk_include}")
            else()
                find_path(_keel_crypto_includes openssl/evp.h HINTS ${LLVM_INCLUDE_DIRS} REQUIRED)
            endif()
        endif()
    elseif(NOT KEEL_PREBUILT_RUNTIME_DIR)
        set(OPENSSL_USE_STATIC_LIBS TRUE)
        if(MSVC AND CMAKE_MSVC_RUNTIME_LIBRARY MATCHES "^MultiThreaded(Debug)?$")
            set(OPENSSL_MSVC_STATIC_RT TRUE)
        endif()
        find_package(OpenSSL QUIET COMPONENTS Crypto)
        set(_keel_candidate_crypto "")
        if(TARGET OpenSSL::Crypto)
            foreach(_prop IN ITEMS IMPORTED_LOCATION_RELEASE IMPORTED_LOCATION_RELWITHDEBINFO IMPORTED_LOCATION)
                get_target_property(_loc OpenSSL::Crypto ${_prop})
                if(_loc AND EXISTS "${_loc}" AND _loc MATCHES "[.](a|lib)$")
                    set(_keel_candidate_crypto "${_loc}")
                    break()
                endif()
            endforeach()
        endif()
        if(NOT _keel_candidate_crypto AND OpenSSL_FOUND)
            foreach(_item IN LISTS OPENSSL_CRYPTO_LIBRARY OPENSSL_CRYPTO_LIBRARIES)
                if(NOT _item MATCHES "^(optimized|debug|general)$" AND EXISTS "${_item}" AND _item MATCHES "[.](a|lib)$")
                    set(_keel_candidate_crypto "${_item}")
                    break()
                endif()
            endforeach()
        endif()
        if(_keel_candidate_crypto)
            set(_keel_static_crypto "${_keel_candidate_crypto}")
            set(_keel_crypto_includes "${OPENSSL_INCLUDE_DIR}")
            if(EXISTS "${OPENSSL_INCLUDE_DIR}/openssl/base.h")
                set(_keel_static_aws_lc ON)
            endif()
        endif()
    endif()
endif()

# Static zlib config packages can use a different target name from FindZLIB.
if(TARGET ZLIB::ZLIBSTATIC AND NOT TARGET ZLIB::ZLIB)
    add_library(ZLIB::ZLIB ALIAS ZLIB::ZLIBSTATIC)
endif()

# Optional lean pure-C compression codecs (Route C Phase 1: libzstd, zlib, liblz4).
# Brotli (~800 KiB static dictionary) is intentionally NOT detected or linked into
# core libkeel_rt so binaries stay lean; std.compress keeps Brotli pure-Kova.
set(_keel_compress_defs "")
set(_keel_compress_includes "")
if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    find_package(PkgConfig QUIET)
    set(_keel_compress_cross FALSE)
    if(KOVA_STATIC_TOOLCHAIN OR CMAKE_CROSSCOMPILING OR CMAKE_SYSROOT)
        set(_keel_compress_cross TRUE)
        if(KOVA_MUSL_SYSROOT)
            list(APPEND _keel_compress_include_paths
                "${KOVA_MUSL_SYSROOT}/include"
                "${KOVA_MUSL_SYSROOT}/usr/include")
            list(APPEND _keel_compress_library_paths
                "${KOVA_MUSL_SYSROOT}/lib"
                "${KOVA_MUSL_SYSROOT}/usr/lib")
        elseif(CMAKE_SYSROOT)
            list(APPEND _keel_compress_include_paths
                "${CMAKE_SYSROOT}/include"
                "${CMAKE_SYSROOT}/usr/include")
            list(APPEND _keel_compress_library_paths
                "${CMAKE_SYSROOT}/lib"
                "${CMAKE_SYSROOT}/usr/lib")
        endif()
        if(LLVM_ROOT)
            list(APPEND _keel_compress_include_paths "${LLVM_ROOT}/include")
            list(APPEND _keel_compress_library_paths "${LLVM_ROOT}/lib")
        endif()
        list(FILTER _keel_compress_include_paths EXCLUDE REGEX "^/usr(/|$)|^/usr/local(/|$)")
        list(FILTER _keel_compress_library_paths EXCLUDE REGEX "^/usr(/|$)|^/usr/local(/|$)")
        # CMake retains find_* results in the cache. A configure that previously
        # ran on the host can therefore bypass NO_DEFAULT_PATH and leak a host
        # header or shared object into this cross-compiled source.
        foreach(_keel_compress_probe IN ITEMS
                _keel_zlib_inc _keel_zlib_dyn
                _keel_zstd_include _keel_zstd_dyn
                _keel_lz4_include _keel_lz4_dyn)
            unset(${_keel_compress_probe} CACHE)
            unset(${_keel_compress_probe})
        endforeach()
    endif()

    # 1. zlib (gzip / zlib / raw deflate)
    set(_keel_zlib_inc "")
    set(_keel_zlib_dyn "")
    if(_keel_compress_cross)
        find_path(_keel_zlib_inc zlib.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_zlib_dyn NAMES libz.so.1 libz.so z PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(NOT ZLIB_FOUND)
            find_package(ZLIB QUIET)
        endif()
        if(ZLIB_INCLUDE_DIRS)
            list(GET ZLIB_INCLUDE_DIRS 0 _keel_zlib_inc)
        elseif(ZLIB_INCLUDE_DIR)
            set(_keel_zlib_inc "${ZLIB_INCLUDE_DIR}")
        endif()
    endif()
    if(_keel_zlib_inc AND EXISTS "${_keel_zlib_inc}/zlib.h"
       AND (NOT _keel_compress_cross OR (_keel_zlib_dyn AND EXISTS "${_keel_zlib_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_ZLIB=1")
        list(APPEND _keel_compress_includes "${_keel_zlib_inc}")
        if(_keel_compress_cross)
            list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"${_keel_zlib_dyn}\"")
        elseif(APPLE)
            list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"/usr/lib/libz.1.dylib\"")
        elseif(ZLIB_LIBRARIES)
            foreach(_zlib_cand IN LISTS ZLIB_LIBRARIES)
                if(EXISTS "${_zlib_cand}" AND _zlib_cand MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
                    list(APPEND _keel_compress_defs "KEEL_ZLIB_DYN_PATH=\"${_zlib_cand}\"")
                    break()
                endif()
            endforeach()
        endif()
    endif()

    # 2. libzstd (RFC 8878)
    if(_keel_compress_cross)
        find_path(_keel_zstd_include zstd.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_zstd_dyn
            NAMES libzstd.so.1 libzstd.so zstd
            PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(PKG_CONFIG_FOUND)
            pkg_check_modules(KEEL_PC_ZSTD QUIET libzstd)
        endif()
        find_path(_keel_zstd_include zstd.h
            HINTS ${KEEL_PC_ZSTD_INCLUDE_DIRS}
                  /opt/homebrew/opt/zstd/include
                  /usr/local/opt/zstd/include)
        find_library(_keel_zstd_dyn
            NAMES libzstd.1.dylib libzstd.dylib libzstd.so.1 libzstd.so zstd
            HINTS ${KEEL_PC_ZSTD_LIBRARY_DIRS}
                  /opt/homebrew/opt/zstd/lib
                  /usr/local/opt/zstd/lib)
    endif()
    if(_keel_zstd_include AND EXISTS "${_keel_zstd_include}/zstd.h"
       AND (NOT _keel_compress_cross OR (_keel_zstd_dyn AND EXISTS "${_keel_zstd_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_LIBZSTD=1")
        list(APPEND _keel_compress_includes "${_keel_zstd_include}")
        if(_keel_zstd_dyn AND EXISTS "${_keel_zstd_dyn}" AND _keel_zstd_dyn MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
            list(APPEND _keel_compress_defs "KEEL_ZSTD_DYN_PATH=\"${_keel_zstd_dyn}\"")
        endif()
    endif()

    # 3. liblz4 (LZ4 Frame Format v1.6+, ~15-30 KiB)
    if(_keel_compress_cross)
        find_path(_keel_lz4_include lz4frame.h PATHS ${_keel_compress_include_paths} NO_DEFAULT_PATH)
        find_library(_keel_lz4_dyn
            NAMES liblz4.so.1 liblz4.so lz4
            PATHS ${_keel_compress_library_paths} NO_DEFAULT_PATH)
    else()
        if(PKG_CONFIG_FOUND)
            pkg_check_modules(KEEL_PC_LZ4 QUIET liblz4)
        endif()
        find_path(_keel_lz4_include lz4frame.h
            HINTS ${KEEL_PC_LZ4_INCLUDE_DIRS}
                  /opt/homebrew/opt/lz4/include
                  /usr/local/opt/lz4/include)
        find_library(_keel_lz4_dyn
            NAMES liblz4.1.dylib liblz4.dylib liblz4.so.1 liblz4.so lz4
            HINTS ${KEEL_PC_LZ4_LIBRARY_DIRS}
                  /opt/homebrew/opt/lz4/lib
                  /usr/local/opt/lz4/lib)
    endif()
    if(_keel_lz4_include AND EXISTS "${_keel_lz4_include}/lz4frame.h"
       AND (NOT _keel_compress_cross OR (_keel_lz4_dyn AND EXISTS "${_keel_lz4_dyn}")))
        list(APPEND _keel_compress_defs "KEEL_HAS_LZ4=1")
        list(APPEND _keel_compress_includes "${_keel_lz4_include}")
        if(_keel_lz4_dyn AND EXISTS "${_keel_lz4_dyn}" AND _keel_lz4_dyn MATCHES "[.](so|dylib|dll)(\\.[0-9]+)*$")
            list(APPEND _keel_compress_defs "KEEL_LZ4_DYN_PATH=\"${_keel_lz4_dyn}\"")
        endif()
    endif()
    list(REMOVE_DUPLICATES _keel_compress_includes)
endif()
endif()

if(WIN32)
    add_compile_definitions(_CRT_SECURE_NO_WARNINGS)
    if(NOT DEFINED CMAKE_MSVC_RUNTIME_LIBRARY)
        set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>DLL")
    endif()
    set(_keel_msvc_runtime "${CMAKE_MSVC_RUNTIME_LIBRARY}")
    set(_keel_win_crt_static "$<IN_LIST:${_keel_msvc_runtime},MultiThreaded;MultiThreadedDebug>")
    set(_keel_win_crt_suffix "$<$<IN_LIST:${_keel_msvc_runtime},MultiThreadedDebug;MultiThreadedDebugDLL>:d>")
endif()

# Decide static vs shared LLVM/LLD linkage automatically based on installed LLD targets
# (static on Ubuntu llvm-23-dev / static Windows builds; shared on Homebrew macOS)
set(_keel_lld_is_shared FALSE)
if(TARGET lldCommon)
    get_target_property(_lld_common_type lldCommon TYPE)
    if(_lld_common_type STREQUAL "SHARED_LIBRARY")
        set(_keel_lld_is_shared TRUE)
    endif()
endif()
if(_keel_auto_shared_bridge AND KEEL_SHARED_LLVM_BRIDGE AND _keel_lld_is_shared)
    set(KEEL_SHARED_LLVM_BRIDGE OFF)
    message(STATUS "Automatic shared LLVM bridge disabled for the selected toolchain")
endif()

if(KOVA_STATIC_TOOLCHAIN AND APPLE)
    list(GET LLVM_LIBRARY_DIRS 0 _keel_static_llvm_libdir)
    get_filename_component(_keel_static_llvm_prefix "${_keel_static_llvm_libdir}" DIRECTORY)
    add_compile_options($<$<COMPILE_LANGUAGE:CXX>:-nostdinc++>
        $<$<COMPILE_LANGUAGE:CXX>:-isystem>
        $<$<COMPILE_LANGUAGE:CXX>:${_keel_static_llvm_prefix}/include/c++/v1>)
endif()
if(KOVA_STATIC_TOOLCHAIN AND _keel_lld_is_shared)
    message(FATAL_ERROR "KOVA_STATIC_TOOLCHAIN forbids shared LLD libraries (${LLD_DIR})")
endif()
if(_keel_prebuilt_shared_bridge)
    message(STATUS "Using prebuilt shared LLVM bridge: ${KEEL_PREBUILT_LLVM_BRIDGE}")
elseif(_keel_lld_is_shared)
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (shared) + LLD (${LLD_DIR})")
else()
    message(STATUS "Found LLVM ${LLVM_PACKAGE_VERSION} (static) + LLD (${LLD_DIR})")
endif()

# 0. runtime: Share source lists between the native core and WASM packs.
set(_keel_wasm_micro_sources
    runtime/native/rt_wasm_core.c
    runtime/native/rt_wasm_waker.c
    runtime/native/rt_mem_storage.c
    runtime/native/rt_retry_counter.c
    runtime/native/rt_types_core.c
    runtime/native/rt_async_frame_pal.c
)
set(_keel_wasm_collections_sources runtime/native/rt_collections.c)
set(_keel_wasm_bytes_sources runtime/native/rt_bytes.c)
set(_keel_wasm_err_sources runtime/native/rt_cold_storage_pal.c)
set(_keel_wasm_json_sources runtime/native/rt_wasm_json.c)
set(_keel_wasm_debug_sources runtime/native/rt_wasm_debug.c)
set(_keel_wasm_task_sources runtime/native/rt_task_local.c)
set(_keel_wasm_loader_source runtime/native/rt_wasm_loader.c)

# The published runtime provides the native core ABI through kova_rt_core.
set(_kova_native_micro_sources ${_keel_wasm_micro_sources} runtime/native/rt_perf_counters.c runtime/native/rt_mem_caller.c)
set(_kova_native_collections_sources ${_keel_wasm_collections_sources})
set(_kova_native_bytes_sources ${_keel_wasm_bytes_sources})
set(_kova_native_core_roots
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/budget.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/capability.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/clock.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/decisions.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/domain.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/fatal.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/sim.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/testing.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/core/test_domain.kova")
if(KOVA_RT_PURE_TYPES)
    if(KEEL_PREBUILT_RUNTIME_DIR OR KEEL_PREBUILT_STAGE1_COMPILER OR _keel_compiler_only)
        message(FATAL_ERROR "KOVA_RT_PURE_TYPES requires a source runtime and a relinkable Stage-1")
    endif()
    set(_kova_seed_type_sources
        runtime/native/rt_retry_counter.c
        ${_kova_native_collections_sources}
        ${_kova_native_bytes_sources}
        runtime/native/rt_wasm_json.c)
    list(REMOVE_ITEM _kova_native_micro_sources runtime/native/rt_retry_counter.c)
    set(_kova_native_collections_sources)
    set(_kova_native_bytes_sources)
    set(_kova_native_retry_counter "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/retry_counter.kova")
    set(_kova_pure_micro "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/retry_counter_wasm.kova")
    set(_kova_pure_collections "${CMAKE_CURRENT_SOURCE_DIR}/runtime/collections/typed_buffer.kova")
    set(_kova_pure_bytes "${CMAKE_CURRENT_SOURCE_DIR}/runtime/collections/bytes.kova")
    set(_kova_pure_json "${CMAKE_CURRENT_SOURCE_DIR}/runtime/json/binary64.kova")
    # The legacy vector ABI shares a translation unit with the libc-based
    # JSON adapter. Give that adapter private names in the Kova runtime build.
    set(_kova_legacy_json_definitions
        keel_json_decimal_point=kova_legacy_json_decimal_point
        keel_json_format_f64=kova_legacy_json_format_f64
        keel_json_parse_f64=kova_legacy_json_parse_f64)
    set_property(SOURCE runtime/native/rt_types_legacy.c APPEND PROPERTY COMPILE_DEFINITIONS
        ${_kova_legacy_json_definitions})
endif()
if(NOT _keel_compiler_only)
    set(_kova_cold_roots
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_view.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_records.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_aggregate.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/cold_storage.kova")
    set(_kova_wasm_err_roots ${_kova_cold_roots}
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/task_causal_wasm.kova")
    set(_kova_native_err_roots ${_kova_cold_roots}
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/err/task_causal.kova")
endif()

# Use a target-capable Clang independently of the host C/C++ compiler.
find_program(KEEL_WASM_CLANG NAMES clang clang-23 HINTS "${LLVM_TOOLS_BINARY_DIR}")
find_program(KEEL_WASM_AR NAMES llvm-ar llvm-ar-23 HINTS "${LLVM_TOOLS_BINARY_DIR}")
set(_keel_wasm_archives "")

function(keel_compile_wasm_objects result triple directory)
    cmake_parse_arguments(PARSE_ARGV 3 pack "" "" "SOURCES;FLAGS;EXTRA_DEPENDS")
    set(objects "")
    foreach(source IN LISTS pack_SOURCES)
        get_filename_component(stem "${source}" NAME_WE)
        set(object "${directory}/${stem}.o")
        add_custom_command(OUTPUT "${object}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
            COMMAND "${KEEL_WASM_CLANG}" "--target=${triple}"
                -std=c11 -ffreestanding -fno-builtin -Oz
                -ffunction-sections -fdata-sections -fvisibility=hidden -DKEEL_WASM_MINIMAL=1
                -mbulk-memory -msign-ext -mnontrapping-fptoint ${pack_FLAGS}
                "-I${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include" -c "${CMAKE_CURRENT_SOURCE_DIR}/${source}"
                -o "${object}"
            DEPENDS "${source}" ${_keel_runtime_headers} ${pack_EXTRA_DEPENDS} VERBATIM)
        list(APPEND objects "${object}")
    endforeach()
    set(${result} "${objects}" PARENT_SCOPE)
endfunction()

function(keel_add_wasm_archive name)
    set(archive "${CMAKE_CURRENT_BINARY_DIR}/libkeel_rt_${name}.a")
    # Recreate the archive so members removed from a pack cannot linger.
    add_custom_command(OUTPUT "${archive}"
        COMMAND "${CMAKE_COMMAND}" -E rm -f "${archive}"
        COMMAND "${KEEL_WASM_AR}" rcsD "${archive}" ${ARGN}
        DEPENDS ${ARGN} VERBATIM)
    set(_keel_wasm_archives "${_keel_wasm_archives};${archive}" PARENT_SCOPE)
endfunction()

set(_keel_wasm_crypto_sources
    runtime/native/rt_wasm_crypto/zeroize.c
    runtime/native/rt_wasm_crypto/chacha20_poly1305.c
    runtime/native/rt_wasm_crypto/aes256_gcm.c
    runtime/native/rt_wasm_crypto/sha512.c)
set(_keel_wasm_crypto_headers
    runtime/native/rt_crypto_provider.h runtime/native/rt_wasm_crypto/crypto_internal.h)

set(_keel_http_sources runtime/native/rt_http2_sansio.c runtime/native/rt_quic_sansio.c)
set(_keel_http_headers runtime/native/rt_http2_sansio.h runtime/native/rt_quic_sansio.h)
if(KEEL_PREBUILT_RUNTIME_DIR)
    keel_import_runtime_archives()
    keel_stage_cached_wasm_archives(_keel_wasm_archives)
elseif(KEEL_WASM_CLANG AND KEEL_WASM_AR)
    file(GLOB _keel_runtime_headers CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include/keel/runtime/*.h"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/*.h")
    file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/keel-wasm-probe.c" "int keel_wasm_probe;\n")
    set(pic_flags -fPIC -DKEEL_WASM_LAYERED=1)
    foreach(arch IN ITEMS wasm32 wasm64 wasip2)
        set(triple "${arch}-unknown-unknown")
        if(arch STREQUAL "wasip2")
            set(triple "wasm32-unknown-wasip2")
        endif()
        execute_process(
            COMMAND "${KEEL_WASM_CLANG}" "--target=${triple}" -c
                "${CMAKE_CURRENT_BINARY_DIR}/keel-wasm-probe.c"
                -o "${CMAKE_CURRENT_BINARY_DIR}/keel-${arch}-probe.o"
            RESULT_VARIABLE _keel_wasm_probe ERROR_QUIET)
        if(NOT _keel_wasm_probe STREQUAL "0")
            message(STATUS "Clang does not support ${arch}. Skipping its Keel runtime archives.")
            continue()
        endif()
        set(KEEL_HAS_RUNTIME_${arch} TRUE)
        set(directory "${CMAKE_CURRENT_BINARY_DIR}/${arch}")
        if(arch STREQUAL "wasip2")
            keel_compile_wasm_objects(objects "${triple}" "${directory}"
                SOURCES runtime/native/rt_wasip2.c ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
                        runtime/native/rt_compress_native.c ${_keel_http_sources}
                EXTRA_DEPENDS runtime/native/rt_wasm_math.c runtime/native/log_export.h ${_keel_wasm_crypto_headers}
                              runtime/native/rt_compress_native.h ${_keel_http_headers})
            keel_add_wasm_archive(wasip2 ${objects})
            continue()
        endif()

        set(compat_objects "")
        foreach(pack IN ITEMS micro collections bytes err json debug task)
            set(sources ${_keel_wasm_${pack}_sources})
            set(pack_pic_flags ${pic_flags})
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                get_filename_component(pure_stem "${_kova_pure_${pack}}" NAME_WE)
                if(pack STREQUAL "micro")
                    list(REMOVE_ITEM sources runtime/native/rt_retry_counter.c)
                elseif(pack STREQUAL "json")
                    # The PIC C member still implements the JSON string scanner.
                    foreach(definition IN LISTS _kova_legacy_json_definitions)
                        list(APPEND pack_pic_flags "-D${definition}")
                    endforeach()
                else()
                    set(sources)
                endif()
            endif()
            set(standalone_sources ${sources})
            if(KOVA_RT_PURE_TYPES AND pack STREQUAL "json")
                set(standalone_sources)
            endif()
            set(extra_depends "")
            if(pack STREQUAL "micro")
                list(APPEND standalone_sources runtime/native/rt_wasm_builtins.c)
            elseif(pack STREQUAL "collections")
                list(APPEND standalone_sources runtime/native/rt_wasm_clock.c)
            endif()
            if(pack STREQUAL "micro" OR pack STREQUAL "json")
                list(APPEND extra_depends runtime/native/rt_json_strings.inc)
            endif()
            keel_compile_wasm_objects(objects "${triple}" "${directory}/standalone"
                SOURCES ${standalone_sources} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                list(APPEND objects "${directory}/standalone/island.o" "${directory}/standalone/arena_wasm.o")
            elseif(pack STREQUAL "collections")
                list(APPEND objects "${directory}/standalone/sim_wasm.o")
            endif()
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                list(APPEND objects "${directory}/standalone/${pure_stem}.o")
            endif()
            if(pack STREQUAL "err")
                foreach(piece IN LISTS _kova_wasm_err_roots)
                    get_filename_component(stem "${piece}" NAME_WE)
                    list(APPEND objects "${directory}/standalone/${stem}.o")
                endforeach()
            endif()
            keel_add_wasm_archive("${pack}_${arch}" ${objects})
            if(pack STREQUAL "micro")
                list(APPEND sources "${_keel_wasm_loader_source}")
            endif()
            keel_compile_wasm_objects(objects "${triple}" "${directory}/pic"
                SOURCES ${sources} FLAGS ${pack_pic_flags} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                # Member order affects the linked L0 gzip size. Keep the memory objects first.
                list(PREPEND objects "${directory}/pic/island.o" "${directory}/pic/arena_wasm.o")
            endif()
            if(KOVA_RT_PURE_TYPES AND _kova_pure_${pack})
                list(APPEND objects "${directory}/pic/${pure_stem}.o")
            endif()
            if(pack STREQUAL "err")
                foreach(piece IN LISTS _kova_wasm_err_roots)
                    get_filename_component(stem "${piece}" NAME_WE)
                    list(APPEND objects "${directory}/pic/${stem}.o")
                endforeach()
            endif()
            keel_add_wasm_archive("${pack}_${arch}_pic" ${objects})
            if(NOT pack STREQUAL "debug")
                list(APPEND compat_objects ${objects})
            endif()
        endforeach()
        set(math_sources runtime/native/rt_wasm_math.c
            ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
            runtime/native/rt_compress_native.c ${_keel_http_sources})
        keel_compile_wasm_objects(math_objects "${triple}" "${directory}/standalone"
            SOURCES ${math_sources}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h ${_keel_http_headers})
        keel_add_wasm_archive("math_${arch}" ${math_objects})
        keel_compile_wasm_objects(math_pic_objects "${triple}" "${directory}/pic"
            SOURCES ${math_sources} runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h ${_keel_http_headers})
        keel_add_wasm_archive("math_${arch}_pic" ${math_pic_objects})

        # The existing layered compiler loads this single archive and expects
        # the backtrace entry point. Keep those callers working during migration.
        keel_compile_wasm_objects(backtrace "${triple}" "${directory}/compat"
            SOURCES ${_keel_wasm_debug_sources} FLAGS ${pic_flags} -DKEEL_WASM_BACKTRACE_ONLY=1)
        keel_compile_wasm_objects(compat_builtins "${triple}" "${directory}/compat"
            SOURCES runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags} -fvisibility=default)
        keel_add_wasm_archive("core_${arch}" ${compat_objects} ${backtrace} ${compat_builtins})
        keel_compile_wasm_objects(trace "${triple}" "${directory}/standalone"
            SOURCES runtime/native/rt_wasm_trace.c)
        keel_add_wasm_archive("trace_${arch}" ${trace})
    endforeach()
endif()
add_custom_target(keel_rt_wasm DEPENDS ${_keel_wasm_archives})

if(KEEL_PREBUILT_RUNTIME_DIR)
    set(_keel_runtime_link_scope INTERFACE)
    if(KEEL_NATIVE_SANITIZER_TESTS OR KEEL_RUNTIME_SANITIZER)
        message(FATAL_ERROR "Runtime sanitizer tests require source builds without KEEL_PREBUILT_RUNTIME_DIR")
    endif()
else()
set(_keel_runtime_link_scope PUBLIC)
add_library(keel_rt_core_objects OBJECT
    ${_kova_native_micro_sources}
    ${_keel_wasm_task_sources}
    ${_kova_native_collections_sources}
    ${_kova_native_bytes_sources}
    ${_keel_wasm_err_sources}
    ${_keel_wasm_debug_sources}
    runtime/native/rt_types_legacy.c
)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm(32|64)$")
    target_sources(keel_rt_core_objects PRIVATE
        ${_keel_wasm_json_sources} ${_keel_wasm_loader_source})
endif()

add_library(keel_rt_sys_objects OBJECT
    runtime/native/keel_rt.c
    runtime/native/rt_core_pal.c
    runtime/native/rt_stackless_pal.c
    runtime/native/rt_stackless_core.c
    runtime/native/rt_stackless_park.c
    runtime/native/rt_heartbeat.c
    runtime/native/rt_carrier.c
    runtime/native/rt_obs_log_pal.c
    runtime/native/rt_sched.c
    runtime/native/rt_io.c
    runtime/native/kova_pal_io.c
    runtime/native/kova_pal_net.c
    runtime/native/rt_tls_dyn.c
    runtime/native/rt_tls_sansio.c
    ${_keel_http_sources}
    runtime/native/rt_tls_os_roots.c
    runtime/native/kova_pal_tls.c
    runtime/native/kova_pal_fs.c
    runtime/native/rt_fs.c
    runtime/native/rt_host_os.c
    runtime/native/rt_hotpatch.c
    runtime/native/rt_os_crypto.c
    runtime/native/kova_pal_debug_os.c
    runtime/native/rt_host_daemon_pal.c
    runtime/native/kova_pal_fswatch.c
    runtime/native/rt_crypto_openssl.c
    runtime/native/rt_crypto_provider.c
    runtime/native/rt_compress_native.c
    ${_keel_wasm_crypto_sources}
    runtime/native/rt_debug.c
)
target_compile_definitions(keel_rt_sys_objects PRIVATE KEEL_TLS_KOVA_SANSIO)
if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_sources(keel_rt_sys_objects PRIVATE runtime/native/rt_bench_native.c runtime/native/rt_bench_profile.c)
endif()
if(_keel_static_crypto)
    set_source_files_properties(runtime/native/rt_crypto_openssl.c runtime/native/rt_crypto_provider.c
        PROPERTIES COMPILE_DEFINITIONS KEEL_HAS_STATIC_CRYPTO INCLUDE_DIRECTORIES "${_keel_crypto_includes}")
endif()
if(_keel_compress_defs)
    set_source_files_properties(runtime/native/rt_compress_native.c
        PROPERTIES COMPILE_DEFINITIONS "${_keel_compress_defs}" INCLUDE_DIRECTORIES "${_keel_compress_includes}")
endif()
# Standalone Kova links consume the archive without CMake's transitive
# link flags. Resolve optional shared libraries only on the first API call.
if(UNIX AND NOT CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm" AND NOT KOVA_STATIC_DIST)
    if(PkgConfig_FOUND)
        pkg_check_modules(KEEL_PC_NGHTTP2 QUIET libnghttp2)
        pkg_check_modules(KEEL_PC_QUIC QUIET libngtcp2>=1.16 libnghttp3>=1.10
            libngtcp2_crypto_gnutls>=1.16 gnutls>=3.7.2)
    endif()
    find_library(KEEL_NGHTTP2_LIBRARY NAMES nghttp2 HINTS ${KEEL_PC_NGHTTP2_LIBRARY_DIRS})
    if(KEEL_NGHTTP2_LIBRARY AND NOT KEEL_NGHTTP2_LIBRARY MATCHES "\\.a$")
        set_property(SOURCE runtime/native/rt_http2_sansio.c APPEND PROPERTY COMPILE_DEFINITIONS
            KEEL_HAS_NGHTTP2 KEEL_H2_DYNAMIC="${KEEL_NGHTTP2_LIBRARY}")
    endif()
    if(KEEL_PC_QUIC_FOUND)
        foreach(lib IN ITEMS ngtcp2 nghttp3 ngtcp2_crypto_gnutls gnutls)
            find_library(KEEL_${lib}_LIBRARY NAMES ${lib} HINTS ${KEEL_PC_QUIC_LIBRARY_DIRS})
        endforeach()
        if(KEEL_ngtcp2_LIBRARY AND NOT KEEL_ngtcp2_LIBRARY MATCHES "\\.a$"
           AND KEEL_nghttp3_LIBRARY AND NOT KEEL_nghttp3_LIBRARY MATCHES "\\.a$"
           AND KEEL_ngtcp2_crypto_gnutls_LIBRARY AND NOT KEEL_ngtcp2_crypto_gnutls_LIBRARY MATCHES "\\.a$")
            set_source_files_properties(runtime/native/rt_quic_sansio.c PROPERTIES
                INCLUDE_DIRECTORIES "${KEEL_PC_QUIC_INCLUDE_DIRS}"
                COMPILE_DEFINITIONS "KEEL_HAS_NGTCP2;KEEL_HAS_NGHTTP3;KEEL_HAS_NGTCP2_CRYPTO_GNUTLS;KEEL_QUIC_DYNAMIC")
            foreach(lib IN ITEMS ngtcp2 nghttp3 ngtcp2_crypto_gnutls)
                set_property(SOURCE runtime/native/rt_quic_sansio.c APPEND PROPERTY
                    COMPILE_DEFINITIONS KEEL_PATH_${lib}="${KEEL_${lib}_LIBRARY}")
            endforeach()
            if(KEEL_gnutls_LIBRARY AND NOT KEEL_gnutls_LIBRARY MATCHES "\\.a$")
                set_property(SOURCE runtime/native/rt_quic_sansio.c APPEND PROPERTY
                    COMPILE_DEFINITIONS KEEL_PATH_gnutls="${KEEL_gnutls_LIBRARY}")
            endif()
        endif()
    endif()
endif()
# Release executables can select these entry objects ahead of keel_rt.
# The full runtime remains available to diagnostics clients and embedders.
add_library(keel_rt_compact_objects OBJECT
    runtime/native/keel_rt.c runtime/native/rt_debug.c runtime/native/rt_host_os.c)
if(MSVC)
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "/W3")
else()
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "-Wall;-Wextra;-Werror")
endif()
target_compile_definitions(keel_rt_compact_objects PRIVATE KEEL_RT_COMPACT=1)
set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
    "KEEL_RT_BUILD_DIRECTORY=\"${CMAKE_CURRENT_BINARY_DIR}\"")
if(WIN32)
    set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
        "KEEL_WIN_CRT=\"${_keel_msvc_runtime}\"")
endif()
add_library(keel_rt_compact STATIC $<TARGET_OBJECTS:keel_rt_compact_objects>)
add_library(keel_rt_core STATIC $<TARGET_OBJECTS:keel_rt_core_objects>)
add_library(keel_rt_sys STATIC $<TARGET_OBJECTS:keel_rt_sys_objects>)
set_target_properties(keel_rt_compact_objects keel_rt_core_objects keel_rt_sys_objects
    keel_rt_compact keel_rt_core keel_rt_sys PROPERTIES POSITION_INDEPENDENT_CODE ON)
# Only the optional recorder member references the safepoint adapter.
# The off-mode linker leaves both members (including TLS) in the archive.
set(kova_obs_sources runtime/native/kova_obs_ring.c runtime/native/kova_obs_safepoint.c)
add_library(keel_rt STATIC
    ${kova_obs_sources}
    $<TARGET_OBJECTS:keel_rt_core_objects>
    $<TARGET_OBJECTS:keel_rt_sys_objects>
)
set_target_properties(keel_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)
if(MSVC AND CMAKE_C_COMPILER_ARCHITECTURE_ID STREQUAL "x64")
    # Embedded LLD bypasses the compiler driver that supplies 128-bit helpers.
    # Merge the COFF builtins into the runtime shipped with the compiler.
    file(GLOB _keel_sdk_windows_rt_dirs LIST_DIRECTORIES TRUE "$ENV{LLVM_ROOT}/lib/clang/*/lib/windows")
    find_file(KEEL_COFF_BUILTINS NAMES clang_rt.builtins-x86_64.lib
        HINTS ${LLVM_LIBRARY_DIRS} "${LLVM_DIR}/../.." "$ENV{LLVM_ROOT}/lib" ${_keel_sdk_windows_rt_dirs}
        PATH_SUFFIXES "clang/${LLVM_VERSION_MAJOR}/lib/windows"
        NO_DEFAULT_PATH REQUIRED)
    set_property(TARGET keel_rt APPEND PROPERTY STATIC_LIBRARY_OPTIONS "${KEEL_COFF_BUILTINS}")
    set_property(SOURCE runtime/native/rt_core_pal.c APPEND PROPERTY OBJECT_DEPENDS "${KEEL_COFF_BUILTINS}")
endif()
if(KEEL_WASM_CLANG AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64|AMD64|x86_64)$")
    set(_keel_rt_leaf_flags)
    if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux" AND _keel_musl_triple)
        list(APPEND _keel_rt_leaf_flags "--target=${_keel_musl_triple}")
    elseif(CMAKE_C_COMPILER_TARGET)
        list(APPEND _keel_rt_leaf_flags "--target=${CMAKE_C_COMPILER_TARGET}")
    endif()
    if(APPLE)
        foreach(arch IN LISTS CMAKE_OSX_ARCHITECTURES)
            list(APPEND _keel_rt_leaf_flags -arch "${arch}")
        endforeach()
        if(CMAKE_OSX_DEPLOYMENT_TARGET)
            list(APPEND _keel_rt_leaf_flags "-mmacosx-version-min=${CMAKE_OSX_DEPLOYMENT_TARGET}")
        else()
            list(APPEND _keel_rt_leaf_flags -mmacosx-version-min=14.0)
        endif()
    elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
        list(APPEND _keel_rt_leaf_flags -mno-outline-atomics)
    endif()
    set(_keel_rt_arch_dir "${CMAKE_CURRENT_SOURCE_DIR}/runtime/arch")
    set(_keel_rt_arch_object "${CMAKE_CURRENT_BINARY_DIR}/keel_rt_arch.o")
    add_custom_command(OUTPUT "${_keel_rt_arch_object}"
        COMMAND "${KEEL_WASM_CLANG}" ${_keel_rt_leaf_flags} -c
                "${_keel_rt_arch_dir}/native.S" -o "${_keel_rt_arch_object}"
        DEPENDS "${_keel_rt_arch_dir}/native.S" "${_keel_rt_arch_dir}/aarch64_aapcs.S"
                "${_keel_rt_arch_dir}/x86_64_sysv.S" "${_keel_rt_arch_dir}/x86_64_windows.S"
        VERBATIM)
    target_sources(keel_rt PRIVATE "${_keel_rt_arch_object}")
    target_sources(keel_rt_sys PRIVATE "${_keel_rt_arch_object}")
endif()
if(_keel_static_crypto AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The native driver links libkeel_rt followed by libkeel_crypto_rt.
    # Only callers of the libcrypto-backed operators pull in its objects.
    set(_keel_crypto_archive
        "${CMAKE_CURRENT_BINARY_DIR}/${CMAKE_STATIC_LIBRARY_PREFIX}keel_crypto_rt${CMAKE_STATIC_LIBRARY_SUFFIX}")
    add_custom_command(OUTPUT "${_keel_crypto_archive}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different
                "${_keel_static_crypto}" "${_keel_crypto_archive}"
        DEPENDS "${_keel_static_crypto}"
        VERBATIM)
    add_custom_target(keel_crypto_rt_stage ALL DEPENDS "${_keel_crypto_archive}")
    add_library(keel_crypto_rt STATIC IMPORTED GLOBAL)
    set_target_properties(keel_crypto_rt PROPERTIES
        IMPORTED_LOCATION "${_keel_crypto_archive}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include")
    add_dependencies(keel_crypto_rt keel_crypto_rt_stage)
elseif(NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The driver expects this archive even when the static backend is absent.
    # The portable operators and operating-system CSPRNG remain available.
    set(_keel_crypto_compat_source "${CMAKE_CURRENT_BINARY_DIR}/keel_crypto_compat.c")
    file(GENERATE OUTPUT "${_keel_crypto_compat_source}"
        CONTENT "typedef int keel_crypto_compat_translation_unit;\n")
    add_library(keel_crypto_rt STATIC "${_keel_crypto_compat_source}")
    keel_enable_warnings(keel_crypto_rt)
endif()
if(WIN32 AND TARGET keel_crypto_rt)
    target_link_libraries(keel_crypto_rt INTERFACE crypt32)
endif()
foreach(runtime_archive IN ITEMS keel_rt_core keel_rt_sys keel_rt)
    target_include_directories(${runtime_archive} PUBLIC runtime/abi/include)
endforeach()
# Embedded LLD links generated executables directly, without the compiler
# driver's builtins archive. Generate inline atomics for the Linux arm64
# runtime archives that those executables consume.
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
    set(_keel_rt_atomic_flags -mno-outline-atomics)
endif()
foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)
    target_include_directories(${runtime_objects} PRIVATE runtime/abi/include)
    set_target_properties(${runtime_objects} PROPERTIES POSITION_INDEPENDENT_CODE ON)
    target_compile_options(${runtime_objects} PRIVATE ${_keel_rt_atomic_flags})
    if(MSVC)
        target_compile_options(${runtime_objects} PRIVATE /Gy)
    else()
        # Dynamic-library builds embed this archive. Runtime internals must never
        # become part of the shared library's exported symbol set.
        target_compile_options(${runtime_objects} PRIVATE -ffunction-sections -fdata-sections -fvisibility=hidden)
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            target_compile_definitions(${runtime_objects} PRIVATE _GNU_SOURCE)
        endif()
    endif()
    if(APPLE)
        # The runtime ships inside generated programs, whose deployment target can
        # be older than the compiler host and its LLVM and LLD dependencies.
        if(CMAKE_OSX_DEPLOYMENT_TARGET)
            set(_keel_macos_program_min_version "${CMAKE_OSX_DEPLOYMENT_TARGET}")
        else()
            set(_keel_macos_program_min_version "14.0")
            target_compile_options(${runtime_objects} PRIVATE "-mmacosx-version-min=${_keel_macos_program_min_version}")
        endif()
    endif()
    if(WIN32)
        target_compile_definitions(${runtime_objects} PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
        if(MSVC)
            target_compile_options(${runtime_objects} PRIVATE /utf-8 /experimental:c11atomics)
        endif()
    endif()
endforeach()
if(NOT MSVC)
    foreach(runtime_objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects keel_rt_compact_objects)
        target_compile_options(${runtime_objects} PRIVATE -fexceptions)
    endforeach()
endif()
add_library(keel_rt_obs_stub STATIC runtime/native/rt_obs_stub.c ${kova_obs_sources})
if(WIN32)
    target_link_libraries(keel_rt PUBLIC advapi32)
    target_link_libraries(keel_rt_obs_stub PUBLIC advapi32)
endif()
if(WIN32)
    target_sources(keel_rt_obs_stub PRIVATE runtime/native/rt_obs_uds_windows.c)
    # The portable seed still imports the COFF UDS fallback. Keep its input
    # upstream of the compiler that produces the native observation object.
    add_library(keel_rt_obs_uds STATIC runtime/native/rt_obs_uds_windows.c)
    target_include_directories(keel_rt_obs_uds PRIVATE runtime/abi/include)
    keel_enable_warnings(keel_rt_obs_uds)
endif()
target_include_directories(keel_rt_obs_stub PUBLIC runtime/abi/include)
set_target_properties(keel_rt_obs_stub PROPERTIES POSITION_INDEPENDENT_CODE ON)
keel_enable_warnings(keel_rt_obs_stub)
if(UNIX)
    target_compile_options(keel_rt_obs_stub PRIVATE
        -Os -ffunction-sections -fdata-sections -fvisibility=hidden ${_keel_rt_atomic_flags})
endif()
endif()

if(WIN32)
    set(_keel_rt_system_libraries ws2_32 bcrypt synchronization)
else()
    find_package(Threads REQUIRED)
    set(_keel_rt_system_libraries Threads::Threads ${CMAKE_DL_LIBS})
    if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
        list(APPEND _keel_rt_system_libraries "${KOVA_MUSL_SYSROOT}/lib/libunwind.a")
    endif()
    if(NOT KEEL_PREBUILT_RUNTIME_DIR)
        target_link_libraries(keel_rt_sys_objects PRIVATE Threads::Threads)
        target_link_libraries(keel_rt_core_objects PRIVATE Threads::Threads)
        target_link_libraries(keel_rt_compact_objects PRIVATE Threads::Threads)
    endif()
endif()
foreach(runtime_archive IN ITEMS keel_rt_sys keel_rt)
    target_link_libraries(${runtime_archive} ${_keel_runtime_link_scope}
        ${_keel_rt_system_libraries} keel_crypto_rt)
    if(MSVC)
        # C++ callers of the native runtime must allow traps to unwind through C linkage.
        target_compile_options(${runtime_archive} INTERFACE "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endif()
endforeach()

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

set(_keel_has_llvm_jitlink FALSE)
if("LLVMJITLink" IN_LIST LLVM_AVAILABLE_LIBS OR "jitlink" IN_LIST LLVM_AVAILABLE_LIBS)
    set(_keel_has_llvm_jitlink TRUE)
endif()
set(_keel_bridge_libs ${_keel_llvm_toolchain_libs})
if(NOT _keel_lld_is_shared AND (NOT KEEL_LINK_LLVM_DYLIB OR WIN32))
    set(_keel_extra_bridge_components asmparser bitreader bitwriter ${KEEL_LLVM_TARGETS})
    if(_keel_has_llvm_jitlink)
        list(APPEND _keel_extra_bridge_components jitlink)
    endif()
    llvm_map_components_to_libnames(_keel_bridge_components ${_keel_extra_bridge_components})
    list(REMOVE_ITEM _keel_bridge_components ${_keel_bridge_libs})
    list(APPEND _keel_bridge_libs ${_keel_bridge_components})
endif()
endif()

if(KEEL_SHARED_LLVM_BRIDGE)
    include(cmake/KeelSharedLlvmBridge.cmake)
    if(NOT _keel_prebuilt_shared_bridge)
        keel_select_shared_bridge_cxx_runtime()
    endif()
endif()
if(_keel_development_config AND NOT _keel_compiler_only AND NOT _keel_prebuilt_shared_bridge)
    keel_toolchain_sdk_inputs(_keel_bridge_sdk_inputs ${_keel_bridge_libs} ${_keel_bridge_cxx_libs})
endif()
if(_keel_bridge_sdk_inputs)
    file(GLOB_RECURSE _keel_bridge_sources CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge/*")
    list(APPEND _keel_bridge_sources "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/hotpatch_reloc_core.h")
    if(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_filename "${CMAKE_SHARED_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_SHARED_LIBRARY_SUFFIX}")
    else()
        set(_keel_bridge_filename "${CMAKE_STATIC_LIBRARY_PREFIX}keel_llvm_bridge${CMAKE_STATIC_LIBRARY_SUFFIX}")
        set(_keel_bridge_cache_mode FINGERPRINT_ONLY)
    endif()
    keel_toolchain_cache(llvm-bridge "${_keel_bridge_filename}" CXX ${_keel_bridge_cache_mode}
        INPUTS ${_keel_bridge_sources} ${_keel_bridge_sdk_inputs} "${CMAKE_CURRENT_LIST_FILE}"
            ${KEEL_PREBUILT_LLVM_BRIDGE}
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/KeelSharedLlvmBridge.cmake"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/keel_llvm_bridge.exports"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/keel_llvm_bridge.map"
        OPTIONS "${LLVM_PACKAGE_VERSION}" "${LLVM_DIR}" "${LLD_DIR}"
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
    add_library(keel_llvm_bridge STATIC IMPORTED)
    set_target_properties(keel_llvm_bridge PROPERTIES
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
    target_link_libraries(keel_llvm_bridge INTERFACE ${_keel_bridge_libs} "${_keel_bridge_cxx_runtime}")
else()
    if(KEEL_LAZY_LLVM_BRIDGE)
        set(_keel_bridge_impl_target kova_llvm_bridge)
        add_library(kova_llvm_bridge SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        set(_keel_bridge_impl_target keel_llvm_bridge)
        add_library(keel_llvm_bridge SHARED compiler/backend/llvm/bridge/llvm_bridge.cpp)
    else()
        set(_keel_bridge_impl_target keel_llvm_bridge)
        add_library(keel_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge.cpp)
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
    target_include_directories(${_keel_bridge_impl_target} PRIVATE runtime/native)
    target_include_directories(${_keel_bridge_impl_target} SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
    target_compile_definitions(${_keel_bridge_impl_target} PRIVATE ${LLVM_DEFINITIONS_LIST})
    if(APPLE AND CMAKE_OSX_DEPLOYMENT_TARGET AND (KOVA_STATIC_TOOLCHAIN OR KEEL_SHARED_LLVM_BRIDGE OR KEEL_LAZY_LLVM_BRIDGE))
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE
            KOVA_MACOS_DEPLOYMENT_TARGET="${CMAKE_OSX_DEPLOYMENT_TARGET}")
    endif()
    if("WebAssembly" IN_LIST LLVM_TARGETS_TO_BUILD)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KEEL_LLVM_BRIDGE_HAS_WASM)
    endif()
    if(_keel_has_llvm_jitlink)
        target_compile_definitions(${_keel_bridge_impl_target} PRIVATE KEEL_LLVM_BRIDGE_HAS_JITLINK)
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
        set_target_properties(kova_llvm_bridge PROPERTIES
            LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}")
        if(APPLE)
            set_target_properties(kova_llvm_bridge PROPERTIES
                MACOSX_RPATH ON INSTALL_NAME_DIR "@rpath" BUILD_WITH_INSTALL_NAME_DIR ON)
            target_link_options(kova_llvm_bridge PRIVATE "LINKER:-dead_strip")
        endif()
        if(_keel_rpaths AND UNIX)
            set_target_properties(kova_llvm_bridge PROPERTIES
                BUILD_RPATH "${_keel_rpaths}"
                INSTALL_RPATH "${_keel_rpaths}")
        endif()
        add_library(keel_llvm_bridge STATIC compiler/backend/llvm/bridge/llvm_bridge_lazy.c)
        target_include_directories(keel_llvm_bridge PUBLIC compiler/backend/llvm/bridge)
        target_compile_definitions(keel_llvm_bridge PRIVATE
            KOVA_LLVM_BRIDGE_LIB_NAME="$<TARGET_FILE_NAME:kova_llvm_bridge>"
            KOVA_LLVM_BRIDGE_DEFAULT_PATH="$<TARGET_FILE:kova_llvm_bridge>")
        if(UNIX AND NOT APPLE)
            target_link_libraries(keel_llvm_bridge INTERFACE ${CMAKE_DL_LIBS} pthread)
        endif()
        keel_enable_warnings(keel_llvm_bridge)
        add_dependencies(keel_llvm_bridge kova_llvm_bridge)
    elseif(KEEL_SHARED_LLVM_BRIDGE)
        keel_configure_shared_llvm_bridge()
        if(_keel_selected_bridge_dir)
            set_target_properties(keel_llvm_bridge PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${_keel_selected_bridge_dir}")
            keel_publish_toolchain_cache(keel_llvm_bridge llvm-bridge)
        endif()
    endif()
endif()
endif()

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


