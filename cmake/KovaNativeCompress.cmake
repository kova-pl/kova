# Kova Native Compression Accelerators (lz4, libdeflate, zstd).
#
# Fetches, SHA-256 verifies, caches, and compiles pinned pure-C99 sources into
# static object libraries embedded into libkova_rt.a (with hidden visibility so
# zero third-party symbols leak out of shared libraries or collide with user
# code). Freestanding / WebAssembly builds compile only the stub ABI and keep
# the pure-Kova std.compress fallback with zero native code bloat.

include_guard(GLOBAL)

option(KOVA_NATIVE_COMPRESS
    "Build pinned pure-C99 native compression accelerators (lz4, libdeflate, zstd) into libkova_rt"
    ON)
option(KOVA_NATIVE_COMPRESS_OFFLINE
    "Do not download missing compression source tarballs during CMake configure"
    OFF)
set(KOVA_NATIVE_COMPRESS_SRC_DIR "" CACHE PATH
    "Optional directory containing pre-extracted lz4-1.10.0, libdeflate-1.24, and zstd-1.5.7 source trees")

set(KOVA_HAS_NATIVE_COMPRESS FALSE)
set(KOVA_HAS_NATIVE_LZ4 FALSE)
set(KOVA_HAS_NATIVE_LIBDEFLATE FALSE)
set(KOVA_HAS_NATIVE_ZSTD FALSE)
set(_kova_native_compress_defs "")
set(_kova_native_compress_includes "")
set(_kova_native_compress_codec_objects "")
set(_kova_native_compress_lz4_dir "")
set(_kova_native_compress_deflate_dir "")
set(_kova_native_compress_zstd_dir "")

function(_kova_compress_resolve_source name version archive_name url sha256 out_dir)
    if(KOVA_NATIVE_COMPRESS_SRC_DIR AND IS_DIRECTORY "${KOVA_NATIVE_COMPRESS_SRC_DIR}/${name}-${version}")
        set(${out_dir} "${KOVA_NATIVE_COMPRESS_SRC_DIR}/${name}-${version}" PARENT_SCOPE)
        return()
    endif()

    set(_cache_base "")
    if(DEFINED KOVA_CACHE_DIR AND NOT "${KOVA_CACHE_DIR}" STREQUAL "")
        set(_cache_base "${KOVA_CACHE_DIR}/native-compress")
    elseif(DEFINED ENV{KOVA_CACHE_DIR} AND NOT "$ENV{KOVA_CACHE_DIR}" STREQUAL "")
        set(_cache_base "$ENV{KOVA_CACHE_DIR}/native-compress")
    elseif(WIN32 AND DEFINED ENV{LOCALAPPDATA} AND NOT "$ENV{LOCALAPPDATA}" STREQUAL "")
        set(_cache_base "$ENV{LOCALAPPDATA}/kova/native-compress")
    elseif(DEFINED ENV{HOME} AND NOT "$ENV{HOME}" STREQUAL "")
        set(_cache_base "$ENV{HOME}/.cache/kova/native-compress")
    else()
        set(_cache_base "${CMAKE_CURRENT_BINARY_DIR}/_kova_compress_cache")
    endif()
    file(TO_CMAKE_PATH "${_cache_base}" _cache_base)
    file(MAKE_DIRECTORY "${_cache_base}")

    set(_archive "${_cache_base}/${archive_name}")
    set(_need_download TRUE)
    if(EXISTS "${_archive}")
        file(SHA256 "${_archive}" _existing_sha)
        if(_existing_sha STREQUAL "${sha256}")
            set(_need_download FALSE)
        else()
            file(REMOVE "${_archive}")
        endif()
    endif()

    if(_need_download)
        if(KOVA_NATIVE_COMPRESS_OFFLINE)
            message(STATUS "Kova native compress (${name} ${version}): archive missing in offline mode, disabling native ${name}")
            set(${out_dir} "" PARENT_SCOPE)
            return()
        endif()
        string(RANDOM LENGTH 8 _rand_suffix)
        set(_tmp_archive "${_cache_base}/.${archive_name}.${_rand_suffix}.tmp")
        message(STATUS "Kova native compress: fetching ${archive_name} ...")
        file(DOWNLOAD "${url}" "${_tmp_archive}"
            EXPECTED_HASH "SHA256=${sha256}"
            TLS_VERIFY ON
            TIMEOUT 90
            STATUS _dl_status)
        list(GET _dl_status 0 _dl_code)
        list(GET _dl_status 1 _dl_msg)
        if(NOT _dl_code EQUAL 0)
            file(REMOVE "${_tmp_archive}")
            message(STATUS "Kova native compress (${name} ${version}): download failed (${_dl_msg}), falling back to pure-Kova")
            set(${out_dir} "" PARENT_SCOPE)
            return()
        endif()
        file(RENAME "${_tmp_archive}" "${_archive}" RESULT _rename_res)
        if(NOT _rename_res EQUAL 0)
            file(REMOVE "${_tmp_archive}")
            if(EXISTS "${_archive}")
                file(SHA256 "${_archive}" _race_sha)
                if(NOT _race_sha STREQUAL "${sha256}")
                    message(STATUS "Kova native compress (${name} ${version}): cache verification failed, falling back to pure-Kova")
                    set(${out_dir} "" PARENT_SCOPE)
                    return()
                endif()
            else()
                set(${out_dir} "" PARENT_SCOPE)
                return()
            endif()
        endif()
    endif()

    set(_extract_root "${CMAKE_CURRENT_BINARY_DIR}/_kova_compress_src")
    set(_src_dir "${_extract_root}/${name}-${version}")
    set(_stamp "${_src_dir}/.kova_extracted_${sha256}_v3")
    if(NOT EXISTS "${_stamp}")
        file(MAKE_DIRECTORY "${_extract_root}")
        file(REMOVE_RECURSE "${_src_dir}")
        file(ARCHIVE_EXTRACT INPUT "${_archive}" DESTINATION "${_extract_root}")
        if(NOT IS_DIRECTORY "${_src_dir}")
            message(STATUS "Kova native compress (${name} ${version}): unexpected archive layout in ${_extract_root}")
            set(${out_dir} "" PARENT_SCOPE)
            return()
        endif()
        # Prune non-library directories (tests/programs/docs/contrib/etc.) and any symlinks
        # so build-tree artifacts contain zero symlinks (Windows Git Bash tar cannot unpack
        # POSIX symlinks such as zstd-1.5.7/tests/cli-tests/bin/unzstd).
        foreach(_prune_dir IN ITEMS
            build contrib doc examples ossfuzz programs scripts tests zlibWrapper)
            if(EXISTS "${_src_dir}/${_prune_dir}" OR IS_SYMLINK "${_src_dir}/${_prune_dir}")
                file(REMOVE_RECURSE "${_src_dir}/${_prune_dir}")
            endif()
        endforeach()
        file(GLOB_RECURSE _extracted_entries LIST_DIRECTORIES true "${_src_dir}/*")
        foreach(_entry IN LISTS _extracted_entries)
            if(IS_SYMLINK "${_entry}")
                file(REMOVE "${_entry}")
            endif()
        endforeach()
        file(WRITE "${_stamp}" "${sha256}\n")
    endif()
    set(${out_dir} "${_src_dir}" PARENT_SCOPE)
