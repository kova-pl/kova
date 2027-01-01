/* Lazy dlopen/dlsym dispatch shim for the Kova LLVM/LLD C++ bridge.
 *
 * Linked statically into host kova executables so that libLLVM and liblld*
 * are NOT eagerly mapped by dyld/ld.so on startup (avoiding ~19 ms dyld +
 * static-constructor tax for --version, kova check, No-op builds, and
 * direct-backend paths). On the first actual call into any LLVM/LLD bridge
 * entry point, pthread_once loads libkova_llvm_bridge.{dylib,so} once and
 * populates the dispatch table.
 */
#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#include <mach-o/dyld.h>
#else
#define _GNU_SOURCE
#endif

#include "llvm_bridge.h"

#include <dlfcn.h>
#include <limits.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

#ifndef KOVA_LLVM_BRIDGE_LIB_NAME
#if defined(__APPLE__)
#define KOVA_LLVM_BRIDGE_LIB_NAME "libkova_llvm_bridge.dylib"
#else
#define KOVA_LLVM_BRIDGE_LIB_NAME "libkova_llvm_bridge.so"
#endif
#endif

typedef struct kova_llvm_bridge_vtable {
    int32_t (*worker_entry)(const char *);
    int64_t (*gzip_size)(const uint8_t *, int64_t);
    kova_llvm_bridge_status (*wasm_symbols)(
        const char *, const char *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*default_host_triple)(char *, size_t);
    kova_llvm_bridge_status (*host_cpu_profile)(char *, size_t);
    int32_t (*is_host_target)(const char *);
    kova_llvm_bridge_status (*canonical_layout_target)(
        const char *, char *, size_t);
    kova_llvm_bridge_status (*layout_query)(
        const char *, const char *, const char *, uint64_t *, uint64_t *,
        char *, size_t, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_create)(
        const kova_llvm_bridge_cgu_options *, kova_llvm_bridge_cgu **,
        kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_create_with_cpu)(const kova_llvm_bridge_cgu_options *, const char *, kova_llvm_bridge_cgu **, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_get_target_info)(
        const kova_llvm_bridge_cgu *, kova_llvm_bridge_target_info *,
        kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_load_ir)(
        kova_llvm_bridge_cgu *, const char *, size_t,
        kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_lower_pir)(
        kova_llvm_bridge_cgu *, const uint8_t *, size_t,
        const kova_llvm_bridge_pir_options *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_lower_pir_profiled)(
        kova_llvm_bridge_cgu *, const uint8_t *, size_t,
        const kova_llvm_bridge_pir_options *, const CguAnalysisV1 *,
        const kova_llvm_bridge_pgo_plan_v2 *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_set_c_abi_plan)(
        kova_llvm_bridge_cgu *, const CAbiPlanV1 *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_lower_pir_analyzed)(
        kova_llvm_bridge_cgu *, const uint8_t *, size_t,
        const kova_llvm_bridge_pir_options *, const CguAnalysisV1 *,
        kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_load_portable_bitcode)(
        kova_llvm_bridge_cgu *, const char *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_optimize)(
        kova_llvm_bridge_cgu *, uint32_t, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_optimize_sanitized)(
        kova_llvm_bridge_cgu *, uint32_t, uint32_t, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_run_coroutine_passes)(
        kova_llvm_bridge_cgu *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_emit_ir)(
        kova_llvm_bridge_cgu *, const char *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_emit_bitcode)(
        kova_llvm_bridge_cgu *, const char *, uint32_t,
        kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*cgu_emit_object)(
        kova_llvm_bridge_cgu *, const char *, const char *,
        kova_llvm_bridge_error *);
    void (*cgu_destroy)(kova_llvm_bridge_cgu *);
    kova_llvm_bridge_status (*write_archive)(
        const char *, const char *const *, size_t, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*link_native)(
        const kova_llvm_bridge_link_options *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*link_wasm)(
        const kova_llvm_bridge_link_options *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*jitlink_hotpatch)(
        const char *, const char *, const char *, uint32_t, uint64_t,
        uint64_t *, uint64_t *, kova_llvm_bridge_error *);
    kova_llvm_bridge_status (*jit_run_objects)(
        const char *const *, size_t, const char *, int, const char *const *,
        int *, char *);
} kova_llvm_bridge_vtable;

