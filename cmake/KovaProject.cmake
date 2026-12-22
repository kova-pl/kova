# Configure project options and establish the project language set.
include(cmake/KovaOptions.cmake)

# Discover host tools and define native runtime and bridge targets.
if(NOT _keel_compiler_only)
    include(cmake/KovaToolchain.cmake)
endif()

# Define the bootstrap graph, compiler targets, and packaged runtime targets.
include(cmake/KovaBootstrap.cmake)

# Register CTest fixtures and supporting test executables.
include(cmake/KovaTests.cmake)
