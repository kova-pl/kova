#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_LLVM_COMPILE_CONFIG_VERSION 1u

typedef struct KeelLlvmCompileConfig {
    uint32_t version;
    const char* target_triple;  // NULL or empty selects LLVM's host default.
    const char* cpu;            // NULL or empty selects the target default.
    const char* features;       // NULL or empty selects the target defaults.
    int32_t opt_level;          // 0 through 3.
    int32_t pic;                // 0 = static relocation, 1 = PIC.
    int32_t portable_seed_override;  // 1 installs the selected target machine's data layout.
} KeelLlvmCompileConfig;

// Both operations return 0 on success and a nonzero status on failure. When
// err_buf is non-NULL and err_cap is positive, it receives a NUL-terminated
// diagnostic (possibly truncated) on failure and an empty string on success.
//
// ll_ptr describes exactly ll_len readable bytes and need not be terminated.
// The selected triple is installed on the module. An omitted data layout is
// filled from the target machine even when portable_seed_override is 0.
// When deploying an executable that calls this function outside the build
// tree, ship the matching keel-llvm-compile-worker executable beside it.
int64_t keel_llvm_compile_ll_to_obj(const char* ll_ptr, size_t ll_len,
                                  const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
                                  char* err_buf, size_t err_cap);

// Standalone bootstrap entry for trusted LLVM IR. A fatal LLVM error
// terminates the caller. Use the worker-backed entry for ordinary compilation.
int64_t keel_llvm_compile_ll_to_obj_in_process(const char* ll_ptr, size_t ll_len,
                                             const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
                                             char* err_buf, size_t err_cap);

// The result is "<triple> <pointer bits> <LLVM data layout>", or an empty
// string for an unsupported target. A null or empty triple selects the host
// deployment target. Consume the borrowed string before the next call on
// this thread.
const char* keel_llvm_describe_target(const char* triple);

// Returns 1 when a target can run on the host and 0 otherwise.
int64_t keel_llvm_is_host_target(const char* triple);

// Borrowed strings with process lifetime. Installation layout is resolved by
// the driver using the executable directory and the configured build paths.
const char* keel_llvm_executable_path(void);
const char* keel_llvm_executable_dir(void);
const char* keel_llvm_configured_source_root(void);
const char* keel_llvm_configured_runtime_dir(void);
const char* keel_llvm_configured_macos_sdk(void);
int64_t keel_llvm_uses_debug_crt(void);

/* Bridge entry for native position-independent IR using the specified host target. */
int64_t kovar_llvm_compile_native_ll(const char* ll, const char* triple, const char* object,
                                     char* error, size_t capacity);
int64_t keel_llvm_compile_native_ll(const char* ll, const char* triple, const char* object,
                                    int32_t opt_level, char* error, size_t capacity);
/* For LLVM IR emitted from verified KIR. Fatal LLVM errors terminate the caller. */
int64_t keel_llvm_compile_native_ll_in_process(const char* ll, const char* triple, const char* object,
                                               int32_t opt_level, char* error, size_t capacity);

// Write a deterministic archive and symbol table. The first object selects the archive format.
int64_t keel_llvm_write_archive(const char* output, int64_t count, const char* const* objects,
                                char* error, size_t capacity);

// Flavors: 0 = host, 1 = ELF, 2 = Mach-O, 3 = COFF, 4 = Wasm.
// Pass an argv[0] placeholder followed by the selected driver's CLI arguments.
// The shim supplies the appropriate driver name and accepts driver @response files.
int64_t keel_lld_link(int32_t flavor, int32_t argc, const char* const* argv,
                      char* err_buf, size_t err_cap);

#ifdef __cplusplus
}
#endif
