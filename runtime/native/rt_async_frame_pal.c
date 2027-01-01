#define KEEL_RT_WASM_INTERNAL
#include "rt_stackless_internal.h"
#include "kova/runtime/task_layout_consts.h"
#include "kova/runtime/rt_wasm.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "kova/runtime/rt_perf_counters.h"
#endif
#if !defined(__wasm__)
#include "carrier_heartbeat.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_types.h"
#include "kova_pal_debug_os.h"
#include "rt_alloc_alignment.h"
#include <errno.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#include "rt_resource_internal.h"
#include "rt_sched_mail.h"
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_root(void *);
extern bool kova_frame_delta(kova_resource_group_t *, size_t, bool, bool);
extern kova_task_sched_sidecar_t *kova_slot_bind(kova_resource_group_t *, void **, uint16_t);
extern bool kova_slot_unbind(void **, uint64_t);
extern kova_resource_txn_t *kova_txn_new(kova_resource_group_t *, const kova_resource_request_t *);
extern void kova_txn_end(kova_resource_txn_t *);

// Key the binding by arena, never carrier TLS. Only the task owner uses a
// borrowed binding. Retirement removes it before the task can be recycled.
typedef struct binding {
    struct binding *next;
    unsigned committed;
    keel_sl_task_layout_t *view;
    keel_async_slab_t *arena;
    void *slot;
    kova_task_slot_t **live;
    kova_task_sched_sidecar_t *hot;
    kova_resource_group_t *owner;
    kova_resource_txn_t *task, *physical;
    size_t bytes;
    bool cached;
    size_t inline_bytes;
} binding_t;
// All committed depth changes and ledger publication share the registry
// gate. Snapshots never infer a phase from a live task or wait-list scan.
typedef struct {
    kova_park_stripe_t stripe[KOVA_PARK_STRIPES];
    uint64_t running, runnable;
} parking_t;
extern void kova_rg_lock(void);
extern void kova_rg_unlock(void);
extern void *kova_rg_parking(kova_resource_group_t *);
extern void kova_rg_put(uint64_t, uint64_t);
extern uint32_t kova_slot_index(kova_task_sched_sidecar_t *);
void *kova_parking_new(void) {
    parking_t *p = keel_task_aligned_alloc(sizeof(*p));
    if (p)
        memset(p, 0, sizeof(*p));
    return p;
}

enum { RUNNING = 1, RUNNABLE = 2, PARKED = 4, HELD = 8, REGISTERED = 16 };

static unsigned committed_state(keel_sl_task_layout_t *t) {
    unsigned state = atomic_load_explicit(&t->run.wait_linked, memory_order_acquire) ? REGISTERED : 0;
    if (kova_sl_task_get_wait_mode(t) == KOVA_WAIT_MODE_ATOMIC) {
        switch (kova_tc_phase(kova_sl_tc_load(t))) {
        case KOVA_TC_PARKED: return state | PARKED;
        case KOVA_TC_READY_HELD: return state | HELD;
        case KOVA_TC_SCHEDULED: return state | RUNNABLE;
        case KOVA_TC_RUNNING:
        case KOVA_TC_ARMING:
        case KOVA_TC_EARLY_NOTIFIED: return state | RUNNING;
        default: return state;
        }
    }
    switch (atomic_load_explicit(&t->run.state, memory_order_acquire)) {
    case 0: return state | PARKED;   // Legacy IDLE
    case 1: return state | RUNNABLE; // SCHEDULED
    case 2:
    case 3: return state | RUNNING;  // RUNNING or NOTIFIED
    default: return state;
    }
}

static int depth_delta(unsigned next, unsigned old, unsigned bit) {
    return !!(next & bit) - !!(old & bit);
}

static void publish_depth_locked(binding_t *b, unsigned next) {
    unsigned old = b->committed;
    if (old == next)
        return;
    unsigned index = kova_slot_index(b->hot) & (KOVA_PARK_STRIPES - 1);
    for (kova_resource_group_t *g = b->owner; g; g = g->parent) {
        parking_t *table = kova_rg_parking(g);
        kova_park_stripe_t *s = &table->stripe[index];
        s->registered += depth_delta(next, old, REGISTERED);
        s->parked += depth_delta(next, old, PARKED);
        s->ready_held += depth_delta(next, old, HELD);
        table->running += depth_delta(next, old, RUNNING);
        table->runnable += depth_delta(next, old, RUNNABLE);
    }
    b->committed = next;
}