static pthread_once_t g_bridge_once = PTHREAD_ONCE_INIT;
static void *g_bridge_handle = NULL;
static kova_llvm_bridge_vtable g_bridge_vt;
static bool g_bridge_ready = false;
static char g_bridge_error[512];

static void set_load_error(const char *prefix, const char *detail)
{
    if (detail != NULL && detail[0] != '\0') {
        (void)snprintf(g_bridge_error, sizeof(g_bridge_error), "%s: %s",
                       prefix, detail);
    } else {
        (void)snprintf(g_bridge_error, sizeof(g_bridge_error), "%s", prefix);
    }
}

static bool copy_dir_of_path(const char *path, char *out, size_t out_cap)
{
    if (path == NULL || path[0] == '\0' || out_cap == 0) {
        return false;
    }
    const char *slash = strrchr(path, '/');
    if (slash == NULL) {
        return false;
    }
    size_t len = (slash == path) ? 1u : (size_t)(slash - path);
    if (len >= out_cap) {
        return false;
    }
    memcpy(out, path, len);
    out[len] = '\0';
    return true;
}

static bool resolve_executable_dir(char *out, size_t out_cap)
{
    char raw[PATH_MAX];
    char resolved[PATH_MAX];

#if defined(__APPLE__)
    uint32_t raw_size = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &raw_size) == 0) {
        if (realpath(raw, resolved) != NULL) {
            return copy_dir_of_path(resolved, out, out_cap);
        }
        return copy_dir_of_path(raw, out, out_cap);
    }
#elif defined(__linux__)
    ssize_t n = readlink("/proc/self/exe", raw, sizeof(raw) - 1);
    if (n > 0 && (size_t)n < sizeof(raw)) {
        raw[n] = '\0';
        if (realpath(raw, resolved) != NULL) {
            return copy_dir_of_path(resolved, out, out_cap);
        }
        return copy_dir_of_path(raw, out, out_cap);
    }
#endif

    Dl_info info;
    if (dladdr(&g_bridge_once, &info) != 0 && info.dli_fname != NULL) {
        if (realpath(info.dli_fname, resolved) != NULL) {
            return copy_dir_of_path(resolved, out, out_cap);
        }
        return copy_dir_of_path(info.dli_fname, out, out_cap);
    }
    return false;
}

static void *try_dlopen_path(const char *path, char *last_err, size_t last_err_cap)
{
    if (path == NULL || path[0] == '\0') {
        return NULL;
    }
    void *h = dlopen(path, RTLD_LAZY | RTLD_LOCAL);
    if (h != NULL) {
        return h;
    }
    const char *err = dlerror();
    if (err != NULL && last_err_cap > 0) {
        (void)snprintf(last_err, last_err_cap, "%s", err);
    }
    return NULL;
}

static bool load_symbol(void *handle, const char *name, void *dst_fn_ptr)
{
    void *sym = dlsym(handle, name);
    if (sym == NULL) {
        set_load_error("missing symbol in " KOVA_LLVM_BRIDGE_LIB_NAME, name);
        return false;
    }
    memcpy(dst_fn_ptr, &sym, sizeof(sym));
    return true;
}

static void load_optional_symbol(void *handle, const char *name, void *dst_fn_ptr)
{
    void *sym = dlsym(handle, name);
    if (sym != NULL) {
        memcpy(dst_fn_ptr, &sym, sizeof(sym));
    }
}

