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

#if !defined(__wasm__)
#include "rt_resource_internal.h"
extern kova_resource_txn_t *kova_txn_new(kova_resource_group_t *, const kova_resource_request_t *);
extern void kova_commit_chunk(kova_resource_txn_t *, size_t);
extern void kova_chunk_end(kova_resource_txn_t *, bool);
extern void kova_rg_lock(void);
extern void kova_rg_unlock(void);
extern void kova_txn_end(kova_resource_txn_t *);
extern bool kova_frame_update(kova_resource_group_t *, size_t, bool, bool, uint64_t);
extern kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *);
extern int32_t kova_rg_current_checked(kova_resource_group_t **);
extern void kova_arena_retire(keel_async_slab_t *);

typedef struct {
    kova_resource_group_t *group;
    kova_resource_txn_t *physical;
    size_t chain_bytes;
    size_t chain_live;
    keel_async_slab_chunk_t *queue_next;
    // One bit per aligned frame start. A non-LIFO free retires its
    // logical charge even though bump storage cannot yet be reused.
    unsigned char starts[];
} chunk_owner_t;
static chunk_owner_t *token(keel_async_slab_chunk_t *chunk) {
    return chunk ? (chunk_owner_t *)(uintptr_t)chunk->reserved : NULL;
}
extern bool kova_reclaim_prepare(void);
extern void kova_reclaim_submit(keel_async_slab_chunk_t *);
keel_async_slab_chunk_t **kova_reclaim_link(keel_async_slab_chunk_t *chunk) {
    return &token(chunk)->queue_next;
}
void kova_chunk_pending(keel_async_slab_chunk_t *chunk) {
    chunk_owner_t *o = token(chunk);
    kova_rg_lock();
    for (kova_resource_group_t *g = o->group; g; g = g->parent)
        kova_rg_frames(g)->pending_reclaim += o->chain_bytes;
    kova_rg_unlock();
}
void kova_chunk_release(keel_async_slab_chunk_t *chunk, bool pending) {
    chunk_owner_t *o = token(chunk);
    if (!o)
        sl_global_frame_sub(chunk->capacity);
    if (keel_mem_asan_active())
        keel_mem_asan_unpoison(slab_chunk_data(chunk), chunk->capacity);
    free(chunk);
    if (o) {
        kova_chunk_end(o->physical, pending);
        free(o);
    }
}
void kova_owned_slab_destroy(keel_async_slab_t *slab, struct kova_resource_owner *owner) {
    (void)owner;
    if (!slab)
        return;
    keel_async_slab_chunk_t *chunk = slab->current;
    slab->current = NULL;
    slab->live = 0;
    chunk_owner_t *o = token(chunk);
    if (o)
        kova_frame_update(o->group, o->chain_live, false, false, o->chain_live ? 0 : 0 - o->chain_bytes);
    kova_arena_retire(slab);
    if (o) {
        kova_reclaim_submit(chunk);
        return;
    }
    while (chunk) {
        keel_async_slab_chunk_t *prev = chunk->prev;
        kova_chunk_release(chunk, false);
        chunk = prev;
    }
}

