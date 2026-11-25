#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Build-time source tree used as a fallback for compiler standard-library imports.
const char* keel_backend_source_root(void);

// Phase A5 C-ABI boundary for Stage-1 self-hosting compiler:
// Compiles canonical deterministic Keel IR (`.kir` v1) text through
// TirAnalyzer -> LlvmBackend (LLVM 23) -> embedded lldELF into a native binary.
// - If `keep_obj_path` is non-null/non-empty, writes the `.o` object file there (for fixed-point comparison).
// - If `link_self_backend != 0`, links the C++ LLVM 23 / LLD 23 backend archives so the output binary
//   is itself a standalone self-hosting compiler (keelc-stage2 / keelc-stage3).
// Returns 0 on success, non-zero on error.
int64_t keel_backend_compile_kir(const char* kir_text,
                                 const char* out_exe_path,
                                 const char* keep_obj_path,
                                 int64_t release_opt,
                                 int64_t link_self_backend);

#ifdef __cplusplus
}
#endif