static void bridge_init_once(void)
{
    char last_err[384];
    last_err[0] = '\0';

    const char *override_path = getenv("KOVA_LLVM_BRIDGE_PATH");
    void *handle = NULL;
    if (override_path != NULL && override_path[0] != '\0') {
        handle = try_dlopen_path(override_path, last_err, sizeof(last_err));
    }

    char exe_dir[PATH_MAX];
    char candidate[PATH_MAX];
    if (handle == NULL && resolve_executable_dir(exe_dir, sizeof(exe_dir))) {
        static const char *const kRelPaths[] = {
            "%s/" KOVA_LLVM_BRIDGE_LIB_NAME,
            "%s/../" KOVA_LLVM_BRIDGE_LIB_NAME,
            "%s/../lib/" KOVA_LLVM_BRIDGE_LIB_NAME,
        };
        for (size_t i = 0; i < sizeof(kRelPaths) / sizeof(kRelPaths[0]); ++i) {
            int n = snprintf(candidate, sizeof(candidate), kRelPaths[i], exe_dir);
            if (n > 0 && (size_t)n < sizeof(candidate)) {
                handle = try_dlopen_path(candidate, last_err, sizeof(last_err));
                if (handle != NULL) {
                    break;
                }
            }
        }
    }

#ifdef KOVA_LLVM_BRIDGE_DEFAULT_PATH
    if (handle == NULL) {
        handle = try_dlopen_path(KOVA_LLVM_BRIDGE_DEFAULT_PATH, last_err, sizeof(last_err));
    }
#endif

    if (handle == NULL) {
        handle = try_dlopen_path(KOVA_LLVM_BRIDGE_LIB_NAME, last_err, sizeof(last_err));
    }

    if (handle == NULL) {
        set_load_error("failed to load " KOVA_LLVM_BRIDGE_LIB_NAME, last_err);
        return;
    }

    bool ok =
        load_symbol(handle, "kova_llvm_bridge_worker_entry", &g_bridge_vt.worker_entry) &&
        load_symbol(handle, "kova_llvm_bridge_gzip_size", &g_bridge_vt.gzip_size) &&
        load_symbol(handle, "kova_llvm_bridge_wasm_symbols", &g_bridge_vt.wasm_symbols) &&
        load_symbol(handle, "kova_llvm_bridge_default_host_triple", &g_bridge_vt.default_host_triple) &&
        load_symbol(handle, "kova_llvm_bridge_is_host_target", &g_bridge_vt.is_host_target) &&
        load_symbol(handle, "kova_llvm_bridge_canonical_layout_target", &g_bridge_vt.canonical_layout_target) &&
        load_symbol(handle, "kova_llvm_bridge_layout_query", &g_bridge_vt.layout_query) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_create", &g_bridge_vt.cgu_create) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_get_target_info", &g_bridge_vt.cgu_get_target_info) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_load_ir", &g_bridge_vt.cgu_load_ir) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_lower_pir", &g_bridge_vt.cgu_lower_pir) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_load_portable_bitcode", &g_bridge_vt.cgu_load_portable_bitcode) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_optimize", &g_bridge_vt.cgu_optimize) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_optimize_sanitized", &g_bridge_vt.cgu_optimize_sanitized) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_run_coroutine_passes", &g_bridge_vt.cgu_run_coroutine_passes) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_emit_ir", &g_bridge_vt.cgu_emit_ir) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_emit_bitcode", &g_bridge_vt.cgu_emit_bitcode) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_emit_object", &g_bridge_vt.cgu_emit_object) &&
        load_symbol(handle, "kova_llvm_bridge_cgu_destroy", &g_bridge_vt.cgu_destroy) &&
        load_symbol(handle, "kova_llvm_bridge_write_archive", &g_bridge_vt.write_archive) &&
        load_symbol(handle, "kova_llvm_bridge_link_native", &g_bridge_vt.link_native) &&
        load_symbol(handle, "kova_llvm_bridge_link_wasm", &g_bridge_vt.link_wasm) &&
        load_symbol(handle, "kova_llvm_bridge_jitlink_hotpatch", &g_bridge_vt.jitlink_hotpatch) &&
        load_symbol(handle, "kova_llvm_bridge_jit_run_objects", &g_bridge_vt.jit_run_objects);

    if (!ok) {
        memset(&g_bridge_vt, 0, sizeof(g_bridge_vt));
        return;
    }

    load_optional_symbol(handle, "kova_llvm_bridge_host_cpu_profile", &g_bridge_vt.host_cpu_profile);
    load_optional_symbol(handle, "kova_llvm_bridge_cgu_create_with_cpu",
                         &g_bridge_vt.cgu_create_with_cpu);
    load_optional_symbol(handle, "kova_llvm_bridge_cgu_lower_pir_profiled",
                         &g_bridge_vt.cgu_lower_pir_profiled);
    load_optional_symbol(handle, "kova_llvm_bridge_cgu_set_c_abi_plan",
                         &g_bridge_vt.cgu_set_c_abi_plan);
    load_optional_symbol(handle, "kova_llvm_bridge_cgu_lower_pir_analyzed",
                         &g_bridge_vt.cgu_lower_pir_analyzed);

    g_bridge_handle = handle;
    g_bridge_ready = true;
}

