# verify_cmd: cmake --build build/local-dev --target kova_rt_core_objects && python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B -m unittest discover -s tests/tooling -p "*ratchet*.py" && git diff --check
# 0. runtime: Share source lists between the native core and WASM packs.
set(_keel_wasm_micro_sources
    runtime/native/rt_wasm_core.c
    runtime/native/rt_wasm_waker.c
    runtime/native/rt_mem_storage.c
    runtime/native/rt_retry_counter.c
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
set(_kova_native_micro_sources ${_keel_wasm_micro_sources}
    runtime/native/rt_mem_alloc_system.c
    runtime/native/rt_perf_counters.c runtime/native/rt_mem_caller.c)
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

function(kova_compile_wasm_objects result triple directory)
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

function(kova_add_wasm_archive name)
    set(archive "${CMAKE_CURRENT_BINARY_DIR}/libkova_rt_${name}.a")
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
set(_kova_hash_kdf_sources
    runtime/native/rt_blake3.c
    runtime/native/rt_crc_hw.c
    runtime/native/rt_argon2.c)
set(_kova_hash_kdf_headers
    runtime/native/rt_blake3.h
    runtime/native/rt_crc_hw.h
    runtime/native/rt_argon2.h)
set(_kova_text_simd_sources
    runtime/native/rt_memchr_simd.c)
set(_kova_text_simd_headers
    runtime/native/rt_memchr_simd.h)
if(KEEL_PREBUILT_RUNTIME_DIR)
    keel_import_runtime_archives()
    keel_stage_cached_wasm_archives(_keel_wasm_archives)
elseif(KEEL_WASM_CLANG AND KEEL_WASM_AR)
    file(GLOB _keel_runtime_headers CONFIGURE_DEPENDS
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include/kova/runtime/*.h"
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
            kova_compile_wasm_objects(objects "${triple}" "${directory}"
                SOURCES runtime/native/rt_wasip2.c runtime/core/cpu_features.c
                        ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
                        runtime/native/rt_compress_native.c runtime/native/kova_compress_abi.c ${_keel_http_sources}
                        ${_kova_hash_kdf_sources} ${_kova_text_simd_sources}
                EXTRA_DEPENDS runtime/native/rt_wasm_math.c runtime/native/log_export.h ${_keel_wasm_crypto_headers}
                              runtime/native/rt_compress_native.h runtime/native/kova_compress_abi.h ${_keel_http_headers}
                              ${_kova_hash_kdf_headers} ${_kova_text_simd_headers})
            kova_add_wasm_archive(wasip2 ${objects})
            continue()
        endif()

        set(compat_objects "")
        foreach(pack IN ITEMS micro collections bytes err json debug task)
            set(sources ${_keel_wasm_${pack}_sources})
            if(pack STREQUAL "micro")
                list(APPEND sources runtime/core/cpu_features.c)
            endif()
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
            if(pack STREQUAL "json")
                list(APPEND extra_depends runtime/native/rt_json_strings.inc)
            endif()
            kova_compile_wasm_objects(objects "${triple}" "${directory}/standalone"
                SOURCES ${standalone_sources} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                list(APPEND objects "${directory}/standalone/island.o" "${directory}/standalone/arena_wasm.o"
                    "${directory}/standalone/text_core.o" "${directory}/standalone/text_hooks_wasm.o"
                    "${directory}/standalone/json_strings.o" "${directory}/standalone/json_buf_wasm.o")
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
            kova_add_wasm_archive("${pack}_${arch}" ${objects})
            if(pack STREQUAL "micro")
                list(APPEND sources "${_keel_wasm_loader_source}")
            endif()
            kova_compile_wasm_objects(objects "${triple}" "${directory}/pic"
                SOURCES ${sources} FLAGS ${pack_pic_flags} EXTRA_DEPENDS ${extra_depends})
            if(pack STREQUAL "micro")
                # Member order affects the linked L0 gzip size. Keep the memory objects first.
                list(PREPEND objects "${directory}/pic/island.o" "${directory}/pic/arena_wasm.o")
                list(APPEND objects "${directory}/pic/text_core.o" "${directory}/pic/text_hooks_wasm.o")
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
            kova_add_wasm_archive("${pack}_${arch}_pic" ${objects})
            if(NOT pack STREQUAL "debug")
                list(APPEND compat_objects ${objects})
            endif()
        endforeach()
        set(math_sources runtime/native/rt_wasm_math.c
            ${_keel_wasm_crypto_sources} runtime/native/rt_crypto_provider.c
            runtime/native/rt_compress_native.c runtime/native/kova_compress_abi.c ${_keel_http_sources}
            ${_kova_hash_kdf_sources} ${_kova_text_simd_sources})
        kova_compile_wasm_objects(math_objects "${triple}" "${directory}/standalone"
            SOURCES ${math_sources}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h runtime/native/kova_compress_abi.h ${_keel_http_headers}
                          ${_kova_hash_kdf_headers} ${_kova_text_simd_headers})
        kova_add_wasm_archive("math_${arch}" ${math_objects})
        kova_compile_wasm_objects(math_pic_objects "${triple}" "${directory}/pic"
            SOURCES ${math_sources} runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags}
            EXTRA_DEPENDS ${_keel_wasm_crypto_headers} runtime/native/rt_compress_native.h runtime/native/kova_compress_abi.h ${_keel_http_headers}
                          ${_kova_hash_kdf_headers} ${_kova_text_simd_headers})
        kova_add_wasm_archive("math_${arch}_pic" ${math_pic_objects})

        # The existing layered compiler loads this single archive and expects
        # the backtrace entry point. Keep those callers working during migration.
        kova_compile_wasm_objects(backtrace "${triple}" "${directory}/compat"
            SOURCES ${_keel_wasm_debug_sources} FLAGS ${pic_flags} -DKEEL_WASM_BACKTRACE_ONLY=1)
        kova_compile_wasm_objects(compat_builtins "${triple}" "${directory}/compat"
            SOURCES runtime/native/rt_wasm_builtins.c FLAGS ${pic_flags} -fvisibility=default)
        kova_add_wasm_archive("core_${arch}" ${compat_objects} ${backtrace} ${compat_builtins})
        kova_compile_wasm_objects(trace "${triple}" "${directory}/standalone"
            SOURCES runtime/native/rt_wasm_trace.c)
        kova_add_wasm_archive("trace_${arch}" ${trace})
    endforeach()
endif()
# Out-of-tree compilers also need the loader when invoked outside the source tree.
foreach(loader IN ITEMS keel-loader.mjs keel-wasm-host.mjs)
    configure_file("runtime/wasm/loader/${loader}" "runtime/wasm/loader/${loader}" COPYONLY)
endforeach()
add_custom_target(kova_rt_wasm DEPENDS ${_keel_wasm_archives})

if(KEEL_PREBUILT_RUNTIME_DIR)
    set(_keel_runtime_link_scope INTERFACE)
    if(KEEL_NATIVE_SANITIZER_TESTS OR KEEL_RUNTIME_SANITIZER)
        message(FATAL_ERROR "Runtime sanitizer tests require source builds without KEEL_PREBUILT_RUNTIME_DIR")
    endif()
else()
set(_keel_runtime_link_scope PUBLIC)
add_library(kova_rt_core_objects OBJECT
    runtime/core/cpu_features.c
    runtime/native/rt_lightlock.c
    runtime/native/rt_memops_simd.c
    ${_kova_native_micro_sources}
    ${_keel_wasm_task_sources}
    ${_kova_native_collections_sources}
    ${_kova_native_bytes_sources}
    ${_keel_wasm_err_sources}
    ${_keel_wasm_debug_sources}
    runtime/native/rt_types_legacy.c
)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm(32|64)$")
    target_sources(kova_rt_core_objects PRIVATE
        ${_keel_wasm_json_sources} ${_keel_wasm_loader_source})
endif()

# Compile the PAL's layout assertions against the actual Kova offsets.
foreach(layout IN ITEMS runtime/coro/stackless.kova runtime/sched/manager.kova)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/${layout}")
    file(STRINGS "${layout}" offsets REGEX "^const [STM]_[A-Z_]+: usize = [0-9]+$")
    foreach(offset IN LISTS offsets)
        string(REPLACE "const " "KOVA_" offset "${offset}")
        string(REPLACE ": usize = " "=" offset "${offset}")
        set_property(SOURCE runtime/native/rt_stackless_pal.c APPEND PROPERTY COMPILE_DEFINITIONS "${offset}")
    endforeach()
endforeach()

add_library(kova_rt_sys_objects OBJECT
    runtime/native/keel_rt.c
    runtime/native/rt_core_pal.c
    runtime/native/rt_math_pal.c
    runtime/native/rt_stackless_pal.c
    runtime/native/rt_stackless_core.c
    runtime/native/rt_stackless_park.c
    runtime/native/rt_execution_facts.c
    runtime/native/rt_heartbeat.c
    runtime/native/rt_carrier.c
    runtime/native/rt_obs_log_pal.c
    runtime/native/rt_sched.c
    runtime/native/rt_sched_worker.c
    runtime/native/rt_sched_local.c
    runtime/native/rt_sched_obs.c
    runtime/native/rt_sched_dispatch.c
    runtime/native/rt_sched_extensions.c
    runtime/native/rt_execution_facts.c
    runtime/native/rt_io.c
    runtime/native/kova_pal_io.c
    runtime/native/kova_pal_net.c
    runtime/native/rt_tls_dyn.c
    runtime/native/rt_tls_schannel.c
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
    runtime/native/kova_compress_abi.c
    ${_kova_hash_kdf_sources}
    ${_kova_text_simd_sources}
    runtime/native/blake3/blake3.c
    runtime/native/blake3/blake3_dispatch.c
    runtime/native/blake3/blake3_portable.c
    ${_keel_wasm_crypto_sources}
    runtime/native/rt_debug.c
)
# The shared and sanitizer builds snapshot this source list. Discover only
# required providers before either snapshot, and keep Android in sync.
set(_rt053_s2 run_budget)
set(_rt053_s3 resource resource_ledger task_sidecar reclaim)
set(_rt053_s4 sched_credit)
set(_rt053_s5 sched_fair completion_inbox)
set(_rt053_s6 completion completion_pool)
set(_rt053_s7 sched_precise)
set(_rt053_s8 latency)
foreach(provider IN LISTS _rt053_s2 _rt053_s3 _rt053_s4 _rt053_s5 _rt053_s6 _rt053_s7 _rt053_s8)
    target_sources(kova_rt_sys_objects PRIVATE "runtime/native/rt_${provider}.c")
    list(APPEND _rt053_providers "${provider}")
endforeach()
if(KOVA_RT053_TEST_HOOKS)
    target_compile_definitions(kova_rt_sys_objects PRIVATE KOVA_RT_TEST_HOOKS=1)
endif()

# Each VT provider replaces its own defaults. Track exact filenames so a
# newly added provider triggers reconfiguration without picking up scratch C.
foreach(provider IN ITEMS mail idle tpc policy sysmon)
    file(GLOB provider_source CONFIGURE_DEPENDS "runtime/native/rt_sched_${provider}.c")
    if(provider_source)
        target_sources(kova_rt_sys_objects PRIVATE ${provider_source})
        string(TOUPPER "${provider}" provider_id)
        set_property(SOURCE runtime/native/rt_sched_extensions.c APPEND PROPERTY
            COMPILE_DEFINITIONS "KOVA_SCHED_${provider_id}=1")
    endif()
endforeach()
file(GLOB _kova_vt_helpers CONFIGURE_DEPENDS
    "runtime/native/rt_tpc_affinity.c" "runtime/native/rt_sched_compensate.c")
target_sources(kova_rt_sys_objects PRIVATE ${_kova_vt_helpers})

include(cmake/KovaNativeCompress.cmake)
kova_setup_native_compress()
set(_kova_blake3_core_sources
    runtime/native/rt_blake3.c
    runtime/native/blake3/blake3.c
    runtime/native/blake3/blake3_dispatch.c
    runtime/native/blake3/blake3_portable.c)
set(_kova_blake3_defs "")
if(NOT MSVC)
    list(APPEND _kova_blake3_defs
        "BLAKE3_API=__attribute__((visibility(\"hidden\")))"
        "BLAKE3_PRIVATE=__attribute__((visibility(\"hidden\")))")
endif()
set(_kova_blake3_asm_objects "")
set(_kova_target_arch "${CMAKE_SYSTEM_PROCESSOR}")
if(APPLE AND CMAKE_OSX_ARCHITECTURES)
    list(LENGTH CMAKE_OSX_ARCHITECTURES _kova_osx_arch_count)
    if(_kova_osx_arch_count EQUAL 1)
        set(_kova_target_arch "${CMAKE_OSX_ARCHITECTURES}")
    endif()
elseif(MSVC AND CMAKE_C_COMPILER_ARCHITECTURE_ID)
    set(_kova_target_arch "${CMAKE_C_COMPILER_ARCHITECTURE_ID}")
endif()
if(_kova_target_arch MATCHES "^(aarch64|arm64|AArch64|ARM64)$")
    target_sources(kova_rt_sys_objects PRIVATE runtime/native/blake3/blake3_neon.c)
    list(APPEND _kova_blake3_core_sources runtime/native/blake3/blake3_neon.c)
    list(APPEND _kova_blake3_defs "BLAKE3_USE_NEON=1")
elseif(UNIX AND _kova_target_arch MATCHES "^(x86_64|AMD64|amd64)$")
    set(_kova_blake3_asm_flags -fPIC)
    if(CMAKE_C_COMPILER_ID MATCHES "Clang")
        if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux" AND _keel_musl_triple)
            list(APPEND _kova_blake3_asm_flags "--target=${_keel_musl_triple}")
        elseif(CMAKE_C_COMPILER_TARGET)
            list(APPEND _kova_blake3_asm_flags "--target=${CMAKE_C_COMPILER_TARGET}")
        endif()
    endif()
    if(APPLE)
        foreach(arch IN LISTS CMAKE_OSX_ARCHITECTURES)
            list(APPEND _kova_blake3_asm_flags -arch "${arch}")
        endforeach()
        if(CMAKE_OSX_DEPLOYMENT_TARGET)
            list(APPEND _kova_blake3_asm_flags "-mmacosx-version-min=${CMAKE_OSX_DEPLOYMENT_TARGET}")
        else()
            list(APPEND _kova_blake3_asm_flags -mmacosx-version-min=14.0)
        endif()
    endif()
    foreach(_b3_asm IN ITEMS blake3_sse2_x86-64_unix blake3_sse41_x86-64_unix blake3_avx2_x86-64_unix blake3_avx512_x86-64_unix)
        set(_b3_src "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native/blake3/${_b3_asm}.S")
        set(_b3_obj "${CMAKE_CURRENT_BINARY_DIR}/${_b3_asm}.o")
        add_custom_command(OUTPUT "${_b3_obj}"
            COMMAND "${CMAKE_C_COMPILER}" ${_kova_blake3_asm_flags} -c "${_b3_src}" -o "${_b3_obj}"
            DEPENDS "${_b3_src}"
            VERBATIM)
        list(APPEND _kova_blake3_asm_objects "${_b3_obj}")
    endforeach()
elseif(WIN32 AND _kova_target_arch MATCHES "^([Xx]64|x86_64|AMD64|amd64)$")
    target_sources(kova_rt_sys_objects PRIVATE
        runtime/native/blake3/blake3_sse2.c
        runtime/native/blake3/blake3_avx2.c
        runtime/native/blake3/blake3_avx512.c)
    list(APPEND _kova_blake3_core_sources
        runtime/native/blake3/blake3_sse2.c
        runtime/native/blake3/blake3_avx2.c
        runtime/native/blake3/blake3_avx512.c)
    if(CMAKE_C_COMPILER_ID MATCHES "Clang" OR NOT MSVC)
        target_sources(kova_rt_sys_objects PRIVATE runtime/native/blake3/blake3_sse41.c)
        list(APPEND _kova_blake3_core_sources runtime/native/blake3/blake3_sse41.c)
        set_property(SOURCE runtime/native/blake3/blake3_sse2.c APPEND PROPERTY COMPILE_OPTIONS -msse2)
        set_property(SOURCE runtime/native/blake3/blake3_sse41.c APPEND PROPERTY COMPILE_OPTIONS -msse4.1)
        set_property(SOURCE runtime/native/blake3/blake3_avx2.c APPEND PROPERTY COMPILE_OPTIONS -mavx2)
        set_property(SOURCE runtime/native/blake3/blake3_avx512.c APPEND PROPERTY COMPILE_OPTIONS -mavx512f -mavx512vl)
    else()
        list(APPEND _kova_blake3_defs BLAKE3_NO_SSE41)
        set_property(SOURCE runtime/native/blake3/blake3_avx2.c APPEND PROPERTY COMPILE_OPTIONS /arch:AVX2)
        set_property(SOURCE runtime/native/blake3/blake3_avx512.c APPEND PROPERTY COMPILE_OPTIONS /arch:AVX512)
    endif()
else()
    list(APPEND _kova_blake3_defs BLAKE3_USE_NEON=0 BLAKE3_NO_SSE2 BLAKE3_NO_SSE41 BLAKE3_NO_AVX2 BLAKE3_NO_AVX512)
endif()
if(_kova_blake3_defs)
    set_source_files_properties(${_kova_blake3_core_sources}
        PROPERTIES COMPILE_DEFINITIONS "${_kova_blake3_defs}")
endif()
if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_sources(kova_rt_sys_objects PRIVATE runtime/native/rt_bench_native.c runtime/native/rt_bench_profile.c)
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
# Release executables can select these entry objects ahead of kova_rt.
# The full runtime remains available to diagnostics clients and embedders.
add_library(kova_rt_compact_objects OBJECT
    runtime/native/keel_rt.c runtime/native/rt_debug.c runtime/native/rt_host_os.c)
if(MSVC)
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "/W3")
else()
    set_source_files_properties(runtime/native/rt_host_os.c PROPERTIES COMPILE_OPTIONS "-Wall;-Wextra;-Werror")
endif()
target_compile_definitions(kova_rt_compact_objects PRIVATE KEEL_RT_COMPACT=1)
set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
    "KEEL_RT_BUILD_DIRECTORY=\"${CMAKE_CURRENT_BINARY_DIR}\"")
if(WIN32)
    set_property(SOURCE runtime/native/rt_host_os.c APPEND PROPERTY COMPILE_DEFINITIONS
        "KEEL_WIN_CRT=\"${_keel_msvc_runtime}\"")
endif()
add_library(kova_rt_compact STATIC $<TARGET_OBJECTS:kova_rt_compact_objects>)
add_library(kova_rt_c_core STATIC $<TARGET_OBJECTS:kova_rt_core_objects>)
add_library(kova_rt_sys STATIC $<TARGET_OBJECTS:kova_rt_sys_objects>)
set_target_properties(kova_rt_compact_objects kova_rt_core_objects kova_rt_sys_objects
    kova_rt_compact kova_rt_c_core kova_rt_sys PROPERTIES POSITION_INDEPENDENT_CODE ON)
# Embedded LLD links generated executables directly, without the compiler
# driver's builtins archive. Generate inline atomics for the Linux arm64
# runtime archives that those executables consume.
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$")
    set(_keel_rt_atomic_flags -mno-outline-atomics)
endif()
# Optional pluggable mimalloc PAL archive. Linked ahead of libkova_rt.a when
# --allocator=mimalloc is selected (or auto on Linux Static-Musl non-size builds).
# Never define MI_MALLOC_OVERRIDE because src/alloc-override.c checks #if defined().
if(NOT CMAKE_SYSTEM_PROCESSOR MATCHES "^wasm" AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/third_party/mimalloc/src/static.c")
    add_library(kova_rt_alloc_mimalloc STATIC
        runtime/native/rt_mem_alloc_mimalloc.c
        third_party/mimalloc/src/static.c)
    target_include_directories(kova_rt_alloc_mimalloc PRIVATE
        runtime/abi/include
        runtime/native
        third_party/mimalloc/include)
    target_compile_definitions(kova_rt_alloc_mimalloc PRIVATE
        MI_OVERRIDE=0 MI_OSX_ZONE=0 MI_SECURE=0 MI_DEBUG=0 MI_PADDING=0)
    set_target_properties(kova_rt_alloc_mimalloc PROPERTIES POSITION_INDEPENDENT_CODE ON)
    if(MSVC)
        target_compile_options(kova_rt_alloc_mimalloc PRIVATE /Gy /utf-8 "$<$<NOT:$<CONFIG:Debug>>:/O2>" /U MI_MALLOC_OVERRIDE)
        target_compile_definitions(kova_rt_alloc_mimalloc PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
    else()
        target_compile_options(kova_rt_alloc_mimalloc PRIVATE
            -O2 -UMI_MALLOC_OVERRIDE -ffunction-sections -fdata-sections -fvisibility=hidden
            -fexceptions ${_keel_rt_atomic_flags})
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            target_compile_definitions(kova_rt_alloc_mimalloc PRIVATE _GNU_SOURCE)
        endif()
        if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
            target_compile_options(kova_rt_alloc_mimalloc PRIVATE "-mmacosx-version-min=14.0")
        endif()
    endif()
    set_property(SOURCE third_party/mimalloc/src/static.c APPEND PROPERTY
        COMPILE_OPTIONS "$<$<NOT:$<C_COMPILER_ID:MSVC>>:-w>")
endif()
# Only the optional recorder member references the safepoint adapter.
# The off-mode linker leaves both members (including TLS) in the archive.
set(kova_obs_sources runtime/native/kova_obs_ring.c runtime/native/kova_obs_safepoint.c
    runtime/native/kova_obs_drain.c runtime/native/kova_obs_clock.c
    runtime/native/kova_obs_export_clock.c)
add_library(kova_rt STATIC
    ${kova_obs_sources}
    $<TARGET_OBJECTS:kova_rt_core_objects>
    $<TARGET_OBJECTS:kova_rt_sys_objects>
)
set_target_properties(kova_rt PROPERTIES POSITION_INDEPENDENT_CODE ON)
kova_attach_native_compress_runtime()
if(MSVC AND CMAKE_C_COMPILER_ARCHITECTURE_ID STREQUAL "x64")
    # Embedded LLD bypasses the compiler driver that supplies 128-bit helpers.
    # Merge the COFF builtins into the runtime shipped with the compiler.
    file(GLOB _keel_sdk_windows_rt_dirs LIST_DIRECTORIES TRUE "$ENV{LLVM_ROOT}/lib/clang/*/lib/windows")
    find_file(KEEL_COFF_BUILTINS NAMES clang_rt.builtins-x86_64.lib
        HINTS ${LLVM_LIBRARY_DIRS} "${LLVM_DIR}/../.." "$ENV{LLVM_ROOT}/lib" ${_keel_sdk_windows_rt_dirs}
        PATH_SUFFIXES "clang/${LLVM_VERSION_MAJOR}/lib/windows"
        NO_DEFAULT_PATH REQUIRED)
    set_property(TARGET kova_rt APPEND PROPERTY STATIC_LIBRARY_OPTIONS "${KEEL_COFF_BUILTINS}")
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
    target_sources(kova_rt PRIVATE "${_keel_rt_arch_object}")
    target_sources(kova_rt_sys PRIVATE "${_keel_rt_arch_object}")
endif()
if(_kova_blake3_asm_objects)
    target_sources(kova_rt PRIVATE ${_kova_blake3_asm_objects})
    target_sources(kova_rt_sys PRIVATE ${_kova_blake3_asm_objects})
endif()
if(_keel_static_crypto AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The native driver links libkova_rt followed by libkova_crypto_rt.
    # Only callers of the libcrypto-backed operators pull in its objects.
    set(_keel_crypto_archive
        "${CMAKE_CURRENT_BINARY_DIR}/${CMAKE_STATIC_LIBRARY_PREFIX}kova_crypto_rt${CMAKE_STATIC_LIBRARY_SUFFIX}")
    add_custom_command(OUTPUT "${_keel_crypto_archive}"
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different
                "${_keel_static_crypto}" "${_keel_crypto_archive}"
        DEPENDS "${_keel_static_crypto}"
        VERBATIM)
    add_custom_target(kova_crypto_rt_stage ALL DEPENDS "${_keel_crypto_archive}")
    add_library(kova_crypto_rt STATIC IMPORTED GLOBAL)
    set_target_properties(kova_crypto_rt PROPERTIES
        IMPORTED_LOCATION "${_keel_crypto_archive}"
        INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include")
    add_dependencies(kova_crypto_rt kova_crypto_rt_stage)
elseif(NOT KEEL_PREBUILT_RUNTIME_DIR)
    # The driver expects this archive even when the static backend is absent.
    # The portable operators and operating-system CSPRNG remain available.
    set(_keel_crypto_compat_source "${CMAKE_CURRENT_BINARY_DIR}/kova_crypto_compat.c")
    file(GENERATE OUTPUT "${_keel_crypto_compat_source}"
        CONTENT "typedef int kova_crypto_compat_translation_unit;\n")
    add_library(kova_crypto_rt STATIC "${_keel_crypto_compat_source}")
    keel_enable_warnings(kova_crypto_rt)
endif()
foreach(runtime_archive IN ITEMS kova_rt_c_core kova_rt_sys kova_rt)
    target_include_directories(${runtime_archive} PUBLIC runtime/abi/include)
endforeach()
foreach(runtime_objects IN ITEMS kova_rt_core_objects kova_rt_sys_objects kova_rt_compact_objects)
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
    foreach(runtime_objects IN ITEMS kova_rt_core_objects kova_rt_sys_objects kova_rt_compact_objects)
        target_compile_options(${runtime_objects} PRIVATE -fexceptions)
    endforeach()
endif()
add_library(kova_rt_obs_stub STATIC runtime/native/rt_obs_stub.c ${kova_obs_sources})
if(WIN32)
    target_sources(kova_rt_obs_stub PRIVATE runtime/native/rt_obs_uds_windows.c)
endif()
target_include_directories(kova_rt_obs_stub PUBLIC runtime/abi/include)
set_target_properties(kova_rt_obs_stub PROPERTIES POSITION_INDEPENDENT_CODE ON)
keel_enable_warnings(kova_rt_obs_stub)
if(UNIX)
    target_compile_options(kova_rt_obs_stub PRIVATE
        -Os -ffunction-sections -fdata-sections -fvisibility=hidden ${_keel_rt_atomic_flags})
endif()
endif()

if(WIN32)
    # The portable seed still imports the COFF UDS fallback. Define this target
    # outside the runtime cache-miss block so cache hits can link it as well.
    add_library(kova_rt_obs_uds STATIC runtime/native/rt_obs_uds_windows.c)
    target_include_directories(kova_rt_obs_uds PRIVATE runtime/abi/include)
    keel_enable_warnings(kova_rt_obs_uds)
    target_link_libraries(kova_rt_obs_uds PUBLIC advapi32)
endif()

if(WIN32)
    set(_keel_rt_system_libraries ws2_32 secur32 crypt32 bcrypt synchronization advapi32 user32)
    if(TARGET kova_crypto_rt)
        target_link_libraries(kova_crypto_rt INTERFACE crypt32 user32 advapi32)
    endif()
    if(TARGET kova_rt_obs_stub)
        target_link_libraries(kova_rt_obs_stub ${_keel_runtime_link_scope} advapi32)
    endif()
else()
    find_package(Threads REQUIRED)
    set(_keel_rt_system_libraries Threads::Threads ${CMAKE_DL_LIBS})
    if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
        list(APPEND _keel_rt_system_libraries "${KOVA_MUSL_SYSROOT}/lib/libunwind.a")
    endif()
    if(NOT KEEL_PREBUILT_RUNTIME_DIR)
        target_link_libraries(kova_rt_sys_objects PRIVATE Threads::Threads)
        target_link_libraries(kova_rt_core_objects PRIVATE Threads::Threads)
        target_link_libraries(kova_rt_compact_objects PRIVATE Threads::Threads)
    endif()
endif()
foreach(runtime_archive IN ITEMS kova_rt_sys kova_rt)
    target_link_libraries(${runtime_archive} ${_keel_runtime_link_scope}
        ${_keel_rt_system_libraries} kova_crypto_rt)
    if(MSVC)
        # C++ callers of the native runtime must allow traps to unwind through C linkage.
        target_compile_options(${runtime_archive} INTERFACE "$<$<COMPILE_LANGUAGE:CXX>:/EHsc->")
    endif()
endforeach()

# Dedicated CSPRNG fault-injection object compiled only for tests that exercise
# OS RNG failure propagation. Production archives never include this object or
# define KEEL_CSPRNG_FAULT_INJECTION.
add_library(kova_rt_os_crypto_fault_test_objects OBJECT runtime/native/rt_os_crypto.c)
target_include_directories(kova_rt_os_crypto_fault_test_objects PRIVATE runtime/abi/include)
target_compile_definitions(kova_rt_os_crypto_fault_test_objects PRIVATE KEEL_CSPRNG_FAULT_INJECTION=1)
set_target_properties(kova_rt_os_crypto_fault_test_objects PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_compile_options(kova_rt_os_crypto_fault_test_objects PRIVATE ${_keel_rt_atomic_flags})
if(MSVC)
    target_compile_options(kova_rt_os_crypto_fault_test_objects PRIVATE /Gy /utf-8 /experimental:c11atomics)
else()
    target_compile_options(kova_rt_os_crypto_fault_test_objects PRIVATE
        -ffunction-sections -fdata-sections -fvisibility=hidden -fexceptions)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        target_compile_definitions(kova_rt_os_crypto_fault_test_objects PRIVATE _GNU_SOURCE)
    endif()
endif()
if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
    target_compile_options(kova_rt_os_crypto_fault_test_objects PRIVATE "-mmacosx-version-min=14.0")
endif()
if(WIN32)
    target_compile_definitions(kova_rt_os_crypto_fault_test_objects PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX)
else()
    target_link_libraries(kova_rt_os_crypto_fault_test_objects PRIVATE Threads::Threads)
endif()

function(kova_enable_csprng_fault_test target)
    target_sources(${target} PRIVATE $<TARGET_OBJECTS:kova_rt_os_crypto_fault_test_objects>)
    target_compile_definitions(${target} PRIVATE KEEL_CSPRNG_FAULT_INJECTION=1)
endfunction()

# Stage-1 remains linked against the normal archive. Only final application
# links should use the selected variant through kova_rt_selected_core.
set(KOVA_PGO_RUNTIME "normal" CACHE STRING "Application core archive (normal, train or use)")
set_property(CACHE KOVA_PGO_RUNTIME PROPERTY STRINGS normal train use)
set(KOVA_PGO_RUNTIME_PROFILE "" CACHE FILEPATH "Complete v2 profile for the use archive")
set(KOVA_PGO_RUNTIME_MODULES "" CACHE STRING "Optional runtime member subset for development")
option(KOVA_PGO_REQUIRE_RUNTIME "Reject partial runtime PGO coverage" OFF)
