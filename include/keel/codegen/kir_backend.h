#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Build-time source tree used as a fallback for compiler standard-library imports.
const char* keel_backend_source_root(void);
const char* keel_backend_installed_root(void);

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

/* The Wasm visitor receives the staged output and borrowed object paths in
 * fields, starting at first_field. It may append a diagnostic on failure. */
int64_t keel_backend_visit_wasm_link(const char* kir, const char* output, const char* object,
                                     int64_t opt, const char* target, int64_t debug, int64_t fields,
                                     int64_t context, int64_t (*visit)(int64_t, int64_t));
int64_t keel_backend_compile_bridge_object(const char* kir, const char* output, int64_t opt,
                                            int64_t verify, int64_t release, int64_t line_tables);
/* dependencies contains mounted path, package name, and lock digest triples.
 * Paths and entry are absolute. A zero vector disables dependency splitting. */
int64_t keel_backend_link_native(const char* kir, const char* output, const char* object, int64_t opt,
                                 int64_t self_link, const char* libraries, int64_t verify, int64_t retain,
                                 int64_t shared, int64_t line_tables, int64_t release, const char* linkage,
                                 const char* linker, const char* cache, const char* root, const char* entry,
                                 int64_t dependencies, int64_t paths);

/* Observed linker returns build ID, target and frame evidence in fields.
 * Each frame appends symbol, specialization, bytes, fallback, file and line. */
int64_t keel_backend_link_observed(const char* kir, const char* output, const char* object,
    const char* libraries, int64_t opt, int64_t release, int64_t self_link, int64_t line_tables,
    const char* linkage, const char* linker, int64_t fields);
int64_t keel_backend_check_observation_lock(const char* lock, const char* snapshot,
    const char* manifest, const char* opt);
int64_t keel_backend_link_probe(const char* root, const char* snapshot, int64_t count,
    const char* input, const char* kir, const char* spec, const char* libraries, const char* compiler,
    const char* coro_mode, const char* executable, const char* object, int64_t fields);

const char* keel_backend_bridge_data_layout(void);
const char* keel_backend_bridge_runtime_dir(void);
const char* keel_backend_bridge_sdk(void);
int64_t keel_backend_bridge_debug_crt(void);

int64_t keel_backend_configure_cache(const char* workspace, const char* global_cache);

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

int64_t keel_host_dispatch_tool(int argc, char** argv);
int64_t keel_host_dispatch_current_tool(int64_t argc);
int64_t keel_host_check_uses_tool(int64_t argc);
int64_t keel_host_run(const char* executable, int64_t args_start, const char* working_directory);
const char* keel_host_executable_suffix(void);
int64_t keel_host_create_output_directory(const char* path);
const char* keel_host_os(void);
const char* keel_host_arch(void);

// A process-local project handle owns all returned strings until close.
// A zero handle indicates discovery failed. A successful plan with zero
// inputs means the requested build help or build script was already emitted.
int64_t keel_host_resolve_project(const char* input, const char* command, const char* target,
                                 int64_t system_libs, int64_t eject, int64_t help,
                                 const char* definitions);
/* Copies error, root, x alias, output, cwd, library kind and native
 * dependency status to fields, and copies source paths to inputs.
 * Both vectors belong to the caller. On failure only error is meaningful. */
int64_t keel_host_resolve_project_snapshot(const char* input, const char* command, const char* target,
                                          int64_t system_libs, int64_t eject, int64_t help,
                                          const char* definitions, const char* cache,
                                          int64_t fields, int64_t inputs, const char* root,
                                          int64_t directory, int64_t layout);
typedef int64_t (*keel_host_complete_project_artifact_fn)(int64_t project);
typedef int64_t (*keel_host_visit_project_fn)(int64_t context, int64_t project,
                                             keel_host_complete_project_artifact_fn complete);
/* Visit synchronously with a borrowed project handle, or zero on discovery failure.
 * If present, split_request holds plan path, apply flag, and dry-run flag.
 * A split dry-run or validation failure returns before calling the visitor.
 * For a scripted build, publication receives the staging path (or an empty
 * path if unused). The visitor may call complete after publishing the artifact.
 * The completion callback is null when there is no scripted artifact. */
int64_t keel_host_with_project_snapshot(const char* input, const char* command, const char* target,
                                       int64_t system_libs, int64_t eject, int64_t help,
                                       const char* definitions, const char* cache,
                                       int64_t fields, int64_t inputs, const char* root,
                                       int64_t directory, int64_t layout, int64_t split_request, int64_t publication, int64_t context,
                                       keel_host_visit_project_fn visit);
void keel_host_close_project(int64_t project);
/* End the frontend cache session belonging to this project and close it. */
void keel_host_finalize_project(int64_t project);
const char* keel_host_project_error(void);
int64_t keel_host_project_input_count(int64_t project);
const char* keel_host_project_input(int64_t project, int64_t index);
const char* keel_host_project_output(int64_t project);
const char* keel_host_project_root(int64_t project);
int64_t keel_host_project_x_dependency(int64_t project);
const char* keel_host_project_cwd(int64_t project);
const char* keel_host_source_path(int64_t project, const char* candidate);
const char* keel_host_source_text(int64_t project, const char* path);
int64_t keel_backend_archive_kir(const char* kir, const char* output, const char* keep_object,
                                 int64_t opt_level, const char* native_objects, int64_t verify_llvm);
int64_t keel_host_project_library_output(int64_t project);
void keel_host_reset_loaded_sources(int64_t project);
void keel_host_record_loaded_source(int64_t project, const char* path);
int64_t keel_host_prepare_native_link(int64_t project, int64_t index, const char* target,
                                      int64_t testing, const char* libraries, const char* cache, int64_t archive);
/* Copies discovered paths into the caller's compiler string vectors. */
int64_t keel_host_prepare_native_inputs(int64_t project, int64_t index, const char* target,
                                        int64_t testing, const char* cache, int64_t archive,
                                        int64_t objects, int64_t libraries, int64_t paths);
int64_t keel_host_finish_project_build(int64_t project, int64_t index, const char* output);
const char* keel_host_native_link_args(int64_t project);

#ifdef __cplusplus
}
#endif
