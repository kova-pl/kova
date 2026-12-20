# Bootstrap source manifests, seed inputs, and dependency preparation.
include(cmake/KovaBootstrapSources.cmake)

# Stage-1/Stage-2 compiler and Kova runtime archive targets.
include(cmake/KovaCompilerTargets.cmake)

# Native daemon and observation deployment targets.
include(cmake/KovaDaemonTargets.cmake)
