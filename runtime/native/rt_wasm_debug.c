#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"
#include "rt_stackless_internal.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_internal.h"
#include "rt_mem_internal.h"
#include <stdlib.h>
#include <string.h>
#endif

#if !defined(KEEL_WASM_BACKTRACE_ONLY)
static KEEL_RT_ATOMIC(int64_t) g_frame_live;
static KEEL_RT_ATOMIC(int64_t) g_frame_peak;

static void sl_global_frame_add(size_t bytes) {
    int64_t live = keel_rt_atomic_add(&g_frame_live, (int64_t)bytes, memory_order_acq_rel) +
                   (int64_t)bytes;
    int64_t peak = keel_rt_atomic_load(&g_frame_peak, memory_order_relaxed);
    while (live > peak &&
           !keel_rt_atomic_cas_weak(&g_frame_peak, &peak, live,
                                                  memory_order_acq_rel, memory_order_relaxed)) {
    }
}

static void sl_global_frame_sub(size_t bytes) {
    keel_rt_atomic_sub(&g_frame_live, (int64_t)bytes, memory_order_acq_rel);
}

static size_t sl_align16(size_t value) { return ((value ? value : 1) + 15u) & ~(size_t)15u; }

#define SLAB_HEADER_SIZE ((sizeof(keel_async_slab_chunk_t) + 15u) & ~(size_t)15u)

static void sl_budget_trap(void) {
    char message[640] = "async frame budget exceeded: ";
    const size_t prefix = sizeof("async frame budget exceeded: ") - 1;
    if (keel_async_backtrace_format(message + prefix, sizeof(message) - prefix) == 0) {
        message[prefix - 2] = '\0';
    }
    keel_rt_fatal_trap(message);
}

static uint8_t* slab_chunk_data(keel_async_slab_chunk_t* chunk) { return (uint8_t*)chunk + SLAB_HEADER_SIZE; }

KEEL_WASM_ABI void keel_async_slab_init(keel_async_slab_t* slab, size_t limit) {
    if (slab) *slab = (keel_async_slab_t){.limit = limit ? limit : KEEL_ASYNC_FRAME_LIMIT};
}

KEEL_WASM_ABI void keel_async_slab_destroy(keel_async_slab_t* slab) {
    if (!slab) return;
    keel_async_slab_chunk_t* chunk = slab->current;
    while (chunk) {
        keel_async_slab_chunk_t* prev = chunk->prev;
        sl_global_frame_sub(chunk->capacity);
#if !defined(__wasm__)
        if (keel_mem_asan_active()) keel_mem_asan_unpoison(slab_chunk_data(chunk), chunk->capacity);
#endif
        free(chunk);
        chunk = prev;
    }
    slab->current = NULL;
    slab->live = 0;
}

KEEL_WASM_ABI void* keel_async_slab_alloc(keel_async_slab_t* slab, size_t bytes) {
    if (!slab) return malloc(bytes ? bytes : 1);
    if (bytes > SIZE_MAX - 15u) {
        sl_budget_trap();
        return NULL;
    }
    const size_t need = sl_align16(bytes);
    keel_async_slab_chunk_t* chunk = slab->current;
    if (!chunk || chunk->capacity - chunk->used < need) {
        size_t capacity = chunk ? chunk->capacity : (size_t)KEEL_ASYNC_FRAME_INITIAL / 2u;
        if (capacity <= SIZE_MAX / 2u) capacity *= 2u;
        if (capacity < need) capacity = need;
        if (slab->live > slab->limit || capacity > slab->limit - slab->live ||
            capacity > SIZE_MAX - SLAB_HEADER_SIZE) {
            sl_budget_trap();
            return NULL;
        }
        keel_async_slab_chunk_t* next = malloc(SLAB_HEADER_SIZE + capacity);
        if (!next) keel_rt_fatal_trap("async frame alloc failed");
        *next = (keel_async_slab_chunk_t){.prev = chunk, .capacity = capacity, .used = 0, .reserved = 0};
#if !defined(__wasm__)
        if (keel_mem_asan_active()) keel_mem_asan_poison(slab_chunk_data(next), capacity);
#endif
        slab->current = chunk = next;
        slab->live += capacity;
        if (slab->live > slab->peak) slab->peak = slab->live;
        sl_global_frame_add(capacity);
    }
    void* result = slab_chunk_data(chunk) + chunk->used;
    chunk->used += need;
#if !defined(__wasm__)
    if (keel_mem_asan_active()) keel_mem_asan_unpoison(result, need);
#endif
    return result;
}

