#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Build-time source tree used as a fallback for compiler standard-library imports.
const char* keel_backend_source_root(void);
const char* keel_backend_installed_root(void);
const char* keel_backend_msvc_runtime_flag(void);

// Compiles KIR to a native executable. An empty object path uses a scratch
// object. Self-link includes the native compiler services and LLVM/LLD.
int64_t keel_backend_compile_kir(const char* kir_text, const char* out_exe_path,
                                const char* keep_obj_path, int64_t release_opt,
                                int64_t link_self_backend);
// Linker inputs are newline-separated. opt_level is 0, 2, or 3.
int64_t keel_backend_link_kir(const char* kir_text, const char* out_exe_path,
                             const char* keep_obj_path, int64_t opt_level,
                             int64_t link_self_backend, const char* link_libraries);
int64_t keel_backend_link_kir_ex(const char* kir_text, const char* out_exe_path,
                                 const char* keep_obj_path, int64_t opt_level,
                                 int64_t link_self_backend, const char* link_libraries,
                                 int64_t verify_llvm, int64_t retain_debug_obj);

// Bypass the whole-module index for the next KIR link on this thread.
void keel_backend_require_kir_materialization(void);
int64_t keel_backend_last_timing_us(int64_t which);
const char* keel_backend_last_timings_json(void);

enum keel_release_symbols {
    KEEL_RELEASE_SYMBOLS_NONE = 0,
    KEEL_RELEASE_SYMBOLS_LINE_TABLES = 1,
};

// Opt-in line tables and automatic crash capture for native -O2/-O3 executables.
// Emits a .dSYM bundle on macOS or a .debug sidecar on Linux. KIR @file/@loc
// comments supply locations. Setting KEEL_CRASH_OUT during link also enables
// automatic capture with KEEL_RELEASE_SYMBOLS_NONE.
int64_t keel_backend_link_kir_with_symbols(const char* kir_text, const char* out_exe_path,
                                          const char* keep_obj_path, int64_t opt_level,
                                          int64_t link_self_backend, const char* link_libraries,
                                          int64_t verify_llvm, int64_t retain_debug_obj,
                                          int64_t release_symbols);

// KIR may_suspend functions publish uint32_t keel_sl_fn_<name>(slab, ctx,
// params..., call_slot). The caller supplies an aligned record
// { void* continuation; Ret result; } with a null continuation on first call.
// For void returns the record contains only the continuation. Keep the slot,
// slab, context and argument referents alive until Ready (0) or cancellation.
// Pending (1) can be polled again with the same slot. To cancel, destroy the
// saved continuation with keel_sl_coro_destroy and clear the slot.
//
// Emits a standalone (0) or layered (1) WebAssembly module. Standalone
// linking discovers the target runtime archive. Extra inputs are newline-separated.
int64_t keel_backend_link_wasm_kir(const char* kir_text, const char* out_wasm_path,
                                  const char* keep_obj_path, int64_t opt_level,
                                  const char* target_triple, int64_t wasm_chunk_mode,
                                  const char* link_libraries);
int64_t keel_backend_link_wasm_kir_ex(const char* kir_text, const char* out_wasm_path,
                                     const char* keep_obj_path, int64_t opt_level,
                                     const char* target_triple, int64_t wasm_chunk_mode,
                                     const char* link_libraries, int64_t wasm_debug);

// Same inputs as keel_backend_link_kir_ex, but emits a native shared library
// without a C `main` trampoline.
int64_t keel_backend_link_shared_kir_ex(const char* kir_text, const char* out_lib_path,
                                       const char* keep_obj_path, int64_t opt_level,
                                       int64_t link_self_backend, const char* link_libraries,
                                       int64_t verify_llvm, int64_t retain_debug_obj);
// Emit the requested analysis products from KIR. Empty graph/header strings
// disable those outputs. Text products other than the header go to stdout.
int64_t keel_backend_inspect_kir(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                const char* graph_format, const char* header_path, int64_t dump_ir);
int64_t keel_backend_inspect_kir_ex(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                   const char* graph_format, const char* header_path, int64_t dump_ir,
                                   const char* target_triple);
int64_t keel_backend_inspect_kir_target(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                       const char* graph_format, const char* header_path, int64_t dump_ir,
                                       const char* target_triple, int64_t wasm_debug);
int64_t keel_backend_run(const char* executable, const char* const* args, int64_t argc);

// Type-only KIR declarations use the same target ABI as object generation.
// Returned text is valid until the next call to the same query on this thread.
const char* keel_backend_layout_target(const char* triple);
int64_t keel_backend_layout_open(const char* declarations, const char* triple);
const char* keel_backend_layout_get(int64_t handle, const char* type);
void keel_backend_layout_close(int64_t handle);

// Whether the requested triple can use the backend's default native link path.
int64_t keel_backend_is_host_target(const char* triple);

// The JSON result is valid until the next decode call on the same thread.
const char* keel_debug_decode_packet_json(const char* packet_path, const char* symbols_dir);

int64_t keel_backend_archive_kir(const char* kir, const char* output, const char* keep_object,
                                 int64_t opt_level, const char* native_objects, int64_t verify_llvm);

// Compile or instrument Stage-1 KIR using a backend project view. Its root,
// working directory and overlays are copied on entry. Stage-1 keeps ownership
// of the frontend project used by the temporary Wasm split verifier.
int64_t keel_host_codegen_project_open(const char* root, const char* cwd, int64_t inputs, int64_t has_x);
void keel_host_codegen_project_close(int64_t handle);
int64_t keel_host_codegen_overlay_add(int64_t handle, const char* path, const char* text);
void keel_host_codegen_overlay_copy(int64_t overlay, int64_t target);
int64_t keel_host_codegen_prepare_wasm_split(int64_t handle, const char* input,
    int64_t frontend_project, const char* plan, const char* target, int64_t apply, int64_t dry_run);
int64_t keel_host_codegen_wasm_chunks(int64_t handle, const char* input, const char* target,
    int64_t opt_level, const char* output, int64_t emit, const char* manifest, const char* base_url,
    int64_t wasm_debug, const char* kir, const char* snapshot);
int64_t keel_host_codegen_wasm_trace(int64_t handle, const char* input, const char* target,
    int64_t opt_level, const char* output, const char* keep_object, int64_t wasm_debug,
    const char* libraries, const char* kir, const char* snapshot);
int64_t keel_host_codegen_observed_build(int64_t handle, const char* input, const char* kir,
    const char* output, const char* keep_object, int64_t opt, const char* libraries, int64_t self_link,
    const char* anchors, int64_t verify_lock, int64_t release_symbols, const char* snapshot);
int64_t keel_host_codegen_run_probe(int64_t handle, const char* input, const char* kir,
    const char* text, const char* libraries, int64_t args_start, int64_t testing, int64_t sim,
    const char* seed, int64_t shrink, const char* track_alloc, int64_t quarantine, const char* snapshot);
int64_t keel_host_codegen_tool(int64_t argc);

#ifdef __cplusplus
}
#endif
