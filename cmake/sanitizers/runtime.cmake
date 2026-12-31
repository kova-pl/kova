# Loaded by CMAKE_PROJECT_kova_INCLUDE in the sanitizer presets. Defer until
# the native runtime object targets and CTest have been configured.
include_guard(GLOBAL)

function(kova_add_sanitizer_runtime)
    if(NOT UNIX OR CMAKE_CROSSCOMPILING OR
       NOT CMAKE_C_COMPILER_ID MATCHES "^(AppleClang|Clang|GNU)$")
        message(FATAL_ERROR "Runtime sanitizer presets require a native Unix Clang or GCC toolchain")
    endif()
    if(KEEL_RUNTIME_SANITIZER STREQUAL "address,undefined")
        set(expect_sanitizer KEEL_EXPECT_ASAN=1)
        set(sanitizer_environment
            "ASAN_OPTIONS=halt_on_error=1"
            "UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1")
    elseif(KEEL_RUNTIME_SANITIZER STREQUAL "thread")
        set(expect_sanitizer KEEL_EXPECT_TSAN=1)
        set(sanitizer_environment "TSAN_OPTIONS=halt_on_error=1")
    else()
        message(FATAL_ERROR "KEEL_RUNTIME_SANITIZER must be address,undefined or thread (separate builds)")
    endif()

    # Verify the compiler can both instrument C and link the selected runtime.
    include(CheckCSourceCompiles)
    set(CMAKE_TRY_COMPILE_TARGET_TYPE EXECUTABLE)
    set(CMAKE_REQUIRED_FLAGS "${CMAKE_REQUIRED_FLAGS} -fsanitize=${KEEL_RUNTIME_SANITIZER}")
    list(APPEND CMAKE_REQUIRED_LINK_OPTIONS "-fsanitize=${KEEL_RUNTIME_SANITIZER}")
    # Do not let a cached probe hide a changed sanitizer selection/toolchain.
    unset(KEEL_RUNTIME_SANITIZER_SUPPORTED CACHE)
    check_c_source_compiles("int main(void) { return 0; }" KEEL_RUNTIME_SANITIZER_SUPPORTED)
    if(NOT KEEL_RUNTIME_SANITIZER_SUPPORTED)
        message(FATAL_ERROR "The C compiler cannot compile and link -fsanitize=${KEEL_RUNTIME_SANITIZER}")
    endif()

    # Recompile the real native C sources instead of reusing uninstrumented
    # objects. This archive is only for runtime tests: the compiler's
    # embedded linker and the separately built Wasm archives keep their runtime.
    add_library(kova_rt_sanitizer STATIC)
    foreach(objects IN ITEMS kova_rt_core_objects kova_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(kova_rt_sanitizer PRIVATE ${sources})
        target_include_directories(kova_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},INCLUDE_DIRECTORIES>")
        target_compile_definitions(kova_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},COMPILE_DEFINITIONS>")
        target_compile_options(kova_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},COMPILE_OPTIONS>")
    endforeach()
    if(_keel_rt_arch_object)
        target_sources(kova_rt_sanitizer PRIVATE "${_keel_rt_arch_object}")
    endif()
    if(_kova_blake3_asm_objects)
        target_sources(kova_rt_sanitizer PRIVATE ${_kova_blake3_asm_objects})
    endif()
    if(KEEL_RUNTIME_SANITIZER STREQUAL "address,undefined")
        target_compile_definitions(kova_rt_sanitizer PRIVATE KEEL_ASAN_FIBERS=1)
    elseif(KEEL_RUNTIME_SANITIZER STREQUAL "thread")
        target_compile_definitions(kova_rt_sanitizer PUBLIC KOVA_TSAN_GENERATED_MAIL=1)
    endif()
    set_target_properties(kova_rt_sanitizer PROPERTIES POSITION_INDEPENDENT_CODE ON)
    target_include_directories(kova_rt_sanitizer PUBLIC "${CMAKE_SOURCE_DIR}/runtime/abi/include")
    target_compile_options(kova_rt_sanitizer PUBLIC
        "-fsanitize=${KEEL_RUNTIME_SANITIZER}" -fno-omit-frame-pointer -g)
    target_compile_options(kova_rt_sanitizer PRIVATE -fno-sanitize-recover=all)
    target_link_options(kova_rt_sanitizer INTERFACE "-fsanitize=${KEEL_RUNTIME_SANITIZER}")
    target_link_libraries(kova_rt_sanitizer PUBLIC ${_keel_rt_system_libraries} kova_crypto_rt)
    if(COMMAND kova_attach_native_compress_sanitizer_target)
        kova_attach_native_compress_sanitizer_target(kova_rt_sanitizer kova_compress_rt_san
            SANITIZER_FLAGS "-fsanitize=${KEEL_RUNTIME_SANITIZER}" -fno-omit-frame-pointer -g -fno-sanitize-recover=all)
    endif()

    if(TARGET kova_rt_core AND NOT KOVA_RT053_TESTS)
        get_target_property(core_imported kova_rt_core IMPORTED)
        if(core_imported)
            message(FATAL_ERROR
                "Runtime sanitizer with a prebuilt core requires KOVA_RT053_TESTS for an unverified archive inventory")
        endif()
    endif()

    if(KOVA_RT053_TESTS)
        get_property(required GLOBAL PROPERTY KOVA_RT053_REQUIRED_PROVIDERS)
        foreach(provider IN LISTS required)
            if(NOT provider IN_LIST _rt053_providers)
                message(FATAL_ERROR "Missing RT053 sanitizer provider: rt_${provider}.c")
            endif()
        endforeach()
        get_property(tests GLOBAL PROPERTY KOVA_RT053_SANITIZER_TESTS)
        set_tests_properties(${tests} PROPERTIES ENVIRONMENT "${sanitizer_environment}")
        target_sources(kova_rt_sanitizer PRIVATE ${kova_obs_sources})

        # Only the recompiled C objects receive -fsanitize. Report external
        # inputs separately so this cannot certify mixed-language coverage.
        set(coverage "mixed_language_coverage=incomplete\n")
        string(APPEND coverage
            "native:${KEEL_RUNTIME_SANITIZER} $<JOIN:$<TARGET_OBJECTS:kova_rt_sanitizer>,\nnative:${KEEL_RUNTIME_SANITIZER} >\n")
        foreach(obj IN LISTS _kova_rt_objects _keel_flight_objects _facts_object)
            string(APPEND coverage "generated:unverified ${obj}\n")
        endforeach()
        if(TARGET kova_rt_core)
            get_target_property(core_imported kova_rt_core IMPORTED)
            if(core_imported)
                # The imported location is staged at build time; inspect the
                # cache source while configuring so the manifest is complete.
                get_target_property(core_archive kova_rt_core IMPORTED_LOCATION)
                if(_kova_rt_cached_archive)
                    set(core_archive "${_kova_rt_cached_archive}")
                endif()
                if(NOT EXISTS "${core_archive}")
                    message(FATAL_ERROR "Cannot inventory prebuilt runtime archive: ${core_archive}")
                endif()
                set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${core_archive}")
                execute_process(COMMAND "${CMAKE_AR}" t "${core_archive}"
                    RESULT_VARIABLE archive_result OUTPUT_VARIABLE archive_members
                    ERROR_VARIABLE archive_error OUTPUT_STRIP_TRAILING_WHITESPACE)
                if(NOT archive_result STREQUAL "0" OR archive_members STREQUAL "")
                    message(FATAL_ERROR "Cannot inventory prebuilt runtime archive ${core_archive}: ${archive_error}")
                endif()
                string(REPLACE "\n" ";" archive_members "${archive_members}")
                foreach(member IN LISTS archive_members)
                    string(APPEND coverage "unverified_prebuilt_archive ${core_archive}(${member})\n")
                endforeach()
                if(KOVA_RT053_SANITIZER_REQUIRE_FULL_COVERAGE)
                    message(FATAL_ERROR "Full sanitizer coverage cannot verify prebuilt runtime archive: ${core_archive}")
                endif()
            endif()
        endif()
        foreach(obj IN LISTS _keel_rt_arch_object _kova_blake3_asm_objects)
            string(APPEND coverage "assembly:uninstrumented ${obj}\n")
        endforeach()
        file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/rt053-coverage-$<CONFIG>.txt"
            CONTENT "${coverage}")
    endif()

    add_executable(kova_runtime_sanitizer_smoke "${CMAKE_SOURCE_DIR}/tests/dwu/027/runtime_smoke.c")
    target_compile_definitions(kova_runtime_sanitizer_smoke PRIVATE ${expect_sanitizer})
    if(COMMAND kova_link_test_runtime_archive AND TARGET kova_rt_core)
        kova_link_test_runtime_archive(kova_runtime_sanitizer_smoke kova_rt_sanitizer)
    else()
        target_link_libraries(kova_runtime_sanitizer_smoke PRIVATE kova_rt_sanitizer)
    endif()
    add_test(NAME kova_runtime_sanitizer_smoke COMMAND kova_runtime_sanitizer_smoke)
    set_tests_properties(kova_runtime_sanitizer_smoke PROPERTIES
        LABELS "runtime;sanitizer;dwu-027"
        TIMEOUT 30
        ENVIRONMENT "${sanitizer_environment}")
endfunction()

cmake_language(DEFER CALL kova_add_sanitizer_runtime)
