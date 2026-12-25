# Optional top-level hook, usable without editing the root CMakeLists.txt:
# -DCMAKE_PROJECT_kova_INCLUDE=/absolute/path/sdk/runtime/register.cmake
include_guard(GLOBAL)
function(kova_register_runtime_sdk)
    if(NOT TARGET kova_runtime_sdk)
        include("${CMAKE_CURRENT_FUNCTION_LIST_DIR}/CMakeLists.txt")
    endif()
endfunction()
cmake_language(DEFER CALL kova_register_runtime_sdk)
