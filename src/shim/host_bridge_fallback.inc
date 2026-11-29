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

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_build_wasm_package)(
    int64_t project, const char* input, const char* target, int64_t opt, const char* output,
    int64_t emit, const char* manifest, const char* base_url, int64_t wasm_debug, const char* kir,
    const char* snapshot, int64_t trace, const char* object, const char* libraries, int64_t sources,
    int64_t split_request, int64_t context, int64_t (*visit)(int64_t, int64_t, int64_t)) {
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
    (void)split_request;
    (void)context;
    (void)visit;
    return keel_isolated_host_unavailable("Wasm package dispatch");
}

KEEL_ISOLATED_ALIAS(keel_host_build_wasm_package)

KEEL_ISOLATED_WEAK int64_t KEEL_ISOLATED_FALLBACK(keel_host_dispatch_current_tool)(int64_t argc) {
    (void)argc;
    (void)keel_isolated_host_unavailable("host tool dispatch");
    return 127;
}

KEEL_ISOLATED_ALIAS(keel_host_dispatch_current_tool)
