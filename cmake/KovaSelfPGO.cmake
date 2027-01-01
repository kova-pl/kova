# Opt in with -DCMAKE_PROJECT_kova_INCLUDE=<absolute path>/KovaSelfPGO.cmake.
# Resolve the normal compiler and its runtime only after their definitions.
include_guard(GLOBAL)

function(kova_self_pgo)
    if(CMAKE_CROSSCOMPILING)
        message(FATAL_ERROR "Self-PGO requires a native build with the KPGO collector")
    endif()
    if(_keel_compiler_only)
        get_filename_component(sdk "${KEEL_BOOTSTRAP_BACKEND_RSP}" DIRECTORY)
        set(runtime "${sdk}/libkova_rt.a" "${sdk}/libkova_rt_core.a" "${sdk}/libkova_crypto_rt.a")
        set(collector "${sdk}/libkova_train.a")
        set(archive libkova_rt.a)
    else()
        set(runtime "$<TARGET_FILE:kova_rt>" "$<TARGET_FILE:kova_rt_core>" "$<TARGET_FILE:kova_crypto_rt>")
        set(collector "$<TARGET_FILE:kova_train>")
        set(archive "$<TARGET_FILE_NAME:kova_rt>")
    endif()
    set(root "${CMAKE_CURRENT_BINARY_DIR}/self-pgo")
    file(MAKE_DIRECTORY "${root}")
    file(REAL_PATH "${root}" root)
    set(train "${root}/kova-pgo-train${CMAKE_EXECUTABLE_SUFFIX}")
    set(opt "${root}/kova-pgo-opt${CMAKE_EXECUTABLE_SUFFIX}")
    set(raw "${root}/compiler.kpgo")
    set(merged "${root}/merged.kpgo")
    set(base "${_keel_public_alias}")
    # The planner fingerprints the runtime at --opt=0. Keep Darwin's
    # debug dylib out of both that map and the self-linked targets.
    set(static_rt "KOVA_DEBUG_STATIC_RT=1")
    set(env ${_keel_stage1_bootstrap_env} ${_kova_public_env} "${static_rt}"
        "KOVA_DAEMON=0" "KOVA_CGU_JOBS=2" "KOVA_NO_CACHE=1")
    # Keep the entry relative to the query root, just like the regular
    # self-link. On Darwin the build directory may be a /tmp alias.
    set(source compiler/kova_s1.kova)
    list(GET runtime 0 normal_runtime)
    set(KOVA_SELF_PGO_WORKLOAD "${CMAKE_CURRENT_SOURCE_DIR}/tests/pgo/use.kova" CACHE FILEPATH
        "Kova source compiled by the instrumented compiler")
    file(REAL_PATH "${KOVA_SELF_PGO_WORKLOAD}" workload)
    set(holdout "${CMAKE_CURRENT_SOURCE_DIR}/examples/hello.kova")
    if(workload STREQUAL holdout)
        message(FATAL_ERROR "Self-PGO workload overlaps verification input")
    endif()

    # kova_profile_runtime consumes its profile at configure time. Isolate
    # variants so neither replaces the ordinary runtime or its target alias.
    foreach(mode train use)
        set(dir "${root}/runtime-${mode}")
        set(profile_args)
        set(previous kova)
        if(mode STREQUAL "use")
            set(previous kova_pgo_merge)
            set(profile_args "-DKOVA_PGO_RUNTIME_PROFILE=${merged}")
        endif()
        add_custom_target(kova_pgo_runtime_${mode}
            COMMAND "${CMAKE_COMMAND}" -S "${CMAKE_CURRENT_SOURCE_DIR}" -B "${dir}" -G "${CMAKE_GENERATOR}"
                -DCMAKE_BUILD_TYPE=Release "-DKEEL_PREBUILT_STAGE1_COMPILER=${base}"
                "-DLLVM_DIR=${LLVM_DIR}" "-DLLD_DIR=${LLD_DIR}"
                "-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY_RELEASE=${dir}"
                "-DKOVA_PGO_RUNTIME=${mode}" ${profile_args}
            # Build the runtime planner with the ordinary SDK. A compiler-only
            # build does not install runtime archives beside the executable.
            COMMAND ${_keel_stage1_bootstrap_env} "${static_rt}" "KOVA_RT_LIB=${normal_runtime}"
                "KOVA_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}" "KOVA_CGU_JOBS=2" "KOVA_DAEMON=0"
                "${CMAKE_COMMAND}" --build "${dir}" --config Release --parallel 2 --target kova_rt_core_${mode}
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different
                ${runtime} "${dir}"
            JOB_POOL keel_stage1_compile VERBATIM)
        add_dependencies(kova_pgo_runtime_${mode} ${previous})
        set(rt_${mode} "KOVA_RT_LIB=${dir}/${archive}")
    endforeach()

    add_custom_target(kova_pgo_train
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${collector}" "${root}/runtime-train"
        COMMAND ${env} "${rt_train}" "${base}" build "${source}" --release --self-link
            --obs=train "--pgo-profile=${raw}" -o "${train}"
        BYPRODUCTS "${train}" WORKING_DIRECTORY "${_kova_query_root}"
        JOB_POOL keel_stage1_compile VERBATIM)
    add_dependencies(kova_pgo_train kova_pgo_runtime_train)

    add_custom_target(kova_pgo_collect
        COMMAND "${CMAKE_COMMAND}" -E rm -f "${raw}"
        COMMAND ${env} "${rt_train}" "${train}" build "${workload}" --release -o "${root}/workload${CMAKE_EXECUTABLE_SUFFIX}"
        BYPRODUCTS "${raw}" JOB_POOL keel_stage1_compile VERBATIM)
    add_dependencies(kova_pgo_collect kova_pgo_train)

    add_custom_target(kova_pgo_merge
        COMMAND ${env} "${base}" pgo merge --input "${raw}" --out "${merged}"
        BYPRODUCTS "${merged}" JOB_POOL keel_stage1_compile VERBATIM)
    add_dependencies(kova_pgo_merge kova_pgo_collect)

    # Only merged evidence crosses the training boundary. The ordinary
    # compiler remains the code generator, including for runtime-use.
    add_custom_target(kova_pgo_opt
        COMMAND ${env} "${rt_use}" "${base}" build "${source}" --release --self-link
            "--pgo-use=${merged}" --pgo-layout=required -o "${opt}"
        BYPRODUCTS "${opt}" WORKING_DIRECTORY "${_kova_query_root}"
        JOB_POOL keel_stage1_compile VERBATIM)
    add_dependencies(kova_pgo_opt kova_pgo_runtime_use)

    add_custom_target(kova_pgo_verify
        COMMAND ${env} "${base}" pgo inspect "${merged}" --format=json
        COMMAND ${env} "${rt_use}" "${opt}" build "${holdout}" -o "${root}/holdout${CMAKE_EXECUTABLE_SUFFIX}"
        COMMAND "${root}/holdout${CMAKE_EXECUTABLE_SUFFIX}"
        JOB_POOL keel_stage1_compile VERBATIM)
    add_dependencies(kova_pgo_verify kova_pgo_opt)
endfunction()

cmake_language(DEFER CALL kova_self_pgo)