endfunction()

function(_kova_compress_patch_libdeflate_visibility src_dir out_dir)
    # Stage a build-tree copy of libdeflate with two minimal compatibility patches:
    # 1. Replace visibility("default") with visibility("hidden") in lib/lib_common.h so
    #    zero libdeflate_* symbols leak from shared libraries.
    # 2. Guard EVEX512/NO_EVEX512 target attributes in lib/x86/cpu_features.h against
    #    Clang 22+, which removed the x86 `evex512` target feature string and drops the
    #    entire target(...) attribute when `,evex512` / `,no-evex512` is present.
    set(_staged "${CMAKE_CURRENT_BINARY_DIR}/_kova_compress_src/libdeflate-hidden")
    set(_src_common "${src_dir}/lib/lib_common.h")
    set(_dst_common "${_staged}/lib/lib_common.h")
    set(_dst_x86_cpu "${_staged}/lib/x86/cpu_features.h")
    set(_stamp "${_staged}/.kova_patched_v3")
    if(NOT EXISTS "${_stamp}" OR NOT EXISTS "${_dst_common}" OR "${_src_common}" IS_NEWER_THAN "${_dst_common}")
        file(REMOVE_RECURSE "${_staged}")
        file(COPY "${src_dir}/" DESTINATION "${_staged}")
        file(READ "${_dst_common}" _common_text)
        string(REPLACE
            "__attribute__((visibility(\"default\")))"
            "__attribute__((visibility(\"hidden\")))"
            _common_text "${_common_text}")
        file(WRITE "${_dst_common}" "${_common_text}")
        if(EXISTS "${_dst_x86_cpu}")
            file(READ "${_dst_x86_cpu}" _x86_text)
            string(REPLACE
                "#if (GCC_PREREQ(14, 0) || CLANG_PREREQ(18, 0, 18000000))"
                "#if (GCC_PREREQ(14, 0) || (CLANG_PREREQ(18, 0, 18000000) && !CLANG_PREREQ(22, 0, 22000000)))"
                _x86_text "${_x86_text}")
            file(WRITE "${_dst_x86_cpu}" "${_x86_text}")
        endif()
        file(WRITE "${_stamp}" "v3\n")
    endif()
    set(${out_dir} "${_staged}" PARENT_SCOPE)
