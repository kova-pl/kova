# Host compiler and LLVM/LLD discovery.
include(cmake/KovaHostToolchain.cmake)

# Native runtime, PAL, C99, observation, TLS, and WASM targets.
include(cmake/KovaRuntimeTargets.cmake)

# LLVM bridge and platform linker integration.
include(cmake/KovaLlvmBridge.cmake)

# Shared target properties and host link helpers.
include(cmake/KovaTargetHelpers.cmake)
