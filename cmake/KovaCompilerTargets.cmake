# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -m unittest tests/tooling/test_arch_ratchet.py tests/cli/test_r22_tls_sansio.py && git diff --check
# Keep the tracked output in a subdirectory so the Ninja phony target can
# share the public executable's basename without generating legacy aliases.
# Out-of-tree compilers cannot find the checkout by walking up from the
# executable. Keep the pointer beside each build binary, never install it.
get_filename_component(_kova_public_bin_dir "${_keel_public_exe}" DIRECTORY)
set(_kova_bin_dirs "${CMAKE_CURRENT_BINARY_DIR}" "${_keel_stage1_dir}" "${_kova_public_bin_dir}")
list(REMOVE_DUPLICATES _kova_bin_dirs)
list(FILTER _kova_bin_dirs EXCLUDE REGEX "^$")
foreach(_dir IN LISTS _kova_bin_dirs)
    file(GENERATE OUTPUT "${_dir}/kova-source-root.txt" CONTENT "${CMAKE_CURRENT_SOURCE_DIR}")
endforeach()

set(_kova_obs_copy)
set(_kova_query_root "${CMAKE_CURRENT_SOURCE_DIR}")
set(_kova_public_env)
set(_kova_query_outputs)
set(_kova_query_stage)
set(_kova_query_deps compiler/query_fingerprints.kova)
set(_kova_public_deps)
if(KOVA_GENERATED_QUERY_FINGERPRINTS)
    # Stage-1 still uses the checked-in module to break the dependency cycle.
    # Only the public compiler needs the constants for the packaged indexes.
    set(_kova_query_root "${CMAKE_CURRENT_BINARY_DIR}/query-sources")
    set(_kova_query_outputs "${_kova_query_root}/compiler/query_fingerprints.kova")
    set(_kova_query_stage COMMAND "${CMAKE_COMMAND}" "-Dsource=${CMAKE_CURRENT_SOURCE_DIR}"
        -P "${CMAKE_CURRENT_SOURCE_DIR}/cmake/StageQuerySources.cmake")
    set(_kova_query_deps cmake/StageQuerySources.cmake CMakeLists.txt
        ${_keel_bootstrap_source_deps} ${_kova_rt_sources})
    # Use the same path identity as the self-link working directory. On macOS
    # /tmp and /private/tmp otherwise load two copies of each stage1 module.
    file(REAL_PATH "${CMAKE_CURRENT_BINARY_DIR}" _kova_real_binary_dir)
    set(_kova_sdk_root "${_kova_real_binary_dir}/query-sources")
    set(_kova_public_env "KOVA_INSTALLED_ROOT=${_kova_sdk_root}"
        "KOVA_SOURCE_ROOT=${_kova_sdk_root}" "KEEL_SOURCE_ROOT=${_kova_sdk_root}"
        "KOVA_STD_DIR=${_kova_sdk_root}/std" "KEEL_STD_DIR=${_kova_sdk_root}/std")
endif()
if(NOT _keel_compiler_only)
    set(_kova_public_deps kova_rt kova_rt_compact kova_crypto_rt kova_rt_core)
endif()
if(KOVA_COMPILER_OBS_LITE AND NOT _keel_compiler_only)
    # Stage 1 can be relinked from a cached object. Generate symbols at the
    # final self-link so the build ID and RVAs describe the public binary.
    set(_kova_obs_sym "${_keel_public_exe}.kova_sym")
    set(_kova_obs_flag --obs=lite)
    set(_kova_obs_copy COMMAND "${CMAKE_COMMAND}" -E copy_if_different
        "${_kova_obs_sym}" "${_keel_public_alias}.kova_sym")
endif()
if(_kova_obs_sym OR KOVA_GENERATED_QUERY_FINGERPRINTS OR (TARGET keel_seed_budget_override AND NOT _keel_compiler_only))
    set(_kova_self_link OUTPUT "${_keel_public_exe}" ${_kova_obs_sym}
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_public_dir}"
        COMMAND ${_keel_stage1_bootstrap_env} ${_kova_public_env}
                "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KOVA_NO_CACHE=1"
                "${_keel_stage1_exe}" build "${_keel_stage1_entry}" --self-link ${_kova_obs_flag}
                "$<IF:$<CONFIG:Debug>,--opt=0,--release>" -o "${_keel_public_exe}"
        WORKING_DIRECTORY "${_kova_query_root}"
        DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll} ${_keel_public_dll}
                "${_keel_backend_rsp}" ${_keel_bootstrap_source_deps}
                ${_kova_public_deps} ${_kova_query_outputs}
        VERBATIM)
    if(_kova_obs_sym)
        add_custom_command(${_kova_self_link}
            JOB_POOL keel_stage1_compile
            COMMENT "Building self-hosted kova with OBS lite")
    elseif(KOVA_GENERATED_QUERY_FINGERPRINTS)
        add_custom_command(${_kova_self_link}
            JOB_POOL keel_stage1_compile
            COMMENT "Building self-hosted kova with generated query fingerprints")
    else()
        add_custom_command(${_kova_self_link}
            JOB_POOL keel_stage1_compile
            COMMENT "Building self-hosted kova")
    endif()
elseif(KOVA_USE_EXACT_DEPFILE AND NOT _keel_compiler_only)
    add_custom_command(OUTPUT "${_keel_public_exe}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_public_dir}"
        COMMAND "${CMAKE_COMMAND}" -E copy "${_keel_stage1_exe}" "${_keel_public_exe}"
        DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll} ${_keel_public_dll}
        VERBATIM)
