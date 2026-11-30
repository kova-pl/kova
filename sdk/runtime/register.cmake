# Optional top-level hook, usable without editing the root CMakeLists.txt:
# -DCMAKE_PROJECT_keelc_INCLUDE=/absolute/path/sdk/runtime/register.cmake
include_guard(GLOBAL)
function(keel_register_runtime_sdk)
    if(NOT TARGET keel_runtime_sdk)
        include("${CMAKE_CURRENT_FUNCTION_LIST_DIR}/CMakeLists.txt")
    endif()
endfunction()
cmake_language(DEFER CALL keel_register_runtime_sdk)