KEEL_WASM_ABI void keel_async_slab_free(keel_async_slab_t* slab, void* ptr, size_t bytes) {
    if (!ptr) return;
    if (!slab) {
        free(ptr);
        return;
    }
    if (bytes > SIZE_MAX - 15u) return;
    const size_t need = sl_align16(bytes);
    keel_async_slab_chunk_t* chunk = slab->current;
    if (!chunk || chunk->used < need) return;
    if ((uint8_t*)ptr != slab_chunk_data(chunk) + (chunk->used - need)) return;
    chunk->used -= need;
#if !defined(__wasm__)
    if (keel_mem_asan_active()) keel_mem_asan_poison(ptr, need);
#endif
    while (chunk->used == 0 && chunk->prev) {
        keel_async_slab_chunk_t* prev = chunk->prev;
        slab->current = prev;
        slab->live -= chunk->capacity;
        sl_global_frame_sub(chunk->capacity);
#if !defined(__wasm__)
        if (keel_mem_asan_active()) keel_mem_asan_unpoison(slab_chunk_data(chunk), chunk->capacity);
#endif
        free(chunk);
        chunk = prev;
    }
}


#if !defined(KEEL_WASM_MINIMAL)
void keel_async_slab_read_stats(keel_sl_stats_t* stats) {
    stats->frame_bytes_live = keel_rt_atomic_load(&g_frame_live, memory_order_relaxed);
    stats->frame_bytes_peak = keel_rt_atomic_load(&g_frame_peak, memory_order_relaxed);
}
#endif
#endif

#if defined(KEEL_WASM_MINIMAL) && !defined(KEEL_WASM_BACKTRACE_ONLY)
/* Standalone debug links override the weak frame hooks. In shared modules,
 * the debug hooks access the frame head owned by the micro-core. */
KEEL_WASM_ABI void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size) {
    if (!hdr) return;
    hdr->fn_name = fn_name ? fn_name : "?";
    hdr->suspend_point = 0;
    hdr->frame_size = frame_size;
    hdr->parent = keel_wasm_swap_frame_head(hdr);
}

KEEL_WASM_ABI void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point) {
    if (hdr) hdr->suspend_point = point;
}

KEEL_WASM_ABI void keel_async_frame_pop(keel_async_frame_hdr_t* hdr) {
    if (!hdr) return;
    keel_async_frame_hdr_t* head = keel_wasm_swap_frame_head(NULL);
    keel_async_frame_hdr_t** link = &head;
    while (*link && *link != hdr) link = &(*link)->parent;
    if (*link == hdr) *link = hdr->parent;
    keel_wasm_swap_frame_head(head);
}
#endif

static char* append_text(char* out, const char* text, size_t len) {
    memcpy(out, text, len);
    return out + len;
}

