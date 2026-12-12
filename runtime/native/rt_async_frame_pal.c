#define KEEL_RT_WASM_INTERNAL
#include "rt_stackless_internal.h"
#include "keel/runtime/rt_wasm.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#endif
#if !defined(__wasm__)
#include "carrier_heartbeat.h"
#include <stdlib.h>

extern keel_async_slab_t* kova_sl_current_slab(void);
#endif

#if defined(__wasm__)
static KEEL_WASM_TLS keel_async_frame_hdr_t* sl_frame_head;

KEEL_WASM_ABI keel_async_frame_hdr_t* keel_wasm_swap_frame_head(keel_async_frame_hdr_t* head) {
    keel_async_frame_hdr_t* previous = sl_frame_head;
    sl_frame_head = head;
    return previous;
}
#endif

#if defined(__wasm__) && !defined(KEEL_WASM_MINIMAL)
static keel_async_frame_hdr_t** keel_async_frame_slot(void) { return &sl_frame_head; }
#endif

KEEL_WASM_ABI void* keel_async_frame_alloc(size_t bytes) {
    const size_t minimum = bytes ? bytes : 1;
    void* frame;
#if !defined(__wasm__)
    keel_async_slab_t* slab = kova_sl_current_slab();
    if (slab) frame = keel_async_slab_alloc(slab, bytes);
    else
#endif
        frame = malloc(minimum);
#if !defined(KEEL_WASM_MINIMAL)
    if (frame) keel_perf_record_frame_size(minimum);
#endif
    return frame;
}

KEEL_WASM_ABI void keel_async_frame_free(void* ptr, size_t bytes) {
    if (!ptr) return;
#if defined(__wasm__)
    (void)bytes;
#else
    keel_async_slab_t* slab = kova_sl_current_slab();
    if (slab) {
        keel_async_slab_free(slab, ptr, bytes);
        return;
    }
#endif
    free(ptr);
}

#if defined(KEEL_WASM_MINIMAL)
/* A standalone link can replace the stubs with the debug pack. Shared
 * modules need strong definitions so LLD resolves local calls directly. */
#if defined(KEEL_WASM_LAYERED)
#define KEEL_WASM_DEBUG_STUB KEEL_WASM_ABI
#else
#define KEEL_WASM_DEBUG_STUB __attribute__((weak))
#endif

KEEL_WASM_DEBUG_STUB
void* keel_async_slab_alloc(keel_async_slab_t* slab, size_t bytes) { (void)slab; return keel_async_frame_alloc(bytes); }

KEEL_WASM_DEBUG_STUB
void keel_async_slab_free(keel_async_slab_t* slab, void* ptr, size_t bytes) { (void)slab; keel_async_frame_free(ptr, bytes); }

KEEL_WASM_DEBUG_STUB
void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size) {
    (void)hdr;
    (void)fn_name;
    (void)frame_size;
}

KEEL_WASM_DEBUG_STUB
void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point) { (void)hdr; (void)point; }

KEEL_WASM_DEBUG_STUB
void keel_async_frame_pop(keel_async_frame_hdr_t* hdr) { (void)hdr; }
#undef KEEL_WASM_DEBUG_STUB
#else
void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size) {
    if (!hdr) return;
    keel_async_frame_hdr_t** slot = keel_async_frame_slot();
    hdr->parent = slot ? *slot : NULL;
    hdr->fn_name = fn_name ? fn_name : "?";
    hdr->suspend_point = 0;
    hdr->frame_size = frame_size;
    if (slot) *slot = hdr;
}

void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point) {
    if (!hdr) return;
    hdr->suspend_point = point;
#if !defined(__wasm__)
    keel_async_frame_hdr_t** slot = keel_async_frame_slot();
    if (slot) {
        uint32_t sites[4] = {0};
        keel_sl_heartbeat_flatten_sites(*slot, sites);
        keel_heartbeat_sites(point, sites);
    }
#endif
}

void keel_async_frame_pop(keel_async_frame_hdr_t* hdr) {
    keel_async_frame_hdr_t** link = keel_async_frame_slot();
    if (!hdr || !link) return;
    while (*link && *link != hdr) link = &(*link)->parent;
    if (*link == hdr) *link = hdr->parent;
}

#endif

KEEL_WASM_ABI int32_t keel_sl_coro_step(void* handle) {
    if (!handle) return 0;
    void** words = (void**)handle;
    keel_sl_resume_fn_t resume = (keel_sl_resume_fn_t)words[0];
    if (!resume) return 0;
    resume(handle);
    return words[0] != NULL;
}

KEEL_WASM_ABI void keel_sl_coro_destroy(void* handle) {
    if (!handle) return;
    void** words = (void**)handle;
    keel_sl_destroy_fn_t destroy = (keel_sl_destroy_fn_t)words[1];
    if (destroy) destroy(handle);
}

#if defined(__wasm__) && !defined(KEEL_WASM_MINIMAL)
#include <stdatomic.h>

static KEEL_RT_ATOMIC(int64_t) g_sl_fallbacks;

keel_sl_stats_t keel_sl_global_stats(void) {
    keel_sl_stats_t stats = {0};
    keel_async_slab_read_stats(&stats);
    stats.stackful_fallbacks = keel_rt_atomic_load(&g_sl_fallbacks, memory_order_relaxed);
    return stats;
}

void keel_sl_record_stackful_fallback(void) {
    keel_rt_atomic_add(&g_sl_fallbacks, 1, memory_order_relaxed);
    keel_perf_count(KEEL_PERF_stackless_fallbacks, 1);
}
#endif
