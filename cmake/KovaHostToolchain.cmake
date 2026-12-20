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