endfunction()

function(_kova_compress_apply_common_flags target)
    set_target_properties(${target} PROPERTIES
        C_STANDARD 11
        C_STANDARD_REQUIRED ON
        POSITION_INDEPENDENT_CODE ON
    )
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
        target_compile_options(${target} PRIVATE -mno-outline-atomics)
    endif()
    if(MSVC)
        target_compile_options(${target} PRIVATE /Gy /utf-8 /W0)
        target_compile_definitions(${target} PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX _CRT_SECURE_NO_WARNINGS)
    else()
        target_compile_options(${target} PRIVATE
            -ffunction-sections -fdata-sections -fvisibility=hidden -w)
        if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
            target_compile_options(${target} PRIVATE -O2)
        endif()
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            target_compile_definitions(${target} PRIVATE _GNU_SOURCE)
        endif()
    endif()
    if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
        target_compile_options(${target} PRIVATE "-mmacosx-version-min=14.0")
    endif()
endfunction()

function(_kova_compress_define_codec_objects prefix lz4_dir deflate_dir zstd_dir out_objects)
    set(_objs "")

    if(lz4_dir AND EXISTS "${lz4_dir}/lib/lz4.c" AND EXISTS "${lz4_dir}/lib/lz4frame.c")
        add_library(${prefix}_lz4_objects OBJECT
            "${lz4_dir}/lib/lz4.c"
            "${lz4_dir}/lib/lz4hc.c"
            "${lz4_dir}/lib/lz4frame.c"
            "${lz4_dir}/lib/xxhash.c"
        )
        target_include_directories(${prefix}_lz4_objects PRIVATE "${lz4_dir}/lib")
        target_compile_definitions(${prefix}_lz4_objects PRIVATE
            XXH_NAMESPACE=KOVA_LZ4_
            LZ4LIB_VISIBILITY=
            LZ4FLIB_VISIBILITY=
        )
        _kova_compress_apply_common_flags(${prefix}_lz4_objects)
        list(APPEND _objs $<TARGET_OBJECTS:${prefix}_lz4_objects>)
    endif()

    if(deflate_dir AND EXISTS "${deflate_dir}/libdeflate.h" AND EXISTS "${deflate_dir}/lib/deflate_compress.c")
        add_library(${prefix}_libdeflate_objects OBJECT
            "${deflate_dir}/lib/utils.c"
            "${deflate_dir}/lib/adler32.c"
            "${deflate_dir}/lib/crc32.c"
            "${deflate_dir}/lib/deflate_compress.c"
            "${deflate_dir}/lib/deflate_decompress.c"
            "${deflate_dir}/lib/gzip_compress.c"
            "${deflate_dir}/lib/gzip_decompress.c"
            "${deflate_dir}/lib/zlib_compress.c"
            "${deflate_dir}/lib/zlib_decompress.c"
            "${deflate_dir}/lib/arm/cpu_features.c"
            "${deflate_dir}/lib/x86/cpu_features.c"
        )
        target_include_directories(${prefix}_libdeflate_objects PRIVATE
            "${deflate_dir}" "${deflate_dir}/lib")
        _kova_compress_apply_common_flags(${prefix}_libdeflate_objects)
        list(APPEND _objs $<TARGET_OBJECTS:${prefix}_libdeflate_objects>)
    endif()

    if(zstd_dir AND EXISTS "${zstd_dir}/lib/zstd.h" AND EXISTS "${zstd_dir}/lib/compress/zstd_compress.c")
        set(_zstd_sources
            "${zstd_dir}/lib/common/debug.c"
            "${zstd_dir}/lib/common/entropy_common.c"
            "${zstd_dir}/lib/common/error_private.c"
            "${zstd_dir}/lib/common/fse_decompress.c"
            "${zstd_dir}/lib/common/pool.c"
            "${zstd_dir}/lib/common/threading.c"
            "${zstd_dir}/lib/common/xxhash.c"
            "${zstd_dir}/lib/common/zstd_common.c"
            "${zstd_dir}/lib/compress/fse_compress.c"
            "${zstd_dir}/lib/compress/hist.c"
            "${zstd_dir}/lib/compress/huf_compress.c"
            "${zstd_dir}/lib/compress/zstd_compress.c"
            "${zstd_dir}/lib/compress/zstd_compress_literals.c"
            "${zstd_dir}/lib/compress/zstd_compress_sequences.c"
            "${zstd_dir}/lib/compress/zstd_compress_superblock.c"
            "${zstd_dir}/lib/compress/zstd_double_fast.c"
            "${zstd_dir}/lib/compress/zstd_fast.c"
            "${zstd_dir}/lib/compress/zstd_lazy.c"
            "${zstd_dir}/lib/compress/zstd_ldm.c"
            "${zstd_dir}/lib/compress/zstd_opt.c"
            "${zstd_dir}/lib/compress/zstd_preSplit.c"
            "${zstd_dir}/lib/compress/zstdmt_compress.c"
            "${zstd_dir}/lib/decompress/huf_decompress.c"
            "${zstd_dir}/lib/decompress/zstd_ddict.c"
            "${zstd_dir}/lib/decompress/zstd_decompress.c"
            "${zstd_dir}/lib/decompress/zstd_decompress_block.c"
        )
        add_library(${prefix}_zstd_objects OBJECT ${_zstd_sources})
        target_include_directories(${prefix}_zstd_objects PRIVATE
            "${zstd_dir}/lib"
            "${zstd_dir}/lib/common"
            "${zstd_dir}/lib/compress"
            "${zstd_dir}/lib/decompress"
        )
        target_compile_definitions(${prefix}_zstd_objects PRIVATE
            ZSTD_LEGACY_SUPPORT=0
            ZSTD_DISABLE_ASM=1
            ZSTDLIB_VISIBILITY=
            ZSTDERRORLIB_VISIBILITY=
            ZDICTLIB_VISIBILITY=
        )
        _kova_compress_apply_common_flags(${prefix}_zstd_objects)
        list(APPEND _objs $<TARGET_OBJECTS:${prefix}_zstd_objects>)
    endif()

    set(${out_objects} "${_objs}" PARENT_SCOPE)