endif()
add_custom_target(keel_stage1_executable DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll})
add_custom_target(kova ALL
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_keel_public_copy_dep}" "${_keel_public_alias}"
    ${_kova_obs_copy}
    DEPENDS "${_keel_public_copy_dep}" ${_kova_obs_sym} ${_keel_stage1_dll} ${_keel_public_dll}
    VERBATIM
)
if(TARGET kova_rt_obs_stub)
    add_dependencies(kova kova_rt_obs_stub)
endif()
if(KEEL_LAZY_LLVM_BRIDGE AND TARGET kova_llvm_bridge_shared)
    add_dependencies(keel_stage1_executable kova_llvm_bridge_shared)
    add_dependencies(kova kova_llvm_bridge_shared)
endif()
if(_keel_local_bootstrap_cache_enabled AND NOT DEFINED ENV{CI})
    add_custom_command(TARGET kova POST_BUILD
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/update_bootstrap_cache.py"
                --source "${_keel_public_alias}" --dest "${_keel_local_bootstrap_cache_file}"
                --source-root "${CMAKE_CURRENT_SOURCE_DIR}"
        VERBATIM)
endif()
if(TARGET keel_stage_compiler_only_shared_bridge)
    add_dependencies(kova keel_stage_compiler_only_shared_bridge)
endif()
if(KEEL_PREBUILT_STAGE1_COMPILER)
    add_custom_target(keel_stage1_backend DEPENDS "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs})
    add_dependencies(keel_stage1_backend kova_rt kova_rt_compact kova_crypto_rt kova_rt_obs_stub kova_rt_wasm)
    add_dependencies(kova keel_stage1_backend)
endif()
if(KOVA_GENERATED_QUERY_FINGERPRINTS OR (TARGET keel_seed_budget_override AND NOT _keel_compiler_only))
    install(PROGRAMS "${_keel_public_exe}" DESTINATION bin)
else()
    install(PROGRAMS "${_keel_stage1_exe}" DESTINATION bin)
endif()
if(_keel_compiler_only_bridge_install)
    install(FILES "${_keel_compiler_only_bridge_install}" DESTINATION bin)
elseif(KEEL_SHARED_LLVM_BRIDGE AND TARGET kova_llvm_bridge)
    install(FILES "$<TARGET_FILE:kova_llvm_bridge>" DESTINATION bin)
elseif(KEEL_LAZY_LLVM_BRIDGE AND TARGET kova_llvm_bridge_shared)
    install(FILES "$<TARGET_FILE:kova_llvm_bridge_shared>" DESTINATION bin)
endif()

# The public compiler reads this generated data at runtime. Keep the std
# battery inputs on the packaging target, outside the Stage-1 compile edge.
set(_kova_query_index "${CMAKE_CURRENT_BINARY_DIR}/index/std_query.index")
set(_kova_query_recipes "${CMAKE_CURRENT_BINARY_DIR}/index/std_query_recipes.index")
set(_kova_query_examples "${CMAKE_CURRENT_BINARY_DIR}/index/std_query_examples.kova")
set(_kova_query_inputs ${_keel_std_sources} ${_keel_extension_sources})
list(JOIN _kova_query_inputs "\n" _kova_query_sources)
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/kova_std_query_sources.txt"
    CONTENT "@_kova_query_sources@\n" @ONLY)
add_custom_command(OUTPUT "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}" ${_kova_query_outputs}
    ${_kova_query_stage}
    COMMAND "${_keel_stage1_exe}" query --reindex
        --root "${_kova_query_root}"
        --out "${_kova_query_index}" --doc-examples "${_kova_query_examples}"
        --update-fingerprints
    DEPENDS "${_keel_stage1_exe}" ${_keel_stage1_dll} ${_keel_compiler_only_bridge_files} ${_kova_query_inputs}
        contracts/std_core_manifest.json compiler/kova_s1.kova ${_kova_query_deps}
        "${CMAKE_CURRENT_BINARY_DIR}/kova_std_query_sources.txt"
    JOB_POOL keel_stage1_compile
    VERBATIM
    COMMENT "Generating the offline std query index and doc-tests")
add_custom_target(std-query-index DEPENDS "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}" ${_kova_query_outputs})
add_dependencies(kova std-query-index)
install(FILES "${_kova_query_index}" "${_kova_query_recipes}" "${_kova_query_examples}" DESTINATION index)

# The prebuilt compiler and response file provide the inputs for the same
# Stage-1 rules above without configuring the native toolchain.
if(_keel_compiler_only)
    return()
endif()