KEEL_WASM_ABI size_t keel_async_backtrace_format(char* out, size_t capacity) {
    if (!out || capacity == 0) return 0;
    out[0] = '\0';
#if defined(__wasm__)
    keel_async_frame_hdr_t* hdr = keel_wasm_swap_frame_head(NULL);
    keel_wasm_swap_frame_head(hdr);
#else
    keel_async_frame_hdr_t** slot = keel_async_frame_slot();
    keel_async_frame_hdr_t* hdr = slot ? *slot : NULL;
#endif
    size_t used = 0;
    const char suffix[] = "@suspend#";
    const char separator[] = " -> ";
    while (hdr) {
        char digits[10];
        size_t digit_count = 0;
        if (hdr->parent) {
            uint32_t point = hdr->suspend_point;
            do {
                digits[sizeof(digits) - 1 - digit_count++] = (char)('0' + point % 10);
                point /= 10;
            } while (point);
        }
        size_t suffix_len = hdr->parent ? sizeof(suffix) - 1 : 0;
        size_t separator_len = used ? sizeof(separator) - 1 : 0;
        size_t name_len = strlen(hdr->fn_name);
        size_t extra = suffix_len + separator_len + digit_count;
        if (extra >= capacity - used || name_len >= capacity - used - extra) break;
        char* cursor = append_text(out + used, separator, separator_len);
        cursor = append_text(cursor, hdr->fn_name, name_len);
        if (hdr->parent) {
            cursor = append_text(cursor, suffix, suffix_len);
            cursor = append_text(cursor, digits + sizeof(digits) - digit_count, digit_count);
        }
        *cursor = '\0';
        used += name_len + extra;
        hdr = hdr->parent;
    }
    return used;
}


#if !defined(KEEL_WASM_BACKTRACE_ONLY)
static KEEL_RT_ATOMIC(uint64_t) audit_live_bytes;
static KEEL_RT_ATOMIC(int64_t) audit_live_handles;
static KEEL_RT_ATOMIC(uint64_t) audit_alloc_total;

/* 0 is disarmed, 1 records a hit, and larger values encode the countdown
 * plus two. One atomic transition records the hit and ends injection. */
static KEEL_RT_ATOMIC(uint64_t) audit_oom_state;

KEEL_WASM_ABI int64_t keel_rt_audit_live_bytes(void) {
    return (int64_t)keel_rt_atomic_load(&audit_live_bytes, memory_order_relaxed);
}

KEEL_WASM_ABI int64_t keel_rt_audit_live_handles(void) {
    return keel_rt_atomic_load(&audit_live_handles, memory_order_relaxed);
}

KEEL_WASM_ABI int64_t keel_rt_audit_alloc_total(void) {
    return (int64_t)keel_rt_atomic_load(&audit_alloc_total, memory_order_relaxed);
}

KEEL_WASM_ABI void keel_rt_audit_oom_arm(int64_t fail_after_allocs) {
    uint64_t countdown = fail_after_allocs > 0 ? (uint64_t)fail_after_allocs : 0;
    keel_rt_atomic_store(&audit_oom_state, countdown + 2, memory_order_release);
}

KEEL_WASM_ABI void keel_rt_audit_oom_disarm(void) {
    uint64_t state = keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed);
    while (state >= 2 &&
           !keel_rt_atomic_cas_weak(&audit_oom_state, &state, 0,
                                    memory_order_acq_rel, memory_order_relaxed)) {}
}

KEEL_WASM_ABI int64_t keel_rt_audit_oom_hits(void) {
    return keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed) == 1;
}

bool keel_rt_audit_allow_alloc(void) {
    keel_rt_atomic_add(&audit_alloc_total, 1, memory_order_relaxed);
    uint64_t state = keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed);
    while (state >= 2) {
        if (keel_rt_atomic_cas_weak(&audit_oom_state, &state, state - 1,
                                    memory_order_acq_rel, memory_order_relaxed)) return state > 2;
    }
    return true;
}

void keel_rt_audit_resize(size_t old_size, size_t new_size) {
    keel_rt_atomic_add(&audit_live_bytes, (uint64_t)new_size - (uint64_t)old_size,
                       memory_order_relaxed);
}

void keel_rt_audit_change_handles(int delta) { keel_rt_atomic_add(&audit_live_handles, delta, memory_order_relaxed); }
#endif
