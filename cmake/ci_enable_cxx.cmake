# A prebuilt bridge can configure kova with only C. CI also builds C++ tests.
if(NOT CMAKE_CXX_COMPILER_LOADED)
    enable_language(CXX)
endif()