static bool ensure_bridge_loaded(void)
{
    (void)pthread_once(&g_bridge_once, bridge_init_once);
    return g_bridge_ready;
}

static kova_llvm_bridge_status report_unavailable(kova_llvm_bridge_error *error)
{
    if (error != NULL) {
        (void)snprintf(error->message, sizeof(error->message), "%s",
                       g_bridge_error[0] ? g_bridge_error
                                         : "LLVM bridge implementation unavailable");
    }
    return KOVA_LLVM_BRIDGE_UNAVAILABLE;
}

int32_t kova_llvm_bridge_worker_entry(const char *request_path)
{
    if (!ensure_bridge_loaded()) {
        fprintf(stderr, "%s\n",
                g_bridge_error[0] ? g_bridge_error
                                  : "LLVM bridge implementation unavailable");
        return 64 + KOVA_LLVM_BRIDGE_UNAVAILABLE;
    }
    return g_bridge_vt.worker_entry(request_path);
}

int64_t kova_llvm_bridge_gzip_size(const uint8_t *data, int64_t size)
{
    if (!ensure_bridge_loaded()) {
        return -1;
    }
    return g_bridge_vt.gzip_size(data, size);
}

kova_llvm_bridge_status kova_llvm_bridge_wasm_symbols(
    const char *path, const char *output_path, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.wasm_symbols(path, output_path, error);
}

kova_llvm_bridge_status kova_llvm_bridge_default_host_triple(char *buf, size_t cap)
{
    if (!ensure_bridge_loaded()) {
        if (buf != NULL && cap != 0) {
            buf[0] = '\0';
        }
        return KOVA_LLVM_BRIDGE_UNAVAILABLE;
    }
    return g_bridge_vt.default_host_triple(buf, cap);
}

kova_llvm_bridge_status kova_llvm_bridge_host_cpu_profile(char *buf, size_t cap)
{
    if (!ensure_bridge_loaded() || !g_bridge_vt.host_cpu_profile)
        return KOVA_LLVM_BRIDGE_UNAVAILABLE;
    return g_bridge_vt.host_cpu_profile(buf, cap);
}

int32_t kova_llvm_bridge_is_host_target(const char *triple)
{
    if (!ensure_bridge_loaded()) {
        return 0;
    }
    return g_bridge_vt.is_host_target(triple);
}

kova_llvm_bridge_status kova_llvm_bridge_canonical_layout_target(
    const char *triple, char *buf, size_t cap)
{
    if (!ensure_bridge_loaded()) {
        if (buf != NULL && cap != 0) {
            buf[0] = '\0';
        }
        return KOVA_LLVM_BRIDGE_UNAVAILABLE;
    }
    return g_bridge_vt.canonical_layout_target(triple, buf, cap);
}