# Bootstrap DAG: native C archives + bridge -> seed helper / Stage-0 -> the
# compiler for Kova runtime objects -> kova_rt_core -> public kova.
# The native toolchain does a final Stage-1 link using the Kova archive. Stage-2/3 and user
# programs find the same archive beside kova_rt.
# A cached Stage-1/runtime supplies only the upstream inputs to the same DAG.
# Native subsystem export roots compile their imported Kova implementation
# into kova_rt_core. Observation has a separate native archive.
set(_keel_obs_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/c_abi_exports.kova")
file(GLOB _kova_rt_subsystem_candidates CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/*/c_abi_exports.kova")
list(REMOVE_ITEM _kova_rt_subsystem_candidates "${_keel_obs_exports}")
set(_kova_rt_subsystem_roots)
foreach(piece IN LISTS _kova_rt_subsystem_candidates)
    string(REGEX REPLACE "\\.(kova|keel)$" "" stem "${piece}")
    keel_source_path(selected "${stem}")
    list(APPEND _kova_rt_subsystem_roots "${selected}")
endforeach()
list(APPEND _kova_rt_subsystem_roots ${_kova_native_debug_os_roots}
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/host/cache_c_abi_exports.kova")
list(REMOVE_DUPLICATES _kova_rt_subsystem_roots)
list(APPEND _kova_rt_subsystem_roots ${_kova_native_core_roots})
list(APPEND _kova_rt_subsystem_roots ${_kova_native_err_roots})
list(APPEND _kova_rt_subsystem_roots "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/log_exports.kova")
# Keep the generated application entry reference in its own archive member.
list(APPEND _kova_rt_subsystem_roots
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/coro/stackless.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/coro/wait_op.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/dispatch.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/deque.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/park.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/timer.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/manager.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/os_scheduler.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/select_abi.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sched/resource_abi.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/text_core.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/text_hooks_native.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/json_strings.kova")
# verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-vt-step0 -j 2 --target test_vtn_abi kova_rt_carrier_sched_tests kova_rt_sched_pressure_tests kova_rt_sched_deque_tests kova_rt_sched_park_tests && build-vt-step0/test_vtn_abi && build-vt-step0/kova_rt_carrier_sched_tests && build-vt-step0/kova_rt_sched_pressure_tests && build-vt-step0/kova_rt_sched_deque_tests && build-vt-step0/kova_rt_sched_park_tests && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && git diff --check
file(GLOB _kova_vt_roots CONFIGURE_DEPENDS
    "runtime/sched/mail.kova" "runtime/sched/shard.kova" "runtime/sched/shard_message.kova"
    "runtime/io/reactor_local.kova" "runtime/sched/edf.kova" "runtime/sched/priority.kova"
    "runtime/sched/policy.kova")
list(APPEND _kova_rt_subsystem_roots ${_kova_vt_roots})
if(KOVA_RT_PURE_TYPES)
    list(APPEND _kova_rt_subsystem_roots
        "${_kova_native_retry_counter}" "${_kova_pure_collections}" "${_kova_pure_bytes}" "${_kova_pure_json}")
endif()
keel_source_path(_kova_rt_wait_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/sync/wait_core_exports")
keel_source_path(_kova_rt_island_exports "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/island")
keel_source_path(_kova_rt_wasm_arena "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_wasm")
list(APPEND _kova_rt_subsystem_roots "${_kova_rt_island_exports}")
keel_source_path(_kova_rt_arena_core "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_core")
keel_source_path(_kova_rt_arena_island "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/arena_island")
list(APPEND _kova_rt_subsystem_roots "${_kova_rt_arena_core}" "${_kova_rt_arena_island}"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/system_allocator.kova"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/mem/perf_counters.kova")
# The intermediate compiler linked with the seed FS stubs can only read
# files. Track all inputs for both observation and core objects in that case.
set(_kova_rt_exact_depfile ${KOVA_USE_EXACT_DEPFILE})
if(_keel_seed_fs_cache_inputs AND NOT KEEL_PREBUILT_STAGE1_COMPILER)
    set(_kova_rt_exact_depfile OFF)
endif()
# Exact depfiles name only the current import closure. Put a deterministic
# source-membership hash in each edge's command line so additions and removals
# invalidate it without relying on filesystem timestamp resolution.
set(_kova_rt_source_membership_args)
if(_kova_rt_exact_depfile)
    keel_source_membership_hash(_kova_rt_source_membership_hash
        ${_kova_rt_sources} ${_keel_shared_core_sources})
    set(_kova_rt_source_membership_args
        --membership-hash "${_kova_rt_source_membership_hash}")
endif()
set(_kova_rt_root "${CMAKE_CURRENT_SOURCE_DIR}/runtime")
set(_kova_rt_sync_opt --release)
if(NOT CMAKE_CONFIGURATION_TYPES AND CMAKE_BUILD_TYPE STREQUAL "Debug")
    set(_kova_rt_sync_opt --opt=0)
endif()
set(_kova_rt_target_args)
if(_keel_musl_triple)
    list(APPEND _kova_rt_target_args "--target=${_keel_musl_triple}")
elseif(APPLE)
    set(_kova_rt_macos_min "${CMAKE_OSX_DEPLOYMENT_TARGET}")
    if(NOT _kova_rt_macos_min)
        set(_kova_rt_macos_min "14.0")
    endif()
    if(KOVA_RT_PURE_TYPES)
        # Kova reads the second component for cfg unless it is a recognized
        # vendor. LLVM reads the versioned macOS component for deployment.
        list(APPEND _kova_rt_target_args "--target=${CMAKE_SYSTEM_PROCESSOR}-macos-macosx${_kova_rt_macos_min}")
    else()
        list(APPEND _kova_rt_target_args "--target=${CMAKE_SYSTEM_PROCESSOR}-apple-macosx${_kova_rt_macos_min}")
    endif()
endif()
# The standalone observation archive needs its Kova objects even when the
# native core archive comes from the cache.
set(_keel_obs_roots "${_keel_obs_exports}")
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    foreach(stem IN ITEMS flight_recorder flight_watchdog)
        list(APPEND _keel_obs_roots "${CMAKE_CURRENT_SOURCE_DIR}/runtime/obs/${stem}.kova")
        list(APPEND _keel_flight_objects "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/obs_${stem}${CMAKE_C_OUTPUT_EXTENSION}")
    endforeach()
endif()
foreach(source IN LISTS _keel_obs_roots)
    get_filename_component(stem "${source}" NAME_WE)
    set(object "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/obs_${stem}${CMAKE_C_OUTPUT_EXTENSION}")
    set(source_deps ${_kova_rt_sources} ${_keel_shared_core_sources})
    set(rewrite)
    set(depfile_arg)
    set(depfile_keyword)
    if(_kova_rt_exact_depfile)
        set(source_deps "${source}" "${_keel_rewrite_depfile}")
        set(rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
            ${_kova_rt_source_membership_args} "${object}.d" "${object}")
        keel_depfile_args("${object}.d")
    endif()
    add_custom_command(OUTPUT "${object}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${CMAKE_CURRENT_BINARY_DIR}/kova_rt"
        COMMAND ${_keel_stage1_bootstrap_env} "KOVA_NO_CACHE=1" "${_keel_runtime_compiler}" build "${source}"
            --emit-obj --export-only --release ${_kova_rt_target_args} -o "${object}" ${depfile_arg}
        ${rewrite}
        DEPENDS "${_keel_runtime_compiler}" "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
            ${_keel_stage1_dll} ${source_deps}
        ${depfile_keyword}
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        COMMENT "Compiling native Kova observation object ${stem}"
        VERBATIM)
    set_source_files_properties("${object}" PROPERTIES GENERATED TRUE EXTERNAL_OBJECT TRUE)
    # Imported observation archives already contain these objects. Linux
    # still needs the standalone flight objects for the core and its tests.
    if(NOT KEEL_PREBUILT_RUNTIME_DIR)
        target_sources(kova_rt_obs_stub PRIVATE "${object}")
    endif()
endforeach()
# Use relative paths and content digests so this stamp survives a checkout
# move and detects file additions, edits, and removals before using an archive.
set(_kova_rt_source_manifest "${CMAKE_CURRENT_BINARY_DIR}/kova_rt_core.inputs")
set(_kova_rt_inputs
    "${CMAKE_SYSTEM_NAME}/${CMAKE_SYSTEM_PROCESSOR}/${CMAKE_BUILD_TYPE}/${_kova_rt_sync_opt}/${_kova_rt_target_args}\n${KEEL_RUNTIME_CORE_PRODUCER_KEY}\n")
if(KOVA_RT_PURE_TYPES)
    set(_kova_rt_types_cache_option "KOVA_RT_PURE_TYPES=ON")
    string(APPEND _kova_rt_inputs "${_kova_rt_types_cache_option}\n")
endif()
string(APPEND _kova_rt_inputs "native-core=kova\n")
string(APPEND _kova_rt_inputs "native-obs=separate-archive-with-crc\n")
file(SHA256 "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt" _kova_rt_recipe_digest)
string(APPEND _kova_rt_inputs "runtime-core-recipe=${_kova_rt_recipe_digest}\n")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${_kova_rt_sources})
foreach(source IN LISTS _kova_rt_sources)
    file(RELATIVE_PATH relative "${CMAKE_CURRENT_SOURCE_DIR}" "${source}")
    file(SHA256 "${source}" digest)
    string(APPEND _kova_rt_inputs "${digest} ${relative}\n")
endforeach()
file(CONFIGURE OUTPUT "${_kova_rt_source_manifest}" CONTENT "@_kova_rt_inputs@" @ONLY NEWLINE_STYLE UNIX)

# The seed and Stage-1 link native archives. Compile the freestanding Wasm
# packs after Stage-1 exists so the packs do not feed back into bootstrap.
if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    set(_kova_wasm_pieces "${_kova_rt_island_exports}"
        "${_kova_rt_wasm_arena}" ${_kova_wasm_err_roots}
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/text_core.kova"
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/text_hooks_wasm.kova")
    if(KOVA_RT_PURE_TYPES)
        list(APPEND _kova_wasm_pieces "${_kova_pure_micro}" "${_kova_pure_collections}"
             "${_kova_pure_bytes}" "${_kova_pure_json}")
    endif()
    foreach(arch IN ITEMS wasm32 wasm64)
        if(NOT KEEL_HAS_RUNTIME_${arch})
            continue()
        endif()
        foreach(variant IN ITEMS standalone pic)
            set(directory "${CMAKE_CURRENT_BINARY_DIR}/${arch}/${variant}")
            set(archive_mode standalone)
            set(variant_pieces ${_kova_wasm_pieces})
            if(variant STREQUAL "pic")
                set(archive_mode layered)
            else()
                list(APPEND variant_pieces
                    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/json_strings.kova"
                    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/types/json_buf_wasm.kova"
                    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/debug/sim_wasm.kova")
            endif()
            foreach(piece IN LISTS variant_pieces)
                get_filename_component(stem "${piece}" NAME_WE)
                add_custom_command(OUTPUT "${directory}/${stem}.o"
                    COMMAND "${CMAKE_COMMAND}" -E make_directory "${directory}"
                    COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_exe}" build "${piece}"
                        "--target=${arch}-unknown-unknown" --opt=z "--freestanding-archive=${archive_mode}"
                        --emit-obj -o "${directory}/${stem}.o"
                    DEPENDS "${_keel_stage1_exe}" "${_keel_backend_rsp}" ${_keel_stage1_dll}
                        "${piece}" ${_kova_rt_sources} "${_kova_rt_source_manifest}"
                    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
                    VERBATIM)
            endforeach()
        endforeach()
    endforeach()
endif()
add_dependencies(kova kova_rt_wasm)

set(_kova_rt_cached FALSE)
if(KEEL_PREBUILT_RUNTIME_CORE_DIR AND NOT CMAKE_CONFIGURATION_TYPES)
    set(_kova_rt_cached_archive "${KEEL_PREBUILT_RUNTIME_CORE_DIR}/libkova_rt_core.a")
    set(_kova_rt_cached_inputs "${KEEL_PREBUILT_RUNTIME_CORE_DIR}/kova_rt_core.inputs")
    if(EXISTS "${_kova_rt_cached_archive}" AND EXISTS "${_kova_rt_cached_inputs}")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_kova_rt_cached_inputs}")
        file(SHA256 "${_kova_rt_cached_inputs}" _kova_rt_expected_inputs)
        file(SHA256 "${_kova_rt_source_manifest}" _kova_rt_current_inputs)
        if(_kova_rt_current_inputs STREQUAL _kova_rt_expected_inputs)
            set(_kova_rt_cached TRUE)
        endif()
    endif()
elseif(_keel_development_config AND NOT KEEL_PREBUILT_RUNTIME_DIR AND _keel_llvm-bridge_cache_key)
    # The C PAL and its ABI headers are inputs to the Kova objects even
    # though the native archive keeps their object files separately.
    file(GLOB_RECURSE _kova_rt_cache_sources CONFIGURE_DEPENDS
        "${_kova_rt_root}/*.c" "${_kova_rt_root}/*.h" "${_kova_rt_root}/*.inc"
        "${_kova_rt_root}/*.def" "${_kova_rt_root}/*.S" "${_kova_rt_root}/*.ll")
    if(KEEL_PREBUILT_STAGE1_COMPILER)
        set(_kova_rt_producer_kind prebuilt-binary)
        set(_kova_rt_producer "${KEEL_PREBUILT_STAGE1_COMPILER}")
    elseif(_keel_restored_stage1_object)
        set(_kova_rt_producer_kind restored-object)
        set(_kova_rt_producer "${_keel_restored_stage1_object}")
    elseif(KEEL_BOOTSTRAP_FROM_SEED AND NOT KOVA_BOOTSTRAP)
        # The local producer is content-addressed by its portable seed,
        # compiler inputs and native link recipe. A user-supplied Stage-0
        # may load additional inputs that this build cannot fingerprint.
        set(_kova_rt_producer_kind portable-seed)
        set(_kova_rt_producer "${KEEL_BOOTSTRAP_SEED}" ${_keel_stage1_sources}
            ${_keel_tier0_sources} "${_keel_tier0_manifest}"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/prepare_stage0_std.py"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/seed_fetch.py"
            "${CMAKE_CURRENT_SOURCE_DIR}/cmake/stage0_std.zip"
            "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/stage0_atomic.kova")
    endif()
    if(_kova_rt_producer AND "$ENV{KOVA_LLVM_BRIDGE_WORKER_EXE}" STREQUAL "")
        # Verify local static SDK inputs again on publication. The shared
        # bridge verifies its own inputs when published.
        if(NOT KEEL_SHARED_LLVM_BRIDGE)
            list(APPEND _kova_rt_producer ${_keel_bridge_sdk_inputs})
        endif()
        kova_toolchain_cache(runtime-core libkova_rt_core.a C
            INPUTS ${_kova_rt_cache_sources} ${_kova_rt_sources}
                ${_kova_rt_producer} ${KEEL_PREBUILT_LLVM_BRIDGE} "${CMAKE_CURRENT_SOURCE_DIR}/CMakeLists.txt"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/boot_from_bc.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_wait_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_udp_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_carrier_wait_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_causal_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_cold_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_mem_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_types_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_cancel_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_sched_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_io_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_fs_cache_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_debug_os_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_llvm_bridge_compat.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_core_compat.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_sim_stubs.c"
                "${CMAKE_CURRENT_SOURCE_DIR}/bootstrap/seed_flight_compat.c"
                ${_keel_seed_context_source}
                "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_backend_rsp.py"
                "${CMAKE_CURRENT_SOURCE_DIR}/scripts/ci_cache_helper.py"
            OPTIONS "${PROJECT_VERSION}" "${_kova_rt_producer_kind}" "${_keel_llvm-bridge_cache_key}"
                "${KEEL_CACHE_STAGE1_OBJECTS}" "${KOVA_BOOTSTRAP_CGU_COUNT}"
                ${_kova_rt_types_cache_option}
                ${_kova_rt_sync_opt} ${_kova_rt_target_args})
        if(_keel_runtime-core_cache_hit)
            set(_kova_rt_cached TRUE)
            set(_kova_rt_cached_archive "${_keel_runtime-core_cache_artifact}")
        endif()
    endif()
endif()
if(_kova_rt_cached)
    message(STATUS "Using cached Kova runtime archive")
    set(_kova_rt_archive "${CMAKE_CURRENT_BINARY_DIR}/libkova_rt_core.a")
    keel_stage_cached_file("${_kova_rt_cached_archive}" "${_kova_rt_archive}" ${_keel_runtime-core_cache_manifest})
    add_custom_target(keel_restore_kova_rt_core DEPENDS "${_kova_rt_archive}")
    add_library(kova_rt_core STATIC IMPORTED GLOBAL)
    set_target_properties(kova_rt_core PROPERTIES IMPORTED_LOCATION "${_kova_rt_archive}")
    add_dependencies(kova_rt_core keel_restore_kova_rt_core)
    install(FILES "${_kova_rt_archive}" DESTINATION lib)
else()
    set(_kova_rt_objects)
    foreach(piece IN ITEMS "${_kova_rt_wait_exports}" ${_kova_rt_subsystem_roots})
        file(RELATIVE_PATH piece_name "${_kova_rt_root}" "${piece}")
        string(REPLACE "/" "_" piece_name "${piece_name}")
        string(REGEX REPLACE "\\.(kova|keel)$" "" piece_name "${piece_name}")
        # Test the native wait hinge at -O0 in single-config Debug builds.
        # Keep runtime archive members position independent because the public
        # compiler can link them into --shared outputs on ELF and Mach-O.
        set(runtime_opt --shared --release)
        if(piece_name STREQUAL "sync_wait_core_exports" OR piece_name STREQUAL "sync_c_abi_exports")
            set(runtime_opt --shared ${_kova_rt_sync_opt})
        endif()
        set(runtime_target_args ${_kova_rt_target_args})
        set(runtime_launch)
        if(piece IN_LIST _kova_native_debug_os_roots)
            set(runtime_launch ${_kova_native_debug_os_launch})
        endif()
        # These roots use Kova's target_os predicates. Keep the OS component
        # visible to Kova and the versioned deployment component visible to LLVM.
        if(APPLE AND NOT KOVA_RT_PURE_TYPES AND
           (piece_name STREQUAL "err_task_causal" OR piece_name STREQUAL "sync_c_abi_exports" OR
            piece_name STREQUAL "coro_c_abi_exports" OR piece_name STREQUAL "coro_stackless" OR
            piece_name STREQUAL "sched_select_abi" OR piece_name STREQUAL "sched_resource_abi" OR
            piece_name STREQUAL "fs_c_abi_exports" OR piece_name STREQUAL "host_cache_c_abi_exports" OR
            piece_name STREQUAL "net_c_abi_exports" OR piece_name STREQUAL "http_c_abi_exports" OR
            piece_name STREQUAL "types_text_core" OR piece_name STREQUAL "types_json_strings"))
            list(TRANSFORM runtime_target_args REPLACE "-apple-macosx" "-macos-macosx")
        endif()
        set(object "${CMAKE_CURRENT_BINARY_DIR}/kova_rt/${piece_name}${CMAKE_C_OUTPUT_EXTENSION}")
        set(source_deps ${_kova_rt_sources} "${_kova_rt_source_manifest}" "${_keel_runtime-core_cache_manifest}")
        set(rewrite)
        set(depfile_arg)
        set(depfile_keyword)
        if(_kova_rt_exact_depfile)
            set(source_deps "${piece}" "${_keel_rewrite_depfile}" "${_keel_runtime-core_cache_manifest}")
            set(rewrite COMMAND "${Python3_EXECUTABLE}" "${_keel_rewrite_depfile}"
                ${_kova_rt_source_membership_args} "${object}.d" "${object}")
            keel_depfile_args("${object}.d")
        endif()
        add_custom_command(OUTPUT "${object}"
            COMMAND "${CMAKE_COMMAND}" -E make_directory "${CMAKE_CURRENT_BINARY_DIR}/kova_rt"
            COMMAND ${_keel_stage1_bootstrap_env} "KOVA_NO_CACHE=1" ${runtime_launch} "${_keel_runtime_compiler}" build "${piece}"
                    --emit-obj --export-only ${runtime_opt} ${runtime_target_args} -o "${object}" ${depfile_arg}
            ${rewrite}
            DEPENDS "${_keel_runtime_compiler}" "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
                ${_keel_stage1_dll} ${source_deps}
            ${depfile_keyword}
            WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
            COMMENT "Compiling Kova runtime object ${piece_name}"
            VERBATIM)
        list(APPEND _kova_rt_objects "${object}")
    endforeach()
    set_source_files_properties(${_kova_rt_objects} PROPERTIES GENERATED TRUE EXTERNAL_OBJECT TRUE)
    add_library(kova_rt_core STATIC ${_kova_rt_objects} ${_keel_flight_objects})
    set_target_properties(kova_rt_core PROPERTIES LINKER_LANGUAGE C PREFIX "lib" SUFFIX ".a")
    if(_keel_runtime-core_cache_artifact)
        kova_publish_toolchain_cache(kova_rt_core runtime-core)
    endif()
    install(TARGETS kova_rt_core ARCHIVE DESTINATION lib)
endif()
if(TARGET keel_bootstrap_wait_core)
    # The relink reuses the object produced by the legacy bootstrap compiler.
    set(_keel_stage1_seed_budget_override)
    if(TARGET keel_seed_budget_override)
        set(_keel_stage1_seed_budget_override "$<TARGET_OBJECTS:keel_seed_budget_override>")
    endif()
    keel_link_stage1("${_keel_stage1_exe}" kova OPTIMIZED BOOTSTRAP_OBJECT LINK_RUNTIME_CORE
        RELINK_OBJECT "${_keel_stage1_dir}/kova.o"
        LINK_INPUTS ${_keel_stage1_seed_budget_override})
endif()
add_dependencies(kova kova_rt_core)

if(APPLE AND NOT KOVA_STATIC_TOOLCHAIN AND NOT KEEL_PREBUILT_RUNTIME_DIR
   AND TARGET kova_rt_core_objects AND TARGET kova_rt_sys_objects)
    # Build a shared runtime library alongside libkova_rt.a so Debug builds
    # can link dynamically without scanning static runtime archives.
    # Recompile the C runtime objects without -fvisibility=hidden so the dylib
    # exports the runtime ABI, while static archives stay hidden for user dylibs.
    add_library(kova_rt_shared SHARED)
    foreach(objects IN ITEMS kova_rt_core_objects kova_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(kova_rt_shared PRIVATE ${sources})
    endforeach()
    # Keep pure sink-local clock calibration available to `-O0 --obs=off` builds
    # without pulling the collector ring pool into the shared runtime dylib.
    target_sources(kova_rt_shared PRIVATE runtime/native/kova_obs_export_clock.c)
    if(_keel_rt_arch_object)
        target_sources(kova_rt_shared PRIVATE "${_keel_rt_arch_object}")
    endif()
    if(_kova_blake3_asm_objects)
        target_sources(kova_rt_shared PRIVATE ${_kova_blake3_asm_objects})
    endif()
    target_include_directories(kova_rt_shared PRIVATE runtime/abi/include)
    target_compile_options(kova_rt_shared PRIVATE
        -ffunction-sections -fdata-sections -fexceptions ${_keel_rt_atomic_flags})
    if(NOT CMAKE_OSX_DEPLOYMENT_TARGET AND _keel_macos_program_min_version)
        target_compile_options(kova_rt_shared PRIVATE
            "-mmacosx-version-min=${_keel_macos_program_min_version}")
        target_link_options(kova_rt_shared PRIVATE
            "-mmacosx-version-min=${_keel_macos_program_min_version}")
    endif()
    set_target_properties(kova_rt_shared PROPERTIES
        OUTPUT_NAME kova_rt
        LINKER_LANGUAGE C
        LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}"
        INSTALL_NAME_DIR "@rpath"
        BUILD_WITH_INSTALL_RPATH ON
        POSITION_INDEPENDENT_CODE ON
    )
    target_link_options(kova_rt_shared PRIVATE
        "-Wl,-exported_symbol,_keel_*"
        "-Wl,-exported_symbol,_kova_*"
        "-Wl,-exported_symbol,_kovar_*"
        "-Wl,-dead_strip"
    )
    target_link_libraries(kova_rt_shared PRIVATE
        "-Wl,-force_load,$<TARGET_FILE:kova_rt_core>"
        ${_keel_rt_system_libraries}
        kova_crypto_rt
    )
    if(TARGET kova_rt_compress_codecs)
        target_link_libraries(kova_rt_shared PRIVATE kova_rt_compress_codecs)
    endif()
    add_dependencies(kova_rt_shared kova_rt_core)
    # The force_load linker flag orders the build but does not track archive changes.
    set_property(TARGET kova_rt_shared APPEND PROPERTY LINK_DEPENDS "$<TARGET_FILE:kova_rt_core>")
    add_dependencies(kova kova_rt_shared)
    install(FILES "$<TARGET_FILE:kova_rt_shared>" DESTINATION lib)
endif()

# Package the Kova-produced core independently of the native PAL. The
# bootstrap compiler only exposes CBPIR for the root of each object build.
function(kova_profile_runtime mode)
    set(objects "")
    set(inputs "")
    set(reports "")
    set(patches "")
    set(profile_input "")
    if(NOT mode MATCHES "^(train|use)$" OR CMAKE_CROSSCOMPILING)
        message(FATAL_ERROR "Expected a native train or use runtime")
    endif()
    if(KOVA_PGO_REQUIRE_RUNTIME OR KEEL_PREBUILT_RUNTIME_DIR)
        message(FATAL_ERROR "Partial runtime coverage: compatible full training bundle unavailable")
    endif()
    message(STATUS "Partial runtime PGO coverage: eligible root CBPIR function entries only")
    find_program(KOVA_PGO_CLANG clang HINTS "${LLVM_TOOLS_BINARY_DIR}" "${LLVM_DIR}/../../../bin" REQUIRED)
    find_program(KOVA_PGO_LINK llvm-link HINTS "${LLVM_TOOLS_BINARY_DIR}" "${LLVM_DIR}/../../../bin" REQUIRED)
    set(dir "${CMAKE_CURRENT_BINARY_DIR}/kpgo/${mode}")
    file(MAKE_DIRECTORY "${dir}")
    set(tool "${dir}/plan${CMAKE_EXECUTABLE_SUFFIX}")
    set(producer "${_keel_stage1_exe}")
    set(tool_deps kova_rt_core kova_rt kova_rt_obs_stub)
    if(KEEL_PREBUILT_STAGE1_COMPILER)
        set(producer "${KEEL_PREBUILT_STAGE1_COMPILER}")
        set(tool_deps)
    endif()
    set(env "${CMAKE_COMMAND}" -E env "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
        "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KOVA_CGU_JOBS=2")
    set(profile_code "let profile = \"\"")
    if(mode STREQUAL "use")
        if(NOT EXISTS "${KOVA_PGO_RUNTIME_PROFILE}")
            message(FATAL_ERROR "KOVA_PGO_RUNTIME_PROFILE must name a complete v2 profile")
        endif()
        configure_file("${KOVA_PGO_RUNTIME_PROFILE}" "${dir}/input.kpgo" COPYONLY)
        set(profile_code "let profile = read_raw(\"input.kpgo\")?")
        set(profile_input "${dir}/input.kpgo")
    endif()
    # The native planner is built by the application compiler. Use its
    # resolved target, or the deployment map for non-default build flags.
    set(KOVA_PGO_TARGET_MAP "" CACHE FILEPATH "Application attribution map for runtime training and use")
    set(map_args)
    set(map_output)
    if(KOVA_PGO_TARGET_MAP)
        configure_file("${KOVA_PGO_TARGET_MAP}" "${dir}/target.map" COPYONLY)
    else()
        set(map_args "--pgo-map=target.map")
        set(map_output "${dir}/target.map")
    endif()
    set(units "")
    set(manifest "coverage=partial root-entries-only\narchive=libkova_rt_core_${mode}.a\n")
    set(roots "${_kova_rt_wait_exports}" ${_kova_rt_subsystem_roots})
    list(REMOVE_DUPLICATES roots)
    list(SORT roots)
    # Capture the root IR separately from imported modules. Reassemble the
    # entire object after instrumentation so no imported definitions are lost.
    file(CONFIGURE OUTPUT "${dir}/link.cmake" CONTENT [=[
file(GLOB modules "${name}.ir/pkg_*.ll")
list(SORT modules COMPARE NATURAL)
if(NOT modules)
    message(FATAL_ERROR "No LLVM modules for ${name}")
endif()
list(POP_BACK modules root)
if(NOT compile)
    configure_file("${root}" "${name}.ll" COPYONLY)
else()
    execute_process(COMMAND "${link}" ${modules} "${name}.patched.ll" -o "${name}.bc"
        COMMAND_ERROR_IS_FATAL ANY)
    execute_process(COMMAND "${clang}" -O3 -fPIC -c "${name}.bc" -o "${object}"
        COMMAND_ERROR_IS_FATAL ANY)
endif()
]=] @ONLY)
    foreach(piece IN LISTS roots)
        file(RELATIVE_PATH path "${_kova_rt_root}" "${piece}")
        string(REPLACE "/" "_" name "${path}")
        string(REGEX REPLACE "\\.(kova|keel)$" "" name "${name}")
        if(KOVA_PGO_RUNTIME_MODULES AND NOT name IN_LIST KOVA_PGO_RUNTIME_MODULES)
            continue()
        endif()
        set(excluded false)
        # Until typed annotation metadata is available fail closed on any
        # protected root instead of dropping individual source attributes.
        file(STRINGS "${piece}" protected REGEX "@(no_pgo|constant_time|sensitive)")
        if(protected OR name STREQUAL "obs_kpgo")
            set(excluded true)
        endif()
        set(launch)
        if(piece IN_LIST _kova_native_debug_os_roots)
            set(launch ${_kova_native_debug_os_launch})
        endif()
        set(object "${dir}/${name}${CMAKE_C_OUTPUT_EXTENSION}")
        add_custom_command(OUTPUT "${dir}/${name}.pir" "${dir}/${name}.ll"
            COMMAND "${CMAKE_COMMAND}" -E rm -rf "${dir}/${name}.ir"
            COMMAND ${env} ${launch} "KOVA_EMIT_LLVM_DIR=${dir}/${name}.ir" "${producer}" build "${piece}"
                --emit-obj --export-only --shared --opt=0 ${_kova_rt_target_args}
                --emit-cbpir "${name}.pir" --emit-llvm -o "${name}.unpatched.o"
            COMMAND "${CMAKE_COMMAND}" "-Dname=${name}" -P link.cmake
            DEPENDS "${producer}" "${dir}/link.cmake" ${_kova_rt_sources} ${tool_deps}
            WORKING_DIRECTORY "${dir}" VERBATIM)
        list(APPEND inputs "${dir}/${name}.pir" "${dir}/${name}.ll")
        string(APPEND units "    runtime_unit(\"${name}\", read_raw(\"${name}.pir\")?, t, profile, ${excluded})?\n"
            "    parts.push(read_raw(\"${name}.kpgo\")?)\n")
        string(APPEND manifest "${name}${CMAKE_C_OUTPUT_EXTENSION} ${path} ${name}.kpgo ${name}.coverage\n")
        list(APPEND reports "${dir}/${name}.kpgo" "${dir}/${name}.coverage")
        list(APPEND patches "${dir}/${name}.patched.ll")
        add_custom_command(OUTPUT "${object}"
            COMMAND "${CMAKE_COMMAND}" "-Dname=${name}" "-Dobject=${object}" "-Dlink=${KOVA_PGO_LINK}"
                "-Dclang=${KOVA_PGO_CLANG}" -Dcompile=ON -P link.cmake
            DEPENDS "${dir}/${name}.patched.ll" "${dir}/link.cmake"
            WORKING_DIRECTORY "${dir}" VERBATIM)
        list(APPEND objects "${object}")
    endforeach()
    if(NOT objects)
        message(FATAL_ERROR "No runtime modules selected")
    endif()
    file(CONFIGURE OUTPUT "${dir}/members.txt" CONTENT "@manifest@" @ONLY)
    file(CONFIGURE OUTPUT "${dir}/plan.kova" CONTENT [=[
import stage1.pgo.kpgo_attribution.{attribution_open}
import stage1.pgo.kpgo_raw.{runtime_unit, runtime_catalog}
import stage1.pgo.kpgo_recover.{read_raw}
import stage1.storage.vec.{DomainVec}

fn plan() -> Result[void, String] {
    let deployment = attribution_open(read_raw("target.map")?)?
    defer deployment.destroy()
    let t = deployment.catalog.target
    @profile_code@
    let parts = DomainVec[String].new()
    defer parts.drop()
@units@
    return runtime_catalog(parts, t)
}

pub fn main() -> i32 {
    plan() catch err { println(err); return 1 }
    return 0
}
]=] @ONLY)
    add_custom_command(OUTPUT "${tool}" ${map_output}
        COMMAND ${env} "${producer}" build --opt=0 plan.kova ${map_args} -o "${tool}"
        DEPENDS "${producer}" "${dir}/plan.kova" ${_keel_stage1_sources} ${tool_deps}
        WORKING_DIRECTORY "${dir}" VERBATIM)
    add_custom_command(OUTPUT "${dir}/runtime.kpgo" "${dir}/offsets.c" ${reports} ${patches}
        COMMAND "${tool}" DEPENDS "${tool}" "${dir}/target.map" ${inputs} ${profile_input}
        WORKING_DIRECTORY "${dir}" VERBATIM)
    set_source_files_properties(${objects} PROPERTIES GENERATED TRUE EXTERNAL_OBJECT TRUE)
    set(lib "kova_rt_core_${mode}")
    add_library(${lib} STATIC ${objects} ${_keel_flight_objects})
    set_target_properties(${lib} PROPERTIES LINKER_LANGUAGE C PREFIX "lib" SUFFIX ".a")
    if(mode STREQUAL "train")
        target_sources(${lib} PRIVATE "${dir}/offsets.c")
        target_link_libraries(${lib} INTERFACE kova_train)
    endif()
    add_library(kova_rt_selected_core ALIAS ${lib})
    install(TARGETS ${lib} ARCHIVE DESTINATION lib)
    install(FILES "${dir}/members.txt" "${dir}/runtime.kpgo" ${reports} DESTINATION lib/kpgo/${mode})
endfunction()

if(KOVA_PGO_RUNTIME STREQUAL "normal")
    add_library(kova_rt_selected_core ALIAS kova_rt_core)
else()
    kova_profile_runtime("${KOVA_PGO_RUNTIME}")
endif()
