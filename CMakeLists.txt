# verify_cmd: cmake -S . -B /tmp/bld-053-rt-s0 -G Ninja -DCMAKE_BUILD_TYPE=Release -DKOVA_RT053_TESTS=ON -DKOVA_RT053_TEST_HOOKS=ON && cmake --build /tmp/bld-053-rt-s0 -j 2 --target rt053_all kova_rt_core_mem_tests kova_rt_sched_pressure_tests test_vtn_tpc_sync g11_1b_stackless && ctest --test-dir /tmp/bld-053-rt-s0 -R '^(rt053_.*|kova_rt_core_mem_tests|kova_rt_sched_pressure_tests|test_vtn_tpc_sync|g11_1b_stackless)$' --output-on-failure --no-tests=error
cmake_minimum_required(VERSION 3.20)
project(kova VERSION 0.5.0 LANGUAGES NONE)

option(KOVA_RT053_TESTS "Build runtime 0.5.3 verification targets" OFF)
option(KOVA_RT053_TEST_HOOKS "Enable deterministic runtime test hooks" OFF)

# The project implementation is organized into focused CMake modules.
include(cmake/KovaProject.cmake)

# Serialize every heavy self-hosted compiler and daemon build through a single
# Ninja job-pool slot so self-hosted kova (~12.6 GiB), kova-obsd (~7.4 GiB),
# kova-stage2, and stage1-tests never overlap and OOM 15 GiB Linux CI runners.
get_property(_kova_job_pools GLOBAL PROPERTY JOB_POOLS)
list(FILTER _kova_job_pools EXCLUDE REGEX "^keel_stage1_compile=")
list(APPEND _kova_job_pools "keel_stage1_compile=1")
set_property(GLOBAL PROPERTY JOB_POOLS "${_kova_job_pools}")

# Keep the training collector and its Kova codec out of normal runtime links.
if(TARGET kova AND NOT _keel_compiler_only AND NOT CMAKE_CROSSCOMPILING)
    set(kpgo_export_obj "${CMAKE_CURRENT_BINARY_DIR}/kpgo_export${CMAKE_C_OUTPUT_EXTENSION}")
    add_custom_command(OUTPUT "${kpgo_export_obj}"
        COMMAND ${_keel_stage1_bootstrap_env} "KOVA_NO_CACHE=1" "${_keel_stage1_exe}" build
            compiler/pgo/kpgo_export.kova --emit-obj --export-only --release -o "${kpgo_export_obj}"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS "${_keel_stage1_exe}" compiler/pgo/kpgo_export.kova compiler/pgo/kpgo_codec.kova
        VERBATIM)
    add_library(kova_train STATIC runtime/obs/kpgo.c "${kpgo_export_obj}")
    target_include_directories(kova_train PRIVATE runtime/abi/include)
    set_target_properties(kova_train PROPERTIES PREFIX "lib" SUFFIX ".a")
    add_dependencies(kova kova_train)
    install(TARGETS kova_train ARCHIVE DESTINATION lib)
endif()

if(TARGET test_vtn_abi)
    function(kova_execution_test name)
        add_executable(g11_1b_${name} tests/g11/1b/${name}.c)
        target_include_directories(g11_1b_${name} PRIVATE runtime/native)
        kova_link_test_runtime(g11_1b_${name})
        add_test(NAME g11_1b_${name} COMMAND g11_1b_${name})
    endfunction()
    kova_execution_test(meter)
endif()

# execution_facts.kova is imported by stackless. Link this object before
# kova_rt_core to opt into the instrumented implementation of the same ABI.
if(TARGET kova_rt_core AND _keel_runtime_compiler AND NOT _keel_compiler_only)
    set(_facts_root "${CMAKE_CURRENT_BINARY_DIR}/metered_stackless.kova")
    set(_facts_object "${CMAKE_CURRENT_BINARY_DIR}/metered_stackless${CMAKE_C_OUTPUT_EXTENSION}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS runtime/coro/stackless.kova)
    file(READ runtime/coro/stackless.kova _facts_source)
    string(REGEX MATCHALL "const METERED: bool = false" _facts_matches "${_facts_source}")
    list(LENGTH _facts_matches _facts_count)
    if(NOT _facts_count EQUAL 1 OR NOT _facts_source MATCHES "(^|\n)const METERED: bool = false(\r?\n|$)")
        message(FATAL_ERROR "Expected exactly one default METERED declaration in stackless.kova")
    endif()
    string(REPLACE "const METERED: bool = false" "const METERED: bool = true"
        _facts_source "${_facts_source}")
    file(GENERATE OUTPUT "${_facts_root}" CONTENT "${_facts_source}")
    set(_facts_target ${_kova_rt_target_args})
    if(APPLE AND NOT KOVA_RT_PURE_TYPES)
        list(TRANSFORM _facts_target REPLACE "-apple-macosx" "-macos-macosx")
    endif()
    add_custom_command(OUTPUT "${_facts_object}"
        COMMAND ${_keel_stage1_bootstrap_env} "KOVA_NO_CACHE=1" "${_keel_runtime_compiler}" build "${_facts_root}"
            --emit-obj --export-only --shared --release ${_facts_target} -o "${_facts_object}"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        DEPENDS "${_keel_runtime_compiler}" "${_facts_root}" runtime/coro/execution_facts.kova
            "${_keel_backend_rsp}" ${_kova_rt_sources}
        VERBATIM)
    add_library(kova_rt_metered INTERFACE)
    target_sources(kova_rt_metered INTERFACE "${_facts_object}")
    if(TARGET test_vtn_abi)
        kova_execution_test(stackless)
        target_link_libraries(g11_1b_stackless PRIVATE kova_rt_metered)
        kova_execution_test(policy)
        target_link_libraries(g11_1b_policy PRIVATE kova_rt_metered)
    endif()
endif()

if(TARGET g11_1b_stackless)
    foreach(mode IN ITEMS default metered)
        add_executable(g11_1b_${mode} tests/g11/1b/overhead.c)
        target_include_directories(g11_1b_${mode} PRIVATE runtime/native)
        kova_link_test_runtime(g11_1b_${mode})
        add_test(NAME g11_1b_${mode} COMMAND g11_1b_${mode})
    endforeach()
    target_compile_definitions(g11_1b_metered PRIVATE METERED)
    target_link_libraries(g11_1b_metered PRIVATE kova_rt_metered)
endif()

# Register after both stackless implementations and the preview CTest filter.
if(KOVA_RT053_TESTS)
    if(NOT TARGET kova_rt_metered OR NOT COMMAND kova_register_rt053_tests)
        message(FATAL_ERROR "RT053 tests require the native runtime and both stackless objects")
    endif()
    kova_register_rt053_tests()
endif()
