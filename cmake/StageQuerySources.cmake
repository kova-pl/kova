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

# Stage ONLY the closed 7-file L1 allowlist from packages/kova_isa/x/isa into
# query-sources/x/isa so Stage-1 compiler sources can `import x.isa.{...}`
# without pulling L2 buffers or L3 exec_mem/linker into the compiler closure.
file(MAKE_DIRECTORY "${root}/x/isa")
foreach(_kova_isa_l1_name IN ITEMS
    "types.kova"
    "aarch64_types.kova"
    "x86_64_types.kova"
    "aarch64_enc.kova"
    "x86_64_enc.kova"
    "fixup.kova"
    "metadata_types.kova"
)
    file(COPY "${source}/packages/kova_isa/x/isa/${_kova_isa_l1_name}" DESTINATION "${root}/x/isa")
endforeach()