kova_llvm_bridge_status kova_llvm_bridge_layout_query(
    const char *triple, const char *ir_decls, const char *type_name,
    uint64_t *out_size, uint64_t *out_align, char *out_field_offsets_json,
    size_t json_cap, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        if (out_size != NULL) {
            *out_size = 0;
        }
        if (out_align != NULL) {
            *out_align = 0;
        }
        if (out_field_offsets_json != NULL && json_cap != 0) {
            out_field_offsets_json[0] = '\0';
        }
        return report_unavailable(error);
    }
    return g_bridge_vt.layout_query(triple, ir_decls, type_name, out_size,
                                    out_align, out_field_offsets_json, json_cap,
                                    error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_create(
    const kova_llvm_bridge_cgu_options *options,
    kova_llvm_bridge_cgu **out_cgu, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        if (out_cgu != NULL) {
            *out_cgu = NULL;
        }
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_create(options, out_cgu, error);
}
kova_llvm_bridge_status kova_llvm_bridge_cgu_create_with_cpu(const kova_llvm_bridge_cgu_options *options, const char *target_cpu, kova_llvm_bridge_cgu **out_cgu, kova_llvm_bridge_error *error) {
    if (out_cgu != NULL)
        *out_cgu = NULL;
    if (!ensure_bridge_loaded())
        return report_unavailable(error);
    if (g_bridge_vt.cgu_create_with_cpu != NULL)
        return g_bridge_vt.cgu_create_with_cpu(options, target_cpu, out_cgu, error);
    if ((target_cpu == NULL || *target_cpu == '\0') &&
        g_bridge_vt.cgu_create != NULL)
        return g_bridge_vt.cgu_create(options, out_cgu, error);
    if (out_cgu != NULL)
        *out_cgu = NULL;
    if (error != NULL)
        (void)snprintf(error->message, sizeof(error->message),
                       "loaded bridge library does not support kova_llvm_bridge_cgu_create_with_cpu");
    return KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET;
}
kova_llvm_bridge_status kova_llvm_bridge_cgu_get_target_info(
    const kova_llvm_bridge_cgu *cgu, kova_llvm_bridge_target_info *out_target,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        if (out_target != NULL) {
            out_target->triple = NULL;
            out_target->data_layout = NULL;
        }
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_get_target_info(cgu, out_target, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_load_ir(
    kova_llvm_bridge_cgu *cgu, const char *ir, size_t ir_size,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_load_ir(cgu, ir, ir_size, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_lower_pir(
    kova_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const kova_llvm_bridge_pir_options *options, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_lower_pir(cgu, pir_blob, pir_size, options, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_lower_pir_profiled(
    kova_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const kova_llvm_bridge_pir_options *options, const CguAnalysisV1 *analysis,
    const kova_llvm_bridge_pgo_plan_v2 *pgo,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded() || !g_bridge_vt.cgu_lower_pir_profiled)
        return report_unavailable(error);
    return g_bridge_vt.cgu_lower_pir_profiled(cgu, pir_blob, pir_size, options, analysis, pgo, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_set_c_abi_plan(
    kova_llvm_bridge_cgu *cgu, const CAbiPlanV1 *plan, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded() || !g_bridge_vt.cgu_set_c_abi_plan)
        return report_unavailable(error);
    return g_bridge_vt.cgu_set_c_abi_plan(cgu, plan, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_lower_pir_analyzed(
    kova_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const kova_llvm_bridge_pir_options *options, const CguAnalysisV1 *analysis,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    if (g_bridge_vt.cgu_lower_pir_analyzed != NULL) {
        return g_bridge_vt.cgu_lower_pir_analyzed(cgu, pir_blob, pir_size,
                                                  options, analysis, error);
    }
    return g_bridge_vt.cgu_lower_pir(cgu, pir_blob, pir_size, options, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_load_portable_bitcode(
    kova_llvm_bridge_cgu *cgu, const char *path, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_load_portable_bitcode(cgu, path, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_optimize(
    kova_llvm_bridge_cgu *cgu, uint32_t opt_level, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_optimize(cgu, opt_level, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_optimize_sanitized(
    kova_llvm_bridge_cgu *cgu, uint32_t opt_level, uint32_t sanitizer,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_optimize_sanitized(cgu, opt_level, sanitizer, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_run_coroutine_passes(
    kova_llvm_bridge_cgu *cgu, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_run_coroutine_passes(cgu, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_emit_ir(
    kova_llvm_bridge_cgu *cgu, const char *output_path,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_emit_ir(cgu, output_path, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_emit_bitcode(
    kova_llvm_bridge_cgu *cgu, const char *output_path, uint32_t thin_lto,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_emit_bitcode(cgu, output_path, thin_lto, error);
}

kova_llvm_bridge_status kova_llvm_bridge_cgu_emit_object(
    kova_llvm_bridge_cgu *cgu, const char *output_path,
    const char *split_dwarf_output_path, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.cgu_emit_object(cgu, output_path,
                                       split_dwarf_output_path, error);
}

void kova_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu *cgu)
{
    if (cgu == NULL) {
        return;
    }
    if (!ensure_bridge_loaded()) {
        return;
    }
    g_bridge_vt.cgu_destroy(cgu);
}

kova_llvm_bridge_status kova_llvm_bridge_write_archive(
    const char *output_path, const char *const *member_paths,
    size_t member_count, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.write_archive(output_path, member_paths, member_count,
                                     error);
}

kova_llvm_bridge_status kova_llvm_bridge_link_native(
    const kova_llvm_bridge_link_options *options, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.link_native(options, error);
}

kova_llvm_bridge_status kova_llvm_bridge_link_wasm(
    const kova_llvm_bridge_link_options *options, kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        return report_unavailable(error);
    }
    return g_bridge_vt.link_wasm(options, error);
}

kova_llvm_bridge_status kova_llvm_bridge_jitlink_hotpatch(
    const char *object_path, const char *uds_socket_path,
    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t *out_entry_addr, uint64_t *out_epoch,
    kova_llvm_bridge_error *error)
{
    if (!ensure_bridge_loaded()) {
        if (out_entry_addr != NULL) {
            *out_entry_addr = 0;
        }
        if (out_epoch != NULL) {
            *out_epoch = 0;
        }
        return report_unavailable(error);
    }
    return g_bridge_vt.jitlink_hotpatch(object_path, uds_socket_path,
                                        entry_symbol, slot_index, addr_hint,
                                        out_entry_addr, out_epoch, error);
}

kova_llvm_bridge_status kova_llvm_bridge_jit_run_objects(
    const char *const *object_paths, size_t object_count,
    const char *runtime_dylib_path, int argc, const char *const *argv,
    int *out_exit_code, char *error_buf)
{
    if (!ensure_bridge_loaded()) {
        if (out_exit_code != NULL) {
            *out_exit_code = 0;
        }
        if (error_buf != NULL) {
            (void)snprintf(error_buf, 512, "%s",
                           g_bridge_error[0] ? g_bridge_error
                                             : "LLVM bridge implementation unavailable");
        }
        return KOVA_LLVM_BRIDGE_UNAVAILABLE;
    }
    return g_bridge_vt.jit_run_objects(object_paths, object_count,
                                       runtime_dylib_path, argc, argv,
                                       out_exit_code, error_buf);
}

/* Dec-21 Stage-0 bootstrap seed compatibility forwarding aliases. */
int32_t keel_llvm_bridge_worker_entry(const char* request_path) { return kova_llvm_bridge_worker_entry(request_path); }
int64_t keel_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) { return kova_llvm_bridge_gzip_size(data, size); }
kova_llvm_bridge_status keel_llvm_bridge_wasm_symbols(const char* path, const char* output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_wasm_symbols(path, output_path, error); }
kova_llvm_bridge_status keel_llvm_bridge_default_host_triple(char* buf, size_t cap) { return kova_llvm_bridge_default_host_triple(buf, cap); }
kova_llvm_bridge_status keel_llvm_bridge_host_cpu_profile(char* buf, size_t cap) { return kova_llvm_bridge_host_cpu_profile(buf, cap); }
int32_t keel_llvm_bridge_is_host_target(const char* triple) { return kova_llvm_bridge_is_host_target(triple); }
kova_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(const char* triple, char* buf, size_t cap) { return kova_llvm_bridge_canonical_layout_target(triple, buf, cap); }
kova_llvm_bridge_status keel_llvm_bridge_layout_query(const char* triple, const char* ir_decls, const char* type_name, uint64_t* out_size, uint64_t* out_align, char* out_field_offsets_json, size_t json_cap, kova_llvm_bridge_error* error) { return kova_llvm_bridge_layout_query(triple, ir_decls, type_name, out_size, out_align, out_field_offsets_json, json_cap, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_create(const kova_llvm_bridge_cgu_options* options, kova_llvm_bridge_cgu** out_cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_create(options, out_cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_create_with_cpu(const kova_llvm_bridge_cgu_options* options, const char* target_cpu, kova_llvm_bridge_cgu** out_cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_create_with_cpu(options, target_cpu, out_cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(const kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_target_info* out_target, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_get_target_info(cgu, out_target, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(kova_llvm_bridge_cgu* cgu, const char* ir, size_t ir_size, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_load_ir(cgu, ir, ir_size, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(kova_llvm_bridge_cgu* cgu, const uint8_t* pir_blob, size_t pir_size, const kova_llvm_bridge_pir_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_lower_pir(cgu, pir_blob, pir_size, options, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_load_portable_bitcode(kova_llvm_bridge_cgu* cgu, const char* path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_load_portable_bitcode(cgu, path, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize(kova_llvm_bridge_cgu* cgu, uint32_t opt_level, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_optimize(cgu, opt_level, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(kova_llvm_bridge_cgu* cgu, uint32_t opt_level, uint32_t sanitizer, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_optimize_sanitized(cgu, opt_level, sanitizer, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_run_coroutine_passes(cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(kova_llvm_bridge_cgu* cgu, const char* output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_ir(cgu, output_path, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(kova_llvm_bridge_cgu* cgu, const char* output_path, uint32_t thin_lto, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_bitcode(cgu, output_path, thin_lto, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(kova_llvm_bridge_cgu* cgu, const char* output_path, const char* split_dwarf_output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_object(cgu, output_path, split_dwarf_output_path, error); }
void keel_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu* cgu) { kova_llvm_bridge_cgu_destroy(cgu); }
kova_llvm_bridge_status keel_llvm_bridge_write_archive(const char* output_path, const char* const* member_paths, size_t member_count, kova_llvm_bridge_error* error) { return kova_llvm_bridge_write_archive(output_path, member_paths, member_count, error); }
kova_llvm_bridge_status keel_llvm_bridge_link_native(const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_link_native(options, error); }
kova_llvm_bridge_status keel_llvm_bridge_link_wasm(const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_link_wasm(options, error); }
kova_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(const char* object_path, const char* uds_socket_path, const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint, uint64_t* out_entry_addr, uint64_t* out_epoch, kova_llvm_bridge_error* error) { return kova_llvm_bridge_jitlink_hotpatch(object_path, uds_socket_path, entry_symbol, slot_index, addr_hint, out_entry_addr, out_epoch, error); }
kova_llvm_bridge_status keel_llvm_bridge_jit_run_objects(const char* const* object_paths, size_t object_count, const char* runtime_dylib_path, int argc, const char* const* argv, int* out_exit_code, char* error_buf) { return kova_llvm_bridge_jit_run_objects(object_paths, object_count, runtime_dylib_path, argc, argv, out_exit_code, error_buf); }
