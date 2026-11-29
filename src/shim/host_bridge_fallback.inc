/*
 * Isolated Stage-2 links include the host shim but not the optional Stage-0
 * host driver. Keep the driver ABI resolvable there; a strong definition from
 * the host driver takes precedence in production links.
 */

static int64_t keel_isolated_host_unavailable(const char* operation) {
    fprintf(stderr, "error: %s requires the native host driver\n", operation);
    return 1;
}

#if defined(_MSC_VER)
#define KEEL_ISOLATED_FALLBACK(name) keel_isolated_fallback_##name
#define KEEL_ISOLATED_WEAK
#define KEEL_ISOLATED_ALIAS(name) \
    __pragma(comment(linker, "/alternatename:" #name "=" "keel_isolated_fallback_" #name));
#else
#define KEEL_ISOLATED_FALLBACK(name) name
#define KEEL_ISOLATED_WEAK __attribute__((weak))
#define KEEL_ISOLATED_ALIAS(name)
#endif

typedef int64_t (*keel_isolated_complete_fn)(int64_t);
typedef int64_t (*keel_isolated_visit_fn)(int64_t, int64_t, keel_isolated_complete_fn);

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_with_project_snapshot)(
    const char* input, const char* command, const char* target, int64_t system_libs,
    int64_t eject, int64_t help, const char* definitions, const char* cache, int64_t fields,
    int64_t inputs, const char* root, int64_t directory, int64_t layout, int64_t split_request,
    int64_t publication, int64_t context, keel_isolated_visit_fn visit) {
    (void)input;
    (void)command;
    (void)target;
    (void)system_libs;
    (void)eject;
    (void)help;
    (void)definitions;
    (void)cache;
    (void)fields;
    (void)inputs;
    (void)root;
    (void)directory;
    (void)layout;
    (void)split_request;
    (void)publication;
    (void)context;
    (void)visit;
    return keel_isolated_host_unavailable("project snapshot");
}

KEEL_ISOLATED_ALIAS(keel_host_with_project_snapshot)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_prepare_native_inputs)(
    int64_t project, int64_t index, const char* target, int64_t testing, const char* cache,
    int64_t archive, int64_t objects, int64_t libraries, int64_t paths) {
    (void)project;
    (void)index;
    (void)target;
    (void)testing;
    (void)cache;
    (void)archive;
    (void)objects;
    (void)libraries;
    (void)paths;
    return keel_isolated_host_unavailable("native input resolution");
}

KEEL_ISOLATED_ALIAS(keel_host_prepare_native_inputs)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_observed_build_ex)(
    int64_t project, const char* input, const char* kir, const char* output, const char* object,
    int64_t opt, const char* libraries, int64_t self_link, const char* anchors,
    int64_t verify_lock, int64_t release_symbols, int64_t release, const char* linkage,
    const char* linker, const char* probe, int64_t probe_fields) {
    (void)project;
    (void)input;
    (void)kir;
    (void)output;
    (void)object;
    (void)opt;
    (void)libraries;
    (void)self_link;
    (void)anchors;
    (void)verify_lock;
    (void)release_symbols;
    (void)release;
    (void)linkage;
    (void)linker;
    (void)probe;
    (void)probe_fields;
    return keel_isolated_host_unavailable("observed build");
}

KEEL_ISOLATED_ALIAS(keel_host_observed_build_ex)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_build_kir)(
    const char* kir, const char* output, const char* object, int64_t opt, int64_t self_link,
    const char* libraries, int64_t verify_llvm, int64_t retain_debug_obj, int64_t artifact_kind,
    int64_t line_tables, int64_t release, const char* linkage, const char* linker, int64_t project,
    int64_t index, const char* cache, int64_t paths, const char* wasm_target, int64_t wasm_debug,
    int64_t fields, int64_t context, int64_t (*link_wasm)(int64_t, int64_t)) {
    (void)kir;
    (void)output;
    (void)object;
    (void)opt;
    (void)self_link;
    (void)libraries;
    (void)verify_llvm;
    (void)retain_debug_obj;
    (void)artifact_kind;
    (void)line_tables;
    (void)release;
    (void)linkage;
    (void)linker;
    (void)project;
    (void)index;
    (void)cache;
    (void)paths;
    (void)wasm_target;
    (void)wasm_debug;
    (void)fields;
    (void)context;
    (void)link_wasm;
    return keel_isolated_host_unavailable("KIR build dispatch");
}

KEEL_ISOLATED_ALIAS(keel_host_build_kir)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_build_wasm_package)(
    int64_t project, const char* input, const char* target, int64_t opt, const char* output,
    int64_t emit, const char* manifest, const char* base_url, int64_t wasm_debug, const char* kir,
    const char* snapshot, int64_t trace, const char* object, const char* libraries, int64_t sources) {
    (void)project;
    (void)input;
    (void)target;
    (void)opt;
    (void)output;
    (void)emit;
    (void)manifest;
    (void)base_url;
    (void)wasm_debug;
    (void)kir;
    (void)snapshot;
    (void)trace;
    (void)object;
    (void)libraries;
    (void)sources;
    return keel_isolated_host_unavailable("Wasm package dispatch");
}

KEEL_ISOLATED_ALIAS(keel_host_build_wasm_package)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_backend_inspect_kir_target)(
    const char* kir, int64_t opt_level, int64_t emit_llvm, const char* graph, const char* header,
    int64_t dump_ir, const char* target, int64_t wasm_debug) {
    (void)kir;
    (void)opt_level;
    (void)emit_llvm;
    (void)graph;
    (void)header;
    (void)dump_ir;
    (void)target;
    (void)wasm_debug;
    return keel_isolated_host_unavailable("KIR target inspection");
}

KEEL_ISOLATED_ALIAS(keel_backend_inspect_kir_target)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_dispatch_current_tool)(int64_t argc) {
    (void)argc;
    (void)keel_isolated_host_unavailable("host tool dispatch");
    return 127;
}

KEEL_ISOLATED_ALIAS(keel_host_dispatch_current_tool)