endfunction()

function(kova_setup_native_compress)
    if(NOT KOVA_NATIVE_COMPRESS OR CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm")
        return()
    endif()

    set(_lz4_ver "1.10.0")
    set(_lz4_sha "537512904744b35e232912055ccf8ec66d768639ff3abe5788d90d792ec5f48b")
    set(_lz4_url "https://github.com/lz4/lz4/releases/download/v${_lz4_ver}/lz4-${_lz4_ver}.tar.gz")

    set(_deflate_ver "1.24")
    set(_deflate_sha "a0dda1c4b804742066db07b9510876edd09cc0ca06cdc32c5dfe1b2016a26463")
    set(_deflate_url "https://github.com/ebiggers/libdeflate/releases/download/v${_deflate_ver}/libdeflate-${_deflate_ver}.tar.gz")

    set(_zstd_ver "1.5.7")
    set(_zstd_sha "eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3")
    set(_zstd_url "https://github.com/facebook/zstd/releases/download/v${_zstd_ver}/zstd-${_zstd_ver}.tar.gz")

    _kova_compress_resolve_source(lz4 "${_lz4_ver}" "lz4-${_lz4_ver}.tar.gz" "${_lz4_url}" "${_lz4_sha}" _lz4_dir)
    _kova_compress_resolve_source(libdeflate "${_deflate_ver}" "libdeflate-${_deflate_ver}.tar.gz" "${_deflate_url}" "${_deflate_sha}" _deflate_raw_dir)
    _kova_compress_resolve_source(zstd "${_zstd_ver}" "zstd-${_zstd_ver}.tar.gz" "${_zstd_url}" "${_zstd_sha}" _zstd_dir)

    set(_deflate_dir "")
    if(_deflate_raw_dir AND EXISTS "${_deflate_raw_dir}/lib/lib_common.h")
        _kova_compress_patch_libdeflate_visibility("${_deflate_raw_dir}" _deflate_dir)
    endif()

    set(_defs "")
    set(_includes "")

    if(_lz4_dir AND EXISTS "${_lz4_dir}/lib/lz4.c" AND EXISTS "${_lz4_dir}/lib/lz4frame.c")
        list(APPEND _defs "KOVA_HAS_NATIVE_LZ4=1")
        list(APPEND _includes "${_lz4_dir}/lib")
        set(KOVA_HAS_NATIVE_LZ4 TRUE PARENT_SCOPE)
        set(_kova_native_compress_lz4_dir "${_lz4_dir}" PARENT_SCOPE)
    endif()

    if(_deflate_dir AND EXISTS "${_deflate_dir}/libdeflate.h" AND EXISTS "${_deflate_dir}/lib/deflate_compress.c")
        list(APPEND _defs "KOVA_HAS_NATIVE_LIBDEFLATE=1")
        list(APPEND _includes "${_deflate_dir}")
        set(KOVA_HAS_NATIVE_LIBDEFLATE TRUE PARENT_SCOPE)
        set(_kova_native_compress_deflate_dir "${_deflate_dir}" PARENT_SCOPE)
    endif()

    if(_zstd_dir AND EXISTS "${_zstd_dir}/lib/zstd.h" AND EXISTS "${_zstd_dir}/lib/compress/zstd_compress.c")
        list(APPEND _defs "KOVA_HAS_NATIVE_ZSTD=1")
        list(APPEND _includes "${_zstd_dir}/lib")
        set(KOVA_HAS_NATIVE_ZSTD TRUE PARENT_SCOPE)
        set(_kova_native_compress_zstd_dir "${_zstd_dir}" PARENT_SCOPE)
    endif()

    _kova_compress_define_codec_objects(kova_compress "${_lz4_dir}" "${_deflate_dir}" "${_zstd_dir}" _codec_objects)

    if(_codec_objects)
        add_library(kova_rt_compress_codecs STATIC ${_codec_objects})
        set_target_properties(kova_rt_compress_codecs PROPERTIES POSITION_INDEPENDENT_CODE ON)
        list(APPEND _defs "KOVA_HAS_NATIVE_COMPRESS=1")
        set(KOVA_HAS_NATIVE_COMPRESS TRUE PARENT_SCOPE)
        set(_kova_native_compress_defs "${_defs}" PARENT_SCOPE)
        set(_kova_native_compress_includes "${_includes}" PARENT_SCOPE)
        set(_kova_native_compress_codec_objects "${_codec_objects}" PARENT_SCOPE)
        message(STATUS "Kova native compression accelerators enabled: ${_defs}")
    endif()
endfunction()

function(kova_attach_native_compress_runtime)
    if(NOT KOVA_HAS_NATIVE_COMPRESS)
        return()
    endif()
    set_property(SOURCE runtime/native/kova_compress_abi.c APPEND PROPERTY
        COMPILE_DEFINITIONS ${_kova_native_compress_defs})
    set_property(SOURCE runtime/native/kova_compress_abi.c APPEND PROPERTY
        INCLUDE_DIRECTORIES ${_kova_native_compress_includes})
    set_property(SOURCE runtime/native/rt_compress_native.c APPEND PROPERTY
        COMPILE_DEFINITIONS KOVA_HAS_NATIVE_COMPRESS=1)
    if(TARGET kova_rt)
        target_sources(kova_rt PRIVATE ${_kova_native_compress_codec_objects})
    endif()
    if(TARGET kova_rt_sys)
        target_sources(kova_rt_sys PRIVATE ${_kova_native_compress_codec_objects})
    endif()
endfunction()

# Compiles instrumented (and non-musl when stripping static toolchain flags)
# codec objects directly into a sanitizer runtime archive target.
function(kova_attach_native_compress_sanitizer_target target prefix)
    cmake_parse_arguments(ARG "STRIP_MUSL" "" "SANITIZER_FLAGS" ${ARGN})
    if(NOT KOVA_HAS_NATIVE_COMPRESS OR NOT TARGET ${target})
        return()
    endif()
    _kova_compress_define_codec_objects("${prefix}"
        "${_kova_native_compress_lz4_dir}"
        "${_kova_native_compress_deflate_dir}"
        "${_kova_native_compress_zstd_dir}"
        _san_objects)
    foreach(_sub IN ITEMS lz4 libdeflate zstd)
        if(TARGET "${prefix}_${_sub}_objects")
            if(ARG_SANITIZER_FLAGS)
                target_compile_options("${prefix}_${_sub}_objects" PRIVATE ${ARG_SANITIZER_FLAGS})
            endif()
            if(ARG_STRIP_MUSL AND COMMAND kova_strip_sanitizer_musl_options)
                kova_strip_sanitizer_musl_options("${prefix}_${_sub}_objects")
            endif()
        endif()
    endforeach()
    if(_san_objects)
        target_sources(${target} PRIVATE ${_san_objects})
    endif()
endfunction()