void kova_rg_task_depths_locked(kova_resource_group_t *g, kova_resource_group_snapshot_t *out,
                                uint64_t *registered, uint64_t *held) {
    parking_t *table = kova_rg_parking(g);
    out->running = table->running;
    out->runnable = table->runnable;
    out->parked = 0;
    if (registered) *registered = 0;
    if (held) *held = 0;
    for (unsigned i = 0; i < KOVA_PARK_STRIPES; i++) {
        kova_park_stripe_t *s = &table->stripe[i];
        out->parked += s->parked;
        if (registered) *registered += s->registered;
        if (held) *held += s->ready_held;
    }
}
void kova_rg_task_depths(kova_resource_group_t *g, kova_resource_group_snapshot_t *out,
                         uint64_t *registered, uint64_t *held) {
    kova_rg_lock();
    kova_rg_task_depths_locked(g, out, registered, held);
    kova_rg_unlock();
}

static binding_t *bindings[256];
static keel_lightlock_t binding_lock = KEEL_LIGHTLOCK_INIT;
static _Atomic size_t bound;
static binding_t *binding_find(keel_async_slab_t *arena, bool take) {
    if (!atomic_load(&bound))
        return NULL;
    keel_lightlock_lock(&binding_lock);
    binding_t **link = &bindings[((uintptr_t)arena >> 6) & 255];
    while (*link && (*link)->arena != arena)
        link = &(*link)->next;
    binding_t *b = *link;
    if (b && take) {
        *link = b->next;
        atomic_fetch_sub(&bound, 1);
    }
    keel_lightlock_unlock(&binding_lock);
    return b;
}
// S1 brackets just the state/registration mutation (including a failed CAS)
// with these hooks. No callback or other resource operation inside the pair.
// A null cookie is the unmanaged fast path and needs no unlock.
void *kova_task_transition_begin(keel_task_ctx_t *ctx) {
    if (!ctx || !atomic_load(&bound))
        return NULL;
    kova_rg_lock();
    binding_t *b = binding_find(&ctx->arena, false);
    if (b && b->view)
        return b;
    kova_rg_unlock();
    return NULL;
}
void kova_task_transition_end(void *cookie) {
    binding_t *b = cookie;
    if (b) {
        publish_depth_locked(b, committed_state(b->view));
        kova_rg_unlock();
    }
}

// The allocator owns one token per block. Prepare before allocation (or
// on cache pop), admit before publication, evict on allocation failure.
// Cache pop must preserve the issuing group, block address and size.
enum { SPAWN_OVERLOADED = 1 };
extern bool kova_rg_matches_scheduler(kova_resource_group_t *, void *);
extern kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *);

static void block_cached(binding_t *b, bool cached) {
    kova_rg_lock();
    for (kova_resource_group_t *g = b->owner; g; g = g->parent)
        kova_rg_frames(g)->retained_cache += cached ? b->bytes : 0 - b->bytes;
    b->cached = cached;
    kova_rg_unlock();
}

void kova_task_block_evict(void **token) {
    binding_t *b = *token;
    if (!b)
        return;
    *token = NULL;
    if (b->cached)
        block_cached(b, false);
    kova_txn_end(b->task);
    kova_txn_end(b->physical);
    free(b);
}

int32_t kova_task_prepare(kova_resource_group_t *g, size_t bytes, void **token) {
    if (!g || !token)
        return SPAWN_OVERLOADED;
    binding_t *b = *token;
    if (b && (!b->cached || b->task || b->owner != g || b->bytes != bytes))
        return SPAWN_OVERLOADED;
    kova_resource_request_t r = {.amount = {[KOVA_RES_TASK_RECORD] = 1, [KOVA_RES_LIVE_TASK] = 1}};
    kova_resource_txn_t *task = kova_txn_new(g, &r);
    if (!task)
        return SPAWN_OVERLOADED;
    if (!b) {
        b = calloc(1, sizeof(*b));
        if (b && bytes)
            b->physical = kova_txn_new(g, &(kova_resource_request_t){.physical_bytes = bytes});
        if (!b || (bytes && !b->physical)) {
            kova_txn_end(task);
            free(b);
            return SPAWN_OVERLOADED;
        }
        b->owner = g;
        b->bytes = bytes;
        *token = b;
    }
    b->task = task;
    return 0;
}

