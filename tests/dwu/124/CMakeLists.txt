cmake_minimum_required(VERSION 3.20)
project(keel_dwu_124 LANGUAGES NONE)

set(KEELC_BIN "" CACHE FILEPATH "Keel compiler executable for DWU-124")
set(_keel_public_exe "${KEELC_BIN}")
enable_testing()
include(ctest_manifest.cmake)
