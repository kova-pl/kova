/* Local GC page and platform hooks. */
#include "rt_mem_internal.h"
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

void keel_mem_gc_record_collection(uint64_t reclaimed) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_local_gc_collections, 1);
    keel_perf_count(KEEL_PERF_local_gc_reclaimed_objects, reclaimed);
#else
    (void)reclaimed;
#endif
}
