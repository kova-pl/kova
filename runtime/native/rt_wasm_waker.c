#include "rt_wasm_internal.h"

#if defined(__wasm__)
#include "kova/runtime/rt_stackless.h"
#else
static bool keel_wasm_stepping;
#endif

enum { WASM_WAKER_CAP = 256, WASM_WAKER_MASK = WASM_WAKER_CAP - 1 };

typedef struct {
    void* frame;
    void (*resume)(void*);
#if defined(__wasm__)
    keel_cleanup_node_t* cleanup;
    keel_async_frame_hdr_t* frame_head;
#endif
    uint32_t id;
    bool ready;
} wasm_waker_t;

#if defined(KEEL_WASM_MINIMAL)
static wasm_waker_t* wasm_wakers;
static unsigned wasm_waker_capacity;

static bool wasm_grow_wakers(void) {
    if (wasm_waker_capacity == WASM_WAKER_CAP) return false;
    unsigned capacity = wasm_waker_capacity ? 2 * wasm_waker_capacity : 64;
    wasm_waker_t* table = realloc(wasm_wakers, capacity * sizeof(*table));
    if (!table) return false;
    memset(table + wasm_waker_capacity, 0, (capacity - wasm_waker_capacity) * sizeof(*table));
    wasm_wakers = table;
    wasm_waker_capacity = capacity;
    return true;
}
#else
static wasm_waker_t wasm_wakers[WASM_WAKER_CAP];
#define wasm_waker_capacity WASM_WAKER_CAP
#endif
static unsigned wasm_next_waker;
static uint8_t wasm_ready[WASM_WAKER_CAP];
static unsigned wasm_ready_head;
static unsigned wasm_ready_count;

#if defined(__wasm__)
static KEEL_WASM_TLS keel_cleanup_node_t* wasm_step_host_cleanup;
static KEEL_WASM_TLS keel_async_frame_hdr_t* wasm_step_host_frame;
static KEEL_WASM_TLS bool wasm_step_has_host_state;
#endif

static unsigned wasm_find_waker_slot(void) {
    for (unsigned i = 0; i < wasm_waker_capacity; ++i) {
        unsigned index = (wasm_next_waker + i) & (wasm_waker_capacity - 1);
        const wasm_waker_t* waker = &wasm_wakers[index];
        /* Retire a slot before its generation can wrap and revive a stale ID. */
        if (!waker->resume && waker->id <= UINT32_MAX - WASM_WAKER_CAP) return index;
    }
    return wasm_waker_capacity;
}

KEEL_WASM_ABI uint32_t kova_wasm_register_waker(void* async_frame, void (*resume_fn)(void*)) {
    if (!resume_fn) return 0;
    unsigned index = wasm_find_waker_slot();
    if (index == wasm_waker_capacity) {
#if defined(KEEL_WASM_MINIMAL)
        if (!wasm_grow_wakers()) return 0;
#else
        return 0;
#endif
    }
    wasm_waker_t* waker = &wasm_wakers[index];
    uint32_t generation = (waker->id & ~(uint32_t)WASM_WAKER_MASK) + WASM_WAKER_CAP;
    *waker = (wasm_waker_t){.frame = async_frame, .resume = resume_fn, .id = generation | index};
#if defined(__wasm__)
    waker->cleanup = keel_wasm_cleanup_chain;
    keel_wasm_cleanup_chain = NULL;
    waker->frame_head = keel_wasm_swap_frame_head(NULL);
#endif
    wasm_next_waker = (index + 1) & (wasm_waker_capacity - 1);
    return waker->id;
}

KEEL_WASM_ABI void kova_wasm_wake(uint32_t waker_id) {
    unsigned index = waker_id & WASM_WAKER_MASK;
    if (index >= wasm_waker_capacity) return;
    wasm_waker_t* waker = &wasm_wakers[index];
    if (waker->id != waker_id || !waker->resume || waker->ready) return;
    waker->ready = true;
    wasm_ready[(wasm_ready_head + wasm_ready_count) & WASM_WAKER_MASK] = (uint8_t)index;
    ++wasm_ready_count;
}

#if defined(__wasm__)
KEEL_WASM_ABI void keel_wasm_cancel_waker(uint32_t id, void (*resume)(void*)) {
    unsigned index = id & WASM_WAKER_MASK;
    if (!resume || index >= wasm_waker_capacity) return;
    wasm_waker_t* entry = &wasm_wakers[index];
    if (entry->id != id || entry->resume != resume || entry->ready) return;
    const wasm_waker_t waker = *entry;
    *entry = (wasm_waker_t){.id = id};
    keel_cleanup_node_t* host_cleanup = keel_wasm_cleanup_chain;
    keel_async_frame_hdr_t* host_frame = keel_wasm_swap_frame_head(waker.frame_head);
    keel_wasm_cleanup_chain = waker.cleanup;
    keel_wasm_canceling = true;
    keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_CANCEL);
    keel_wasm_canceling = false;
    keel_wasm_swap_frame_head(host_frame);
    keel_wasm_cleanup_chain = host_cleanup;
}
#endif

KEEL_WASM_ABI uint32_t kova_wasm_step(void) {
    if (keel_wasm_stepping) return 0;
    keel_wasm_stepping = true;
    unsigned count = wasm_ready_count;
    for (unsigned i = 0; i < count; ++i) {
        unsigned index = wasm_ready[wasm_ready_head];
        wasm_ready_head = (wasm_ready_head + 1) & WASM_WAKER_MASK;
        --wasm_ready_count;
        wasm_waker_t* entry = &wasm_wakers[index];
        wasm_waker_t waker = *entry;
        *entry = (wasm_waker_t){.id = waker.id};

#if defined(__wasm__)
        keel_cleanup_node_t* host_cleanup = keel_wasm_cleanup_chain;
        keel_async_frame_hdr_t* host_frame = keel_wasm_swap_frame_head(waker.frame_head);
        wasm_step_host_cleanup = host_cleanup;
        wasm_step_host_frame = host_frame;
        wasm_step_has_host_state = true;
        keel_wasm_cleanup_chain = waker.cleanup;
#endif
        waker.resume(waker.frame);
#if defined(__wasm__)
        keel_wasm_swap_frame_head(host_frame);
        keel_wasm_cleanup_chain = host_cleanup;
        wasm_step_host_frame = NULL;
        wasm_step_host_cleanup = NULL;
        wasm_step_has_host_state = false;
#endif
    }
    keel_wasm_stepping = false;
    return count;
}


#if defined(__wasm__)
bool keel_wasm_recover_step(void) {
    const bool had_host_state = wasm_step_has_host_state;
    if (had_host_state) {
        keel_wasm_swap_frame_head(wasm_step_host_frame);
        keel_wasm_cleanup_chain = wasm_step_host_cleanup;
        wasm_step_host_frame = NULL;
        wasm_step_host_cleanup = NULL;
        wasm_step_has_host_state = false;
    } else if (keel_wasm_stepping) {
        keel_wasm_swap_frame_head(NULL);
        keel_wasm_cleanup_chain = NULL;
    }
    keel_wasm_canceling = false;
    keel_wasm_stepping = false;
    return had_host_state;
}

KEEL_WASM_ABI uint32_t keel_wasm_ready_count(void) { return wasm_ready_count; }
#endif