static size_t task_bytes(keel_task_ctx_t *ctx) {
    // Standalone contexts have no scheduler allocation. For native tasks
    // the platform immediately follows the aligned task view.
    if (!ctx->sched_task_view) return 0;
    return KEEL_TASK_ALLOCATION((uintptr_t)ctx - (uintptr_t)ctx->sched_task_view);
}

int32_t kova_task_admit(keel_task_ctx_t *ctx, void **token) {
    binding_t *b = token ? *token : NULL;
    if (!ctx || !b || !b->task || ctx->arena.current || ctx->inline_frame_in_use ||
        binding_find(&ctx->arena, false) || task_bytes(ctx) != b->bytes ||
        (b->cached && b->view != ctx->sched_task_view))
        return SPAWN_OVERLOADED;
    keel_sl_task_layout_t *view = ctx->sched_task_view;
    if (view && view->sched && !kova_rg_matches_scheduler(b->owner, (void *)(uintptr_t)view->sched))
        return SPAWN_OVERLOADED;
    b->arena = &ctx->arena;
    b->view = view;
    // Scheduler slots keep their own generation, pins and pressure stripe.
    // A standalone context has no such slot and borrows the ledger slot.
    b->live = view ? (kova_task_slot_t **)((char *)ctx + KEEL_TASK_SLOT_OFFSET) : NULL;
    b->hot = kova_slot_bind(b->owner, &b->slot, 0);
    if (!b->hot)
        return SPAWN_OVERLOADED;
    if (view) {
        if (!*b->live) *b->live = b->slot;
        (*b->live)->hot.group = b->owner;
        view->sched_flags |= KOVA_SCHED_SIDECAR;
    }
    *token = NULL;
    if (b->cached)
        block_cached(b, false);
    else if (b->physical)
        kova_resource_commit(b->physical);
    kova_resource_commit(b->task);
    kova_rg_lock();
    if (b->view)
        publish_depth_locked(b, committed_state(b->view));
    keel_lightlock_lock(&binding_lock);
    binding_t **head = &bindings[((uintptr_t)b->arena >> 6) & 255];
    b->next = *head;
    *head = b;
    atomic_fetch_add(&bound, 1);
    keel_lightlock_unlock(&binding_lock);
    kova_rg_unlock();
    return 0;
}

static int32_t bind_group(keel_task_ctx_t *ctx, kova_resource_group_t *g) {
    void *token = NULL;
    int32_t rc = kova_task_prepare(g, task_bytes(ctx), &token);
    if (!rc)
        rc = kova_task_admit(ctx, &token);
    kova_task_block_evict(&token);
    return rc;
}
bool kova_rg_bind_current(uint64_t id, uint64_t gen) {
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    if (!ctx)
        return false;
    kova_resource_group_t *g = kova_rg_get(id, gen);
    if (!g)
        return false;
    bool ok = bind_group(ctx, g) == 0;
    kova_rg_put(id, gen);
    return ok;
}

// Observation must never trigger admission or revive a retiring group.
kova_resource_group_t *kova_bound_group(void) {
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    binding_t *b = ctx ? binding_find(&ctx->arena, false) : NULL;
    return b ? b->owner : NULL;
}

// A null owner is unmanaged only on success. Never turn failed admission
// into an unmetered allocation on a legacy lazy-binding path.
static int32_t task_owner(keel_task_ctx_t *ctx, kova_resource_group_t **out) {
    *out = NULL;
    if (!ctx)
        return 0;
    binding_t *b = binding_find(&ctx->arena, false);
    if (!b && ctx->sched_task_view) {
        keel_sl_task_layout_t *t = ctx->sched_task_view;
        kova_resource_group_t *g = kova_rg_root((void *)(uintptr_t)t->sched);
        if (g) {
            int32_t rc = bind_group(ctx, g);
            kova_rg_put(g->id, g->generation);
            if (rc)
                return rc;
            b = binding_find(&ctx->arena, false);
        }
    }
    *out = b ? b->owner : NULL;
    return 0;
}

