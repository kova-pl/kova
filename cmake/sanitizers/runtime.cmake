# Loaded by CMAKE_PROJECT_kova_INCLUDE in the sanitizer presets. Defer until
# the native runtime object targets and CTest have been configured.
include_guard(GLOBAL)

function(keel_add_sanitizer_runtime)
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
    # objects. This archive is only for the smoke executable: the compiler's
    # embedded linker and the separately built Wasm archives keep their runtime.
    add_library(keel_rt_sanitizer STATIC)
    foreach(objects IN ITEMS keel_rt_core_objects keel_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(keel_rt_sanitizer PRIVATE ${sources})
        target_include_directories(keel_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},INCLUDE_DIRECTORIES>")
        target_compile_definitions(keel_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},COMPILE_DEFINITIONS>")
        target_compile_options(keel_rt_sanitizer PRIVATE
            "$<TARGET_PROPERTY:${objects},COMPILE_OPTIONS>")
    endforeach()
    if(KEEL_RUNTIME_SANITIZER STREQUAL "address,undefined")
        target_compile_definitions(keel_rt_sanitizer PRIVATE KEEL_ASAN_FIBERS=1)
    endif()
    set_target_properties(keel_rt_sanitizer PROPERTIES POSITION_INDEPENDENT_CODE ON)
    target_include_directories(keel_rt_sanitizer PUBLIC "${CMAKE_SOURCE_DIR}/runtime/abi/include")
    target_compile_options(keel_rt_sanitizer PUBLIC
        "-fsanitize=${KEEL_RUNTIME_SANITIZER}" -fno-omit-frame-pointer -g)
    target_compile_options(keel_rt_sanitizer PRIVATE -fno-sanitize-recover=all)
    target_link_options(keel_rt_sanitizer INTERFACE "-fsanitize=${KEEL_RUNTIME_SANITIZER}")
    target_link_libraries(keel_rt_sanitizer PUBLIC ${_keel_rt_system_libraries})

    add_executable(kova_runtime_sanitizer_smoke "${CMAKE_SOURCE_DIR}/tests/dwu/027/runtime_smoke.c")
    target_compile_definitions(kova_runtime_sanitizer_smoke PRIVATE ${expect_sanitizer})
    target_link_libraries(kova_runtime_sanitizer_smoke PRIVATE keel_rt_sanitizer)
    add_test(NAME kova_runtime_sanitizer_smoke COMMAND kova_runtime_sanitizer_smoke)
    set_tests_properties(kova_runtime_sanitizer_smoke PROPERTIES
        LABELS "runtime;sanitizer;dwu-027"
        TIMEOUT 30
        ENVIRONMENT "${sanitizer_environment}")
endfunction()

cmake_language(DEFER CALL keel_add_sanitizer_runtime)