void keel_async_slab_destroy(keel_async_slab_t *slab) { kova_owned_slab_destroy(slab, NULL); }
void *kova_owned_slab_alloc(keel_async_slab_t *slab, size_t bytes, struct kova_resource_owner *owner) {
    kova_resource_group_t *g = (kova_resource_group_t *)owner;
#else
KEEL_WASM_ABI void keel_async_slab_destroy(keel_async_slab_t *slab) {
    if (!slab)
        return;
    keel_async_slab_chunk_t *chunk = slab->current;
    while (chunk) {
        keel_async_slab_chunk_t *prev = chunk->prev;
        sl_global_frame_sub(chunk->capacity);
        free(chunk);
        chunk = prev;
    }
    slab->current = NULL;
    slab->live = 0;
}

KEEL_WASM_ABI void *keel_async_slab_alloc(keel_async_slab_t *slab, size_t bytes) {
#endif
#if !defined(__wasm__)
    if (g && (!slab || bytes > SIZE_MAX - 15u))
        return NULL;
#endif
    if (!slab)
        return malloc(bytes ? bytes : 1);
    if (bytes > SIZE_MAX - 15u) {
        sl_budget_trap();
        return NULL;
    }
    const size_t need = sl_align16(bytes);
    keel_async_slab_chunk_t *chunk = slab->current;
#if !defined(__wasm__)
    chunk_owner_t *old = token(chunk);
    if (chunk && (old ? old->group : NULL) != g)
        return NULL;
    bool grow = !chunk || chunk->capacity - chunk->used < need;
    size_t reused = old && !old->chain_live ? old->chain_bytes : 0;
    if (g && !grow && !kova_frame_update(g, need, true, false, 0 - reused))
        return NULL;
#endif
    if (!chunk || chunk->capacity - chunk->used < need) {
        size_t capacity = chunk ? chunk->capacity : (size_t)KEEL_ASYNC_FRAME_INITIAL / 2u;
        if (capacity <= SIZE_MAX / 2u)
            capacity *= 2u;
        if (capacity < need)
            capacity = need;
        if (slab->live > slab->limit || capacity > slab->limit - slab->live ||
            capacity > SIZE_MAX - SLAB_HEADER_SIZE) {
#if !defined(__wasm__)
            if (g)
                goto rollback;
#endif
            sl_budget_trap();
            return NULL;
        }
#if !defined(__wasm__)
        chunk_owner_t *o = NULL;
        if (g) {
            if (old && !kova_reclaim_prepare())
                goto rollback;
            size_t n = SLAB_HEADER_SIZE + capacity;
            kova_resource_txn_t *txn =
                kova_txn_new(g, &(kova_resource_request_t){.amount = {[KOVA_RES_FRAME_BYTES] = need},
                                                           .physical_bytes = n});
            if (!txn) goto rollback;
            o = calloc(1, sizeof(*o) + capacity / 128 + (capacity % 128 != 0));
            if (!o) {
                kova_txn_end(txn);
                goto rollback;
            }
            o->group = g;
            o->physical = txn;
            o->chain_bytes = n + (old ? old->chain_bytes : 0);
            o->chain_live = old ? old->chain_live : 0;
        }
#endif
        keel_async_slab_chunk_t *next = malloc(SLAB_HEADER_SIZE + capacity);
#if !defined(__wasm__)
        if (!next && o) {
            kova_txn_end(o->physical);
            free(o);
            goto rollback;
        }
#endif
        if (!next)
            keel_rt_fatal_trap("async frame alloc failed");
        *next = (keel_async_slab_chunk_t){.prev = chunk, .capacity = capacity, .used = 0, .reserved = 0};
#if !defined(__wasm__)
        if (o) {
            next->reserved = (uintptr_t)o;
            kova_commit_chunk(o->physical, reused);
        }
        if (keel_mem_asan_active())
            keel_mem_asan_poison(slab_chunk_data(next), capacity);
#endif
        slab->current = chunk = next;
        slab->live += capacity;
        if (slab->live > slab->peak)
            slab->peak = slab->live;
#if !defined(__wasm__)
        if (!o)
#endif
            sl_global_frame_add(capacity);
    }
    void *result = slab_chunk_data(chunk) + chunk->used;
    chunk->used += need;
#if !defined(__wasm__)
    if (g) {
        chunk_owner_t *o = token(chunk);
        size_t unit = (chunk->used - need) / 16;
        o->starts[unit / 8] |= 1u << (unit % 8);
        o->chain_live += need;
    }
    if (keel_mem_asan_active())
        keel_mem_asan_unpoison(result, need);
#endif
    return result;
#if !defined(__wasm__)
rollback:
    return NULL;
#endif
}
#if !defined(__wasm__)
void *keel_async_slab_alloc(keel_async_slab_t *slab, size_t bytes) {
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    chunk_owner_t *o = slab ? token(slab->current) : NULL;
    kova_resource_group_t *g = o ? o->group : NULL;
    if (!o && ctx && slab == &ctx->arena && kova_rg_current_checked(&g))
        return NULL;
    void *ptr = kova_owned_slab_alloc(slab, bytes, (struct kova_resource_owner *)g);
    if (!ptr && g)
        sl_budget_trap();
    return ptr;
}
#endif

KEEL_WASM_ABI void keel_async_slab_free(keel_async_slab_t *slab, void *ptr, size_t bytes) {
    if (!ptr)
        return;
    if (!slab) {
        free(ptr);
        return;
    }
    if (bytes > SIZE_MAX - 15u)
        return;
    const size_t need = sl_align16(bytes);
    keel_async_slab_chunk_t *chunk = slab->current;
#if !defined(__wasm__)
    chunk_owner_t *head = token(chunk);
    if (head) {
        keel_async_slab_chunk_t *target = chunk;
        for (; target; target = target->prev) {
            uintptr_t offset = (uintptr_t)ptr - (uintptr_t)slab_chunk_data(target);
            if (offset >= target->used)
                continue;
            if (offset % 16 || need > target->used - offset || need > head->chain_live)
                return;
            size_t unit = offset / 16;
            unsigned char *bits = &token(target)->starts[unit / 8];
            unsigned mask = 1u << (unit % 8);
            if (!(*bits & mask))
                return;
            *bits &= ~mask;
            head->chain_live -= need;
            kova_frame_update(head->group, need, false, false, head->chain_live ? 0 : head->chain_bytes);
            if (keel_mem_asan_active())
                keel_mem_asan_poison(ptr, need);
            break;
        }
        if (!target || target != chunk)
            return;
    }
#endif
    if (!chunk || chunk->used < need)
        return;
    if ((uint8_t *)ptr != slab_chunk_data(chunk) + (chunk->used - need))
        return;
    chunk->used -= need;
#if !defined(__wasm__)
    if (!head && keel_mem_asan_active())
        keel_mem_asan_poison(ptr, need);
#endif
    while (chunk->used == 0 && chunk->prev) {
        keel_async_slab_chunk_t *prev = chunk->prev;
        slab->current = prev;
        slab->live -= chunk->capacity;
#if !defined(__wasm__)
        if (head) {
            chunk_owner_t *parent = token(prev);
            parent->chain_live = head->chain_live;
            if (!head->chain_live)
                kova_frame_update(head->group, 0, false, false, parent->chain_bytes - head->chain_bytes);
            head = parent;
        }
        kova_chunk_release(chunk, false);
#else
        sl_global_frame_sub(chunk->capacity);
        free(chunk);
#endif
        chunk = prev;
    }
}

#if !defined(KEEL_WASM_MINIMAL)
#if !defined(__wasm__)
extern bool kova_scheduler_snapshot(void *, kova_resource_group_snapshot_t *, uint64_t *);
extern kova_resource_group_t *kova_bound_group(void);

// Explicit scheduler queries must run before the caller releases its slot.
bool kova_scheduler_frame_stats(void *scheduler, keel_sl_stats_t *stats) {
    kova_resource_group_snapshot_t snap;
    uint64_t peak;
    if (!stats || !kova_scheduler_snapshot(scheduler, &snap, &peak))
        return false;
    stats->frame_bytes_live = snap.frame_bytes_live;
    stats->frame_bytes_peak = peak;
    return true;
}
#endif
void keel_async_slab_read_stats(keel_sl_stats_t* stats) {
#if !defined(__wasm__)
    kova_resource_group_t *g = kova_bound_group();
    if (g) {
        while (g->parent)
            g = g->parent;
        kova_rg_lock();
        stats->frame_bytes_live = kova_rg_frames(g)->frame_live;
        stats->frame_bytes_peak = kova_rg_frames(g)->frame_peak;
        kova_rg_unlock();
        return;
    }
#endif
    // Only legacy unowned slabs and Wasm contribute to the global counters.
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