int32_t kova_rg_current_checked(kova_resource_group_t **out) {
    return task_owner(keel_sl_current_ctx(), out);
}

static void retire_binding(binding_t *b) {
    kova_rg_lock();
    publish_depth_locked(b, 0);
    kova_rg_unlock();
    if (b->inline_bytes) {
        kova_frame_delta(b->owner, b->inline_bytes, false, true);
        b->inline_bytes = 0;
    }
    if (b->view) {
        b->view->sched_flags &= ~KOVA_SCHED_SIDECAR;
        if (*b->live == b->slot) *b->live = NULL;
        else (*b->live)->hot.group = NULL;
    }
    if (!kova_slot_unbind(&b->slot, b->hot->slot_generation))
        keel_rt_fatal_trap("busy resource slot");
    kova_txn_end(b->task);
    b->task = NULL;
}

// At final task retirement, hand the physical ticket back to the slab
// cache before destroying the arena. A failed cache push must evict it.
bool kova_task_block_cache(keel_task_ctx_t *ctx, void **token) {
    if (!ctx || !ctx->sched_task_view || !token || *token)
        return false;
    binding_t *b = binding_find(&ctx->arena, true);
    if (!b)
        return false;
    retire_binding(b);
    block_cached(b, true);
    *token = b;
    return true;
}

void kova_arena_retire(keel_async_slab_t *arena) {
    binding_t *b = binding_find(arena, true);
    if (!b)
        return;
    bool has_sched_slot = b->view && b->view->sched && b->live && *b->live && *b->live != b->slot;
    retire_binding(b);
    void *token = b;
    if (has_sched_slot && b->view->slab == (uint64_t)(uintptr_t)arena) {
        // Production completion paths destroy the arena before calling
        // kova_sl_task_release. Stash the physical ticket in the slab/cache_token
        // union so retained_cache stays aligned with slab residency.
        block_cached(b, true);
        b->view->slab = (uint64_t)(uintptr_t)b;
        return;
    }
    kova_task_block_evict(&token);
}

void *kova_heap_frame_alloc(kova_resource_group_t *g, size_t bytes, kova_resource_txn_t **out) {
    if (!out || bytes > SIZE_MAX - 15)
        return NULL;
    size_t n = ((bytes ? bytes : 1) + 15) & ~(size_t)15;
    kova_resource_request_t r = {.amount = {[KOVA_RES_FRAME_BYTES] = n, [KOVA_RES_HEAP_FALLBACK] = n},
                                 .physical_bytes = n};
    kova_resource_txn_t *t = kova_txn_new(g, &r);
    if (!t)
        return NULL;
    void *ptr = malloc(n);
    if (!ptr) {
        kova_txn_end(t);
        return NULL;
    }
    kova_resource_commit(t);
    *out = t;
    return ptr;
}
void kova_heap_frame_free(void *ptr, kova_resource_txn_t *t) {
    free(ptr);
    kova_txn_end(t);
}

// Native task frames may be allocated off-carrier. Resolve the supplied
// context, and return the heap ticket to the caller for non-LIFO destruction.
// Inline and slab frames already have an owner in the binding or chunk.
void *kova_task_frame_alloc_checked(keel_task_ctx_t *ctx, size_t bytes, uint32_t flags,
                                    kova_resource_txn_t **heap) {
    if (heap)
        *heap = NULL;
    kova_resource_group_t *g;
    if (bytes > SIZE_MAX - 15 || task_owner(ctx, &g))
        return NULL;
    if (!g)
        return keel_task_frame_alloc(ctx, bytes, &flags);
    if (flags & KEEL_CORO_HDR_HEAP_FALLBACK)
        return kova_heap_frame_alloc(g, bytes, heap);

    size_t minimum = bytes ? bytes : 1;
    void *slot = keel_task_ctx_inline_frame(ctx);
    if (slot && !ctx->inline_frame_in_use && minimum <= KEEL_TASK_INLINE_FRAME_BYTES &&
        (uintptr_t)slot % KOVA_MALLOC_ALIGNMENT == 0) {
        size_t n = (minimum + 15) & ~(size_t)15;
        if (!kova_frame_delta(g, n, true, true))
            return NULL;
        void *frame = keel_task_frame_alloc(ctx, bytes, &flags);
        if (frame == slot)
            binding_find(&ctx->arena, false)->inline_bytes = n;
        else
            kova_frame_delta(g, n, false, true);
        return frame;
    }

    if (slot)
        kova_sl_inline_frame_record(false, false);
    if (!ctx->arena.current && !ctx->arena.limit)
        ctx->arena.limit = KEEL_ASYNC_FRAME_LIMIT;
    return kova_owned_slab_alloc(&ctx->arena, bytes, (struct kova_resource_owner *)g);
}

