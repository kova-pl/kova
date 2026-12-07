# The driver exposes target IR through check. Compile it as an archive member
# with the same visibility as the freestanding C packs: host applications
# choose their exports, and the layered linker can resolve the public ABI.
execute_process(
    COMMAND "${compiler}" check "${source}" "--target=${triple}" --opt=z --emit-llvm
    OUTPUT_VARIABLE ir
    COMMAND_ERROR_IS_FATAL ANY
)
string(REGEX REPLACE "(^|\n)define ([^\n]+) @(\"?keel_fn_)" "\\1define internal \\2 @\\3" ir "${ir}")
string(REGEX REPLACE " \"wasm-export-name\"=\"keel_local_gc_[^\"]+\"" "" ir "${ir}")
if(NOT layered)
    string(REGEX REPLACE "(^|\n)define ([^\n]+) @(keel_local_gc_[a-z_]+)" "\\1define hidden \\2 @\\3" ir "${ir}")
endif()
file(WRITE "${output}" "${ir}")
