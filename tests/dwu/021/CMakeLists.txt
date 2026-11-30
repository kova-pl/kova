cmake_minimum_required(VERSION 3.23)
project(keel_runtime_installed_probe LANGUAGES C)
enable_testing()

# Deliberately do not consult the source tree or build-tree package registry.
find_package(KeelRuntime 1 REQUIRED CONFIG PATHS "${SDK_PREFIX}"
    NO_DEFAULT_PATH)
add_executable(runtime_probe probe.c)
set_target_properties(runtime_probe PROPERTIES
    C_STANDARD 11 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
if(MSVC)
    target_compile_options(runtime_probe PRIVATE /W4)
else()
    target_compile_options(runtime_probe PRIVATE -Wall -Wextra -Werror -pedantic)
endif()
target_link_libraries(runtime_probe PRIVATE KeelRuntime::Runtime)
add_test(NAME installed_c_probe COMMAND runtime_probe)