void kova_task_frame_free_checked(keel_task_ctx_t *ctx, void *frame, size_t bytes, uint32_t flags,
                                  kova_resource_txn_t *heap) {
    if (!frame)
        return;
    // Preserve the native cleanup unwind before releasing the charge.
    bool inlined = ctx && frame == keel_task_ctx_inline_frame(ctx);
    // Managed heap and slab frames bypass keel_task_frame_alloc. Returning
    // them through its counters would debit the default owner twice.
    if (!inlined && ctx && (heap || binding_find(&ctx->arena, false))) {
        bool cancel = (flags & KEEL_CORO_HDR_CANCELLING) != 0;
        keel_task_ctx_unwind_frame_cleanups(ctx, frame, bytes,
            cancel ? KEEL_CLEANUP_CANCEL : KEEL_CLEANUP_NORMAL, !cancel);
        if (heap) kova_heap_frame_free(frame, heap);
        else keel_async_slab_free(&ctx->arena, frame, bytes);
        return;
    }
    keel_task_frame_free(ctx, frame, bytes, flags);
    if (inlined) {
        binding_t *b = binding_find(&ctx->arena, false);
        if (b && b->inline_bytes) {
            kova_frame_delta(b->owner, b->inline_bytes, false, true);
            b->inline_bytes = 0;
        }
    }
    kova_txn_end(heap);
}

extern keel_async_slab_t *kova_sl_current_slab(void);

/* Native training adapter. Install only at quiescence. A sink must not
 * allocate, suspend or re-enter the runtime. Site IDs are compact catalog
 * indices; UINT32_MAX is the unknown owner, never a per-function sample.
 * Roles 1/6/7 are B2 init/resume/destroy, 8 allocation, 9 error. */
typedef void (*pgo_slow_sink_t)(uint32_t, uint32_t, uint32_t, uint64_t);
static _Atomic(pgo_slow_sink_t) pgo_sink;
static int64_t pgo_local;

void kova_pgo_slow_install(pgo_slow_sink_t sink) {
    if (sink && !pgo_local) pgo_local = keel_task_local_create();
    atomic_store_explicit(&pgo_sink, sink, memory_order_release);
}

/* Task-local values are immutable and inherited. Include the logical owner
 * so a spawned child cannot charge events to its parent's active scope.
 * Encode in 7-bit groups to stay within the inline UTF-8 representation. */
static uint64_t pgo_owner(void) {
    /* The slot travels with either a stackless task or a bound carrier
     * record. Its address differs even when a child inherits the value. */
    return (uint64_t)(uintptr_t)keel_task_local_current();
}

void kova_pgo_slow_event(uint32_t field, uint64_t amount) {
    pgo_slow_sink_t sink = atomic_load_explicit(&pgo_sink, memory_order_acquire);
    if (!sink) return;
    keel_str_t s;
    uint32_t site = UINT32_MAX, role = 0;
    if (keel_task_local_get(pgo_local, (int64_t)(intptr_t)&s) && keel_str_len(s) == 16) {
        const uint8_t* bytes = keel_str_data(&s);
        uint64_t owner = 0;
        for (unsigned i = 0; i < 10; ++i) owner |= (uint64_t)bytes[i] << (7 * i);
        if (owner == pgo_owner()) {
            role = bytes[15];
            if ((role == 8 && (field == 0 || field == 1 || field == 5 || field == 11)) ||
                (role == 9 && (field == 2 || field == 6)) ||
                ((role == 1 || role == 6 || role == 7) && (field == 3 || field == 4 || field == 7))) {
                site = 0;
                for (unsigned i = 0; i < 5; ++i) site |= (uint32_t)bytes[10 + i] << (7 * i);
            }
        }
    }
    sink(site, site == UINT32_MAX ? 0 : role, field, amount);
}

