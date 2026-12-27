cmake_minimum_required(VERSION 3.20)
project(kova VERSION 0.5.0 LANGUAGES NONE)

# The project implementation is organized into focused CMake modules.
include(cmake/KovaProject.cmake)

# Serialize every heavy self-hosted compiler and daemon build through a single
# Ninja job-pool slot so self-hosted kova (~12.6 GiB), kova-obsd (~7.4 GiB),
# kova-stage2, and stage1-tests never overlap and OOM 15 GiB Linux CI runners.
get_property(_kova_job_pools GLOBAL PROPERTY JOB_POOLS)
list(FILTER _kova_job_pools EXCLUDE REGEX "^keel_stage1_compile=")
list(APPEND _kova_job_pools "keel_stage1_compile=1")
set_property(GLOBAL PROPERTY JOB_POOLS "${_kova_job_pools}")

if(TARGET kova AND NOT _keel_compiler_only AND NOT CMAKE_CROSSCOMPILING)
    add_test(NAME kov2070_aggregate_construction
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_kov2070.py"
                "${_keel_public_exe}")
    set_tests_properties(kov2070_aggregate_construction PROPERTIES TIMEOUT 300)
endif()

# Keep the training collector and its Kova codec out of normal runtime links.
if(TARGET kova AND NOT _keel_compiler_only AND NOT CMAKE_CROSSCOMPILING)
    set(kpgo_export_obj "${CMAKE_CURRENT_BINARY_DIR}/kpgo_export${CMAKE_C_OUTPUT_EXTENSION}")
    add_custom_command(OUTPUT "${kpgo_export_obj}"
        COMMAND ${_keel_stage1_bootstrap_env} "${_keel_stage1_exe}" build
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
