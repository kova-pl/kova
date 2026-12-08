/* Native and freestanding Wasm operations used by the Kova local collector. */
#include "../../runtime/native/rt_mem_internal.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#endif

_Static_assert(offsetof(keel_chunk_hdr_t, used_bytes) == 16 &&
               offsetof(keel_chunk_hdr_t, live_objects) == 24, "Kova GC chunk header ABI");

uint64_t keel_mem_gc_next_id(void) {
#if defined(KEEL_WASM_LEAN_MEM)
    /* The GC pack keeps its own IDs outside the arena manager's range. */
    static uint64_t next_id = UINT64_C(1) << 63;
    return next_id++;
#else
    return keel_mem_next_id();
#endif
}

size_t keel_mem_gc_header_size(void) {
#if defined(KEEL_WASM_LEAN_MEM)
    return sizeof(keel_chunk_hdr_t);
#else
    return sizeof(keel_chunk_hdr_t) + sizeof(void*);
#endif
}

void* keel_mem_gc_acquire_page(uint64_t id) {
#if defined(KEEL_WASM_LEAN_MEM)
    keel_chunk_hdr_t* header = keel_wasm_acquire_pages(1);
#else
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_acquire_chunk(&keel_mem_global_chunks);
    if (entry) entry->kind = CHUNK_LOCAL_GC;
    keel_mem_unlock_chunks();
    keel_chunk_hdr_t* header = entry ? entry->base : NULL;
#endif
    if (header) *header = (keel_chunk_hdr_t){.mgr_id = id, .generation = id};
    return header;
}

void keel_mem_gc_release_page(keel_chunk_hdr_t* header) {
#if defined(KEEL_WASM_LEAN_MEM)
    keel_wasm_release_pages(header, 1);
#else
    header->mgr_id = 0;
    keel_mem_lock_chunks();
    keel_mem_release_chunk(keel_mem_find_chunk(header), false);
    keel_mem_unlock_chunks();
#endif
}

bool keel_mem_gc_poison_enabled(void) {
#if defined(KEEL_WASM_LEAN_MEM)
    return false;
#else
    return keel_mem_sanitize_enabled();
#endif
}

void keel_mem_gc_scrub(void* payload, size_t size) {
    volatile unsigned char* bytes = payload;
    for (size_t i = 0; i < size; ++i) bytes[i] = 0;
}

bool keel_mem_gc_pin(void* owner, uint64_t fiber, bool ending) {
    struct { uint64_t fiber; uint32_t depth; } *pin = owner;
    if (ending) return keel_mem_island_unpin_mut(&pin->depth, &pin->fiber, fiber);
    keel_mem_island_pin_mut(&pin->depth, &pin->fiber, fiber);
    return false;
}

bool keel_mem_gc_require_unpinned(uint32_t depth) {
    return keel_mem_island_require_unpinned(depth);
}

typedef struct {
    keel_island_t** islands;
    size_t count;
    size_t capacity;
} gc_imports_t;

const void* keel_mem_gc_import(gc_imports_t* imports, keel_island_t* src) {
    return keel_mem_island_import_frozen(&imports->islands, &imports->count, &imports->capacity, src);
}

void keel_mem_gc_release_imports(gc_imports_t* imports) {
#if defined(KEEL_WASM_LEAN_MEM)
    for (size_t i = 0; i < imports->count; ++i) keel_island_release_frozen(imports->islands[i]);
#else
    keel_island_t* pending = NULL;
    for (size_t i = 0; i < imports->count; ++i) keel_mem_island_drop_ref(imports->islands[i], &pending);
    keel_mem_island_reclaim(pending);
#endif
    free(imports->islands);
}

void keel_mem_gc_bad_root(void) {
    keel_trap(KEEL_RT_TRAP_TEXT("local GC root must be a live object with its exact trace descriptor"));
}

void keel_mem_gc_bad_edge(void) {
    keel_trap(KEEL_RT_TRAP_TEXT("local GC trace offset exceeds object size"));
}

void keel_mem_gc_record_collection(uint64_t reclaimed) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_local_gc_collections, 1);
    keel_perf_count(KEEL_PERF_local_gc_reclaimed_objects, reclaimed);
#else
    (void)reclaimed;
#endif
}

#if defined(KEEL_NATIVE_ARENA_OBS)
typedef struct {
    keel_cleanup_node_t cleanup;
    keel_local_gc_t* gc;
} gc_scope_t;

void keel_mem_gc_clear_scope(keel_local_gc_t* gc);

static void gc_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    gc_scope_t* scope = ctx;
    keel_local_gc_t* gc = scope->gc;
    if (gc) keel_mem_gc_clear_scope(gc);
    free(scope);
    keel_local_gc_destroy(gc);
}

void* keel_mem_gc_install_scope(keel_local_gc_t* gc) {
    gc_scope_t* scope = malloc(sizeof(*scope));
    if (!scope) return NULL;
    scope->gc = gc;
    keel_cleanup_push(&scope->cleanup, KEEL_CLEANUP_KIND_USING, gc_cleanup, scope);
    return scope;
}

#endif

bool keel_mem_gc_prepare_destroy(void* scope, uint32_t depth) {
    if (!keel_mem_island_require_unpinned(depth)) return false;
#if defined(KEEL_NATIVE_ARENA_OBS)
    /* A saved unwind mark can still name the scope's cleanup node. */
    if (scope) ((gc_scope_t*)scope)->gc = NULL;
#else
    (void)scope;
#endif
    return true;
}