int64_t kova_pgo_site_enter(uint32_t site, uint32_t role) {
    if (!atomic_load_explicit(&pgo_sink, memory_order_acquire)) return 0;
    const uint64_t owner = pgo_owner();
    uint8_t bytes[16];
    for (unsigned i = 0; i < 10; ++i) bytes[i] = (owner >> (7 * i)) & 127;
    for (unsigned i = 0; i < 5; ++i) bytes[10 + i] = (site >> (7 * i)) & 127;
    bytes[15] = role <= 9 ? (uint8_t)role : 0;
    keel_str_t value;
    keel_str_value_copy(&value, bytes, sizeof(bytes), 0);
    const int64_t token = keel_task_local_push(pgo_local, (int64_t)(intptr_t)&value);
    if (role == 9) kova_pgo_slow_event(6, 1);
    if (role == 1) kova_pgo_slow_event(7, 1);
    return token;
}

void kova_pgo_site_leave(int64_t token) {
    if (token) keel_task_local_pop(token);
}

/* Read the process setting once. No scheduler locks or extra frame fields.
 * The active leaf may belong to a nested child, so emit its header and
 * suspension point separately from the LLVM handle that is being stepped.
 * One stdio call keeps each record intact across concurrent carriers. */
static inline bool frame_trace_enabled(void) {
    static _Atomic int enabled;
    int state = atomic_load_explicit(&enabled, memory_order_relaxed);
    if (!state) {
        const char* value = getenv("KOVA_FRAME_TRACE");
        state = value && value[0] == '1' && value[1] == '\0' ? 1 : -1;
        atomic_store_explicit(&enabled, state, memory_order_relaxed);
    }
    return state > 0;
}

static void frame_trace(const char* event, const void* handle) {
    int saved = errno;
    keel_async_frame_hdr_t** slot = keel_async_frame_slot();
    const keel_async_frame_hdr_t* leaf = slot ? *slot : NULL;
    fprintf(stderr, "kova-frame event=%s handle=0x%" PRIxPTR " header=0x%" PRIxPTR
            " pc=%" PRIu32 " tid=%" PRIu64 "\n", event, (uintptr_t)handle, (uintptr_t)leaf,
            leaf ? leaf->suspend_point : 0, kova_pal_debug_thread_id());
    errno = saved;
}
#endif

#if defined(__wasm__)
/* Shared arena code also builds for wasm, which has no native sink. */
void kova_pgo_slow_event(uint32_t field, uint64_t amount) {
    (void)field;
    (void)amount;
}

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
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (ctx) {
        frame = kova_task_frame_alloc_checked(ctx, bytes, 0, NULL);
    } else {
        keel_async_slab_t* slab = kova_sl_current_slab();
        if (slab) frame = keel_async_slab_alloc(slab, bytes);
        else frame = malloc(minimum);
    }
#else
    frame = malloc(minimum);
#endif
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
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (ctx) {
        kova_task_frame_free_checked(ctx, ptr, bytes, 0, NULL);
        return;
    }
    keel_async_slab_t* slab = kova_sl_current_slab();
    if (slab) {
        keel_async_slab_free(slab, ptr, bytes);
        return;
    }
#endif
    free(ptr);
}

