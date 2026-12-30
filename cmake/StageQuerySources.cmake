# query --reindex writes compiler/query_fingerprints.kova relative to --root.
# Give it a private source tree that the public self-link can also import.
# Recreate it to drop deleted recipes and modules. Never link the writable file.
set(root "${CMAKE_CURRENT_BINARY_DIR}/query-sources")
file(REMOVE_RECURSE "${root}")
file(COPY "${source}/compiler" "${source}/std" "${source}/x" "${source}/runtime"
    DESTINATION "${root}" FILES_MATCHING
    PATTERN "*.kova" PATTERN "*.bmeta" PATTERN "*.comptime"
    PATTERN "query_fingerprints.kova" EXCLUDE)
file(COPY "${source}/contracts/std_core_manifest.json" DESTINATION "${root}/contracts")
file(COPY "${source}/CMakeLists.txt" DESTINATION "${root}")