#if defined(__wasm__)
KEEL_WASM_ABI void* keel_task_frame_alloc(keel_task_ctx_t* ctx, size_t bytes, uint32_t* out_flags) {
    const bool want_heap = !ctx || (out_flags && (*out_flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0);
    if (want_heap) {
        if (out_flags) *out_flags |= KEEL_CORO_HDR_HEAP_FALLBACK;
        return malloc(bytes ? bytes : 1);
    }
    if (out_flags) *out_flags &= ~KEEL_CORO_HDR_HEAP_FALLBACK;
    if (ctx->arena.limit == 0 && ctx->arena.current == NULL) {
        ctx->arena.limit = KEEL_ASYNC_FRAME_LIMIT;
    }
    return keel_async_slab_alloc(&ctx->arena, bytes);
}

KEEL_WASM_ABI void keel_task_frame_free(keel_task_ctx_t* ctx, void* frame, size_t bytes, uint32_t flags) {
    if (!frame) return;
    if (!ctx || (flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0) {
        free(frame);
        return;
    }
    keel_async_slab_free(&ctx->arena, frame, bytes);
}

KEEL_WASM_ABI void keel_coro_frame_link(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* frame,
                                        keel_coro_resume_fn_t resume_fn, keel_coro_destroy_fn_t destroy_fn,
                                        const char* fn_name, uint32_t frame_size, uint32_t flags) {
    if (!frame) return;
    frame->resume_fn = resume_fn;
    frame->destroy_fn = destroy_fn;
    frame->async_hdr.parent = ctx ? ctx->frame_head : NULL;
    frame->async_hdr.fn_name = fn_name ? fn_name : "?";
    frame->async_hdr.suspend_point = 0;
    frame->async_hdr.frame_size = frame_size;
    frame->state = 0;
    frame->flags = flags;
    if (ctx) {
        ctx->active_frame = frame;
        ctx->frame_head = &frame->async_hdr;
    }
}

static inline keel_coro_frame_hdr_t* wasm_frame_parent(const keel_coro_frame_hdr_t* f) {
    keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
    return parent_hdr
        ? (keel_coro_frame_hdr_t*)((char*)parent_hdr - offsetof(keel_coro_frame_hdr_t, async_hdr))
        : NULL;
}

KEEL_WASM_ABI int32_t keel_sl_trampoline_run(keel_task_ctx_t* ctx) {
    if (!ctx) return KEEL_POLL_READY;
    while (ctx->active_frame != NULL) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        ctx->frame_head = &f->async_hdr;
        const bool cancelling = (f->flags & KEEL_CORO_HDR_CANCELLING) != 0u;
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = wasm_frame_parent(f);

        if (cancelling) {
            int32_t dst = f->destroy_fn ? f->destroy_fn(f, ctx) : KEEL_POLL_READY;
            if (dst == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (dst == KEEL_POLL_TAILCALL) continue;
        } else {
            int32_t st = f->resume_fn ? f->resume_fn(f, ctx) : KEEL_POLL_READY;
            if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (st == KEEL_POLL_TAILCALL) continue;
            parent_hdr = f->async_hdr.parent;
            parent = wasm_frame_parent(f);
            if (f->destroy_fn) {
                int32_t dst = f->destroy_fn(f, ctx);
                if (dst == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
                if (dst == KEEL_POLL_TAILCALL) continue;
            }
        }
        ctx->active_frame = parent;
        ctx->frame_head = parent_hdr;
    }
    return KEEL_POLL_READY;
}

KEEL_WASM_ABI int32_t keel_sl_trampoline_cancel(keel_task_ctx_t* ctx) {
    if (!ctx) return KEEL_POLL_READY;
    while (ctx->active_frame != NULL) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        ctx->frame_head = &f->async_hdr;
        f->flags |= KEEL_CORO_HDR_CANCELLING;
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = parent_hdr
            ? (keel_coro_frame_hdr_t*)((char*)parent_hdr - offsetof(keel_coro_frame_hdr_t, async_hdr))
            : NULL;
        int32_t st = f->destroy_fn ? f->destroy_fn(f, ctx) : KEEL_POLL_READY;
        if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
        if (st == KEEL_POLL_TAILCALL) continue;
        ctx->active_frame = parent;
        ctx->frame_head = parent_hdr;
    }
    return KEEL_POLL_READY;
}
#endif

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
#if !defined(__wasm__)
    const bool trace = frame_trace_enabled();
    if (trace) frame_trace("enter", handle);
#endif
    resume(handle);
    const int32_t pending = words[0] != NULL;
#if !defined(__wasm__)
    if (trace) frame_trace(pending ? "pending" : "complete", handle);
#endif
    return pending;
}

KEEL_WASM_ABI void keel_sl_coro_destroy(void* handle) {
    if (!handle) return;
    void** words = (void**)handle;
    keel_sl_destroy_fn_t destroy = (keel_sl_destroy_fn_t)words[1];
    if (!destroy) return;
#if !defined(__wasm__)
    if (words[0]) kova_sl_check_pending_destroy();
    if (frame_trace_enabled()) frame_trace("destroy", handle);
#endif
    destroy(handle);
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
