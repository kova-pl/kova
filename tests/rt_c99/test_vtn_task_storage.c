#include "rt_alloc_alignment.h"
#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

/* ABI & hot/cold layout static assertions. */
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "KOVA_T_BYTES == 256");
_Static_assert(offsetof(keel_sl_task_layout_t, deadline) == 136, "deadline @ +136");
_Static_assert(offsetof(keel_sl_task_layout_t, run.next_ready) == 160, "next_ready @ +160");
_Static_assert(offsetof(keel_sl_task_layout_t, sched_deadline_ns) == 232, "sched_deadline_ns @ +232");
_Static_assert(offsetof(keel_sl_task_layout_t, mail_next) == 248, "mail_next @ +248");
_Static_assert(offsetof(keel_task_ctx_t, active_frame) == 0, "ctx.active_frame @ +0");
_Static_assert(offsetof(keel_task_ctx_t, frame_head) == 8, "ctx.frame_head @ +8");
_Static_assert(offsetof(keel_task_ctx_t, arena) == 16, "ctx.arena @ +16");
_Static_assert(offsetof(keel_task_ctx_t, sched_task_view) == 48, "ctx.sched_task_view @ +48");
_Static_assert(offsetof(keel_task_ctx_t, pin_worker_tls) == 56, "ctx.pin_worker_tls @ +56");
_Static_assert(offsetof(keel_task_ctx_t, ctx_frame) == 64, "ctx.ctx_frame @ +64");
_Static_assert(offsetof(keel_task_ctx_t, cold) == 120, "ctx.cold @ +120");
_Static_assert(offsetof(keel_task_ctx_t, envelope) == 128, "ctx.envelope @ +128");
_Static_assert(sizeof(keel_task_ctx_t) == 512, "keel_task_ctx_t padded to 64B envelope alignment");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) + sizeof(keel_carrier_wait_node_t) == 480, "TaskLocalCtx payload == 480B");
_Static_assert(KEEL_TASK_INLINE_FRAME_BYTES == 192u, "inline frame == 192B");
_Static_assert(KEEL_TASK_SLAB_CACHE_CAP == 256u, "slab cache cap == 256");
_Static_assert(KEEL_TASK_SLAB_SPILL_CAP == 1024u, "slab spill cap == 1024");

typedef struct {
    keel_coro_frame_hdr_t hdr;
    uint64_t tag;
} small_frame_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    uint8_t payload[192 - sizeof(keel_coro_frame_hdr_t)];
} exact_192_frame_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    uint8_t payload[256];
} spill_frame_t;

_Static_assert(sizeof(exact_192_frame_t) == 192, "exact 192B frame");
_Static_assert(sizeof(spill_frame_t) > 192, "spill frame exceeds 192B");

typedef struct {
    _Atomic uint64_t done;
    _Atomic uint64_t inline_ok;
    _Atomic uint64_t spill_ok;
    _Atomic uint64_t cold_null_ok;
    uint32_t mode;
    uint32_t id;
} task_arg_t;

static int32_t dummy_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t dummy_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* inline_probe_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    task_arg_t* a = (task_arg_t*)raw;
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(ctx->inline_frame_enabled == 1u);
    void* inline_ptr = keel_task_ctx_inline_frame(ctx);
    CHECK(inline_ptr != NULL);
    CHECK(((uintptr_t)inline_ptr & (KOVA_MALLOC_ALIGNMENT - 1u)) == 0u);
    atomic_fetch_add_explicit(&a->cold_null_ok, 1u, memory_order_relaxed);

    if (a->mode == 0u) {
        /* 1. Exact 192B inline frame: zero arena chunks allocated! */
        uint32_t flags = 0;
        void* p1 = keel_task_frame_alloc(ctx, 192u, &flags);
        CHECK(p1 == inline_ptr);
        CHECK((flags & KEEL_CORO_HDR_HEAP_FALLBACK) == 0u);
        CHECK(ctx->arena.current == NULL && ctx->arena.live == 0u);
        CHECK(ctx->inline_frame_in_use == 1u);

        /* 2. Concurrent second small frame while inline slot is occupied spills to arena. */
        uint32_t flags2 = 0;
        void* p2 = keel_task_frame_alloc(ctx, 64u, &flags2);
        CHECK(p2 != NULL && p2 != inline_ptr);
        CHECK(ctx->arena.current != NULL && ctx->arena.live > 0u);
        keel_task_frame_free(ctx, p2, 64u, flags2);

        /* 3. Freeing inline slot returns it and allows exact pointer reuse. */
        keel_task_frame_free(ctx, p1, 192u, flags);
        CHECK(ctx->inline_frame_in_use == 0u);

        uint32_t flags3 = 0;
        void* p3 = keel_task_frame_alloc(ctx, sizeof(small_frame_t), &flags3);
        CHECK(p3 == inline_ptr);
        CHECK(ctx->arena.current != NULL && ctx->arena.current->used == 0u);
        small_frame_t* sf = (small_frame_t*)p3;
        sf->tag = 0xCAFEBABE00000000ULL | a->id;
        atomic_fetch_add_explicit(&a->inline_ok, 1u, memory_order_relaxed);
        keel_coro_frame_link(ctx, &sf->hdr, dummy_resume, dummy_destroy, "inline_probe",
                             (uint32_t)sizeof(*sf), flags3);
        return &sf->hdr;
    }

    if (a->mode == 1u) {
        /* Oversized > 192B frame spills cleanly to bump arena. */
        uint32_t flags = 0;
        void* p = keel_task_frame_alloc(ctx, sizeof(spill_frame_t), &flags);
        CHECK(p != NULL && p != inline_ptr);
        CHECK(ctx->inline_frame_in_use == 0u);
        CHECK(ctx->arena.current != NULL && ctx->arena.live >= sizeof(spill_frame_t));
        spill_frame_t* sf = (spill_frame_t*)p;
        atomic_fetch_add_explicit(&a->spill_ok, 1u, memory_order_relaxed);
        keel_coro_frame_link(ctx, &sf->hdr, dummy_resume, dummy_destroy, "spill_probe",
                             (uint32_t)sizeof(*sf), flags);
        return &sf->hdr;
    }

    if (a->mode == 2u) {
        /* High-churn inline fast path: strictly 0 arena allocations! */
        uint32_t flags = 0;
        small_frame_t* sf = (small_frame_t*)keel_task_frame_alloc(ctx, sizeof(*sf), &flags);
        CHECK(sf == (small_frame_t*)inline_ptr);
        CHECK(ctx->arena.current == NULL && ctx->arena.live == 0u);
        sf->tag = a->id;
        atomic_fetch_add_explicit(&a->inline_ok, 1u, memory_order_relaxed);
        keel_coro_frame_link(ctx, &sf->hdr, dummy_resume, dummy_destroy, "churn_inline",
                             (uint32_t)sizeof(*sf), flags);
        return &sf->hdr;
    }

    /* Mode 3: trigger lazy single_wait (independent of cold) and lazy cold allocation
     * (task_cancel / shield / isolation / causal) and verify teardown frees both cleanly. */
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(keel_task_ctx_single_wait_peek(ctx) == NULL);
    sl_waitop_frame_t* sw = keel_task_ctx_single_wait_ensure(ctx);
    CHECK(sw != NULL && sw == ctx->single_wait && keel_task_ctx_cold_ro(ctx) == NULL);
    keel_cancel_state_t* tc = keel_task_ctx_task_cancel(ctx);
    keel_cancel_state_t* sc = keel_task_ctx_shield_cancel(ctx);
    keel_isolation_state_t* iso = keel_task_ctx_isolation(ctx);
    keel_task_causal_slot_t* causal = keel_task_ctx_causal(ctx);
    CHECK(tc != NULL && sc != NULL && sc->shielded && iso != NULL && causal != NULL);
    atomic_fetch_add_explicit(&a->done, 1u, memory_order_relaxed);
    return NULL;
}

static int32_t complete_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static void test_inline_spill_and_cold_split(void) {
    kova_sl_slab_stats_reset();
    keel_sl_sched_t* s = keel_sl_sched_create(2, 0);
    CHECK(s != NULL);

    task_arg_t a0 = {.mode = 0, .id = 1};
    task_arg_t a1 = {.mode = 1, .id = 2};
    task_arg_t a3 = {.mode = 3, .id = 3};
    CHECK(keel_sl_sched_spawn_frame(s, inline_probe_init, &a0, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(s, inline_probe_init, &a1, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(s, inline_probe_init, &a3, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(s, 0) == 1);
    keel_sl_sched_destroy(s);

    CHECK(atomic_load(&a0.inline_ok) == 1u);
    CHECK(atomic_load(&a0.cold_null_ok) == 1u);
    CHECK(atomic_load(&a1.spill_ok) == 1u);
    CHECK(atomic_load(&a1.cold_null_ok) == 1u);
    CHECK(atomic_load(&a3.done) == 1u);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.inline_frame_hits == 2u);
    CHECK(st.inline_frame_misses == 2u); /* 1 occupied-slot spill + 1 >192B spill */
    CHECK(st.inline_frame_frees == 2u);
    CHECK(st.cold_allocs == 1u);
    CHECK(st.cold_frees == 1u);
    CHECK(st.wait_frame_allocs == 1u);
    CHECK(st.wait_frame_frees == 1u);
    CHECK(st.sizeof_task_cold < 1600u);
    CHECK(st.task_slab_drain_frees > 0u);
    CHECK(keel_sl_global_stats().active == 0);
    CHECK(keel_sl_global_stats().frame_bytes_live == 0);
    printf("PASS inline_spill_and_cold_split (ctx=%zu cold=%zu platform=%zu task_alloc=%zu)\n",
           st.sizeof_task_ctx, st.sizeof_task_cold, st.sizeof_task_platform, st.task_alloc_bytes);
}

typedef struct {
    keel_sl_sched_t* sched;
    task_arg_t* shared;
    uint32_t count;
} producer_arg_t;

static void* producer_thread(void* raw) {
    producer_arg_t* p = (producer_arg_t*)raw;
    for (uint32_t i = 0; i < p->count; ++i) {
        while (keel_sl_sched_spawn_frame(p->sched, inline_probe_init, p->shared, NULL) != 0) {
            sched_yield();
        }
    }
    return NULL;
}

static void test_200k_churn_slab_reuse(void) {
    kova_sl_slab_stats_reset();
    const uint32_t total = 200000u;
    const uint32_t producers = 4u;
    const uint32_t per_producer = total / producers;

    keel_sl_sched_t* s = keel_sl_sched_create(4, 0);
    CHECK(s != NULL);
    task_arg_t shared = {.mode = 2, .id = 7};
    pthread_t th[4];
    producer_arg_t args[4];
    for (uint32_t i = 0; i < producers; ++i) {
        args[i] = (producer_arg_t){.sched = s, .shared = &shared, .count = per_producer};
        CHECK(pthread_create(&th[i], NULL, producer_thread, &args[i]) == 0);
    }
    for (uint32_t i = 0; i < producers; ++i) {
        CHECK(pthread_join(th[i], NULL) == 0);
    }
    CHECK(keel_sl_sched_wait_idle(s, 0) == 1);
    keel_sl_sched_destroy(s);

    CHECK(atomic_load(&shared.inline_ok) == total);
    CHECK(atomic_load(&shared.cold_null_ok) == total);
    CHECK(keel_sl_global_stats().active == 0);
    CHECK(keel_sl_global_stats().frame_bytes_live == 0);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.inline_frame_hits == total);
    CHECK(st.inline_frame_misses == 0u);
    CHECK(st.inline_frame_frees == total);
    CHECK(st.cold_allocs == 0u);
    CHECK(st.cold_frees == 0u);
    CHECK(st.task_slab_hits + st.task_slab_misses == total);
    CHECK(st.task_slab_hits > (total * 9u) / 10u);
    CHECK(st.task_slab_drain_frees + st.task_slab_overflow_frees == st.task_slab_misses);
    printf("PASS 200k_churn_slab_reuse: hits=%" PRIu64 " misses=%" PRIu64
           " local_frees=%" PRIu64 " remote_frees=%" PRIu64
           " spill_pushes=%" PRIu64 " spill_pops=%" PRIu64
           " overflow_frees=%" PRIu64 " drain_frees=%" PRIu64
           " inline_hits=%" PRIu64 " cold_allocs=%" PRIu64 "\n",
           st.task_slab_hits, st.task_slab_misses,
           st.task_slab_local_frees, st.task_slab_remote_frees,
           st.task_slab_spill_pushes, st.task_slab_spill_pops,
           st.task_slab_overflow_frees, st.task_slab_drain_frees,
           st.inline_frame_hits, st.cold_allocs);
}

static void test_direct_task_alloc_and_remote_free(void) {
    /* Unpooled direct allocation compatibility (same contract as test_vtn_abi). */
    void* raw = kova_sl_task_alloc(256u);
    CHECK(raw != NULL);
    CHECK(((uintptr_t)raw % KEEL_TASK_ENVELOPE_BYTES) == 0u);
    kova_sl_task_free(raw);

    /* Ensure non-scheduled task ctx_create keeps bump-slab contiguous layout. */
    keel_task_ctx_t* ctx = keel_task_ctx_create(64u * 1024u);
    CHECK(ctx != NULL);
    CHECK(ctx->inline_frame_enabled == 0u && keel_task_ctx_inline_frame(ctx) == NULL);
    uint32_t f1 = 0, f2 = 0;
    void* p1 = keel_task_frame_alloc(ctx, 100u, &f1);
    void* p2 = keel_task_frame_alloc(ctx, 100u, &f2);
    CHECK(p1 != NULL && p2 != NULL);
    CHECK((uintptr_t)p2 == (uintptr_t)p1 + 112u);
    keel_task_frame_free(ctx, p2, 100u, f2);
    keel_task_frame_free(ctx, p1, 100u, f1);
    keel_task_ctx_free(ctx);

    /* Local scheduler inline frame + slab reuse + clean drain. */
    kova_sl_slab_stats_reset();
    keel_sl_sched_t* local = keel_sl_sched_create_local(0);
    CHECK(local != NULL);
    task_arg_t a = {.mode = 2, .id = 99};
    for (uint32_t i = 0; i < 1000u; ++i) {
        CHECK(keel_sl_sched_spawn_frame(local, inline_probe_init, &a, NULL) == 0);
    }
    CHECK(keel_sl_sched_wait_idle(local, 0) == 1);
    /* Wave 2 on local scheduler verifies local slab + spill reuse. */
    for (uint32_t i = 0; i < 1000u; ++i) {
        CHECK(keel_sl_sched_spawn_frame(local, inline_probe_init, &a, NULL) == 0);
    }
    CHECK(keel_sl_sched_wait_idle(local, 0) == 1);
    keel_sl_sched_destroy(local);
    CHECK(atomic_load(&a.inline_ok) == 2000u);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.inline_frame_hits == 2000u);
    CHECK(st.inline_frame_misses == 0u);
    CHECK(st.cold_allocs == 0u);
    CHECK(st.task_slab_hits == 1000u);
    CHECK(st.task_slab_misses == 1000u);
    CHECK(st.task_slab_drain_frees + st.task_slab_overflow_frees == st.task_slab_misses);
    (void)complete_resume;
    printf("PASS direct_task_alloc_and_local_slab (hits=%" PRIu64 " misses=%" PRIu64
           " drained=%" PRIu64 " overflow=%" PRIu64 ")\n",
           st.task_slab_hits, st.task_slab_misses,
           st.task_slab_drain_frees, st.task_slab_overflow_frees);
}

typedef struct {
    void* sched;
    void* tasks[512];
} remote_free_arg_t;

static void* remote_free_thread(void* raw) {
    remote_free_arg_t* a = (remote_free_arg_t*)raw;
    /* Owner thread (local scheduler owner) allocated all 512 tasks; freeing
     * them here exercises the bounded 256-slot remote-return stack AND the
     * overflow path into the 1024-slot global spill! */
    for (size_t i = 0; i < 512u; ++i) {
        kova_sl_task_free(a->tasks[i]);
    }
    return NULL;
}

extern void* kova_sl_sched_raw_ptr(uintptr_t handle);

static void test_bounded_remote_free_and_reclaim(void) {
    kova_sl_slab_stats_reset();
    keel_sl_sched_t* local = keel_sl_sched_create_local(0);
    CHECK(local != NULL);
    void* raw_sched = kova_sl_sched_raw_ptr((uintptr_t)local);
    CHECK(raw_sched != NULL);

    remote_free_arg_t arg = {.sched = raw_sched};
    for (size_t i = 0; i < 512u; ++i) {
        arg.tasks[i] = kova_sl_task_alloc_for_sched(raw_sched, 256u);
        CHECK(arg.tasks[i] != NULL);
    }
    pthread_t th;
    CHECK(pthread_create(&th, NULL, remote_free_thread, &arg) == 0);
    CHECK(pthread_join(th, NULL) == 0);

    /* Reallocate on owner thread: drains up to 256 from remote_head + rest from spill. */
    for (size_t i = 0; i < 512u; ++i) {
        arg.tasks[i] = kova_sl_task_alloc_for_sched(raw_sched, 256u);
        CHECK(arg.tasks[i] != NULL);
    }
    for (size_t i = 0; i < 512u; ++i) {
        kova_sl_task_free(arg.tasks[i]);
    }
    keel_sl_sched_destroy(local);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.task_slab_remote_frees == KEEL_TASK_SLAB_CACHE_CAP);
    CHECK(st.task_slab_spill_pushes >= 256u);
    CHECK(st.task_slab_hits == 512u);
    CHECK(st.task_slab_misses == 512u);
    CHECK(st.task_slab_drain_frees + st.task_slab_overflow_frees == st.task_slab_misses);
    printf("PASS bounded_remote_free_and_reclaim (remote_frees=%" PRIu64
           " spill_pushes=%" PRIu64 " hits=%" PRIu64 " misses=%" PRIu64
           " drained=%" PRIu64 " overflow=%" PRIu64 ")\n",
           st.task_slab_remote_frees, st.task_slab_spill_pushes,
           st.task_slab_hits, st.task_slab_misses,
           st.task_slab_drain_frees, st.task_slab_overflow_frees);
}

static void test_cancel_before_cold_alloc(void) {
    kova_sl_slab_stats_reset();
    keel_task_ctx_t* ctx = keel_task_ctx_create(64u * 1024u);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(keel_task_is_canceled() == false);

    /* Cancel BEFORE cold storage is allocated. */
    keel_task_cancel_current();
    CHECK(keel_task_is_canceled() == true);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);

    /* Subsequent io_cancel materialization MUST return an already-canceled token. */
    keel_cancel_state_t* tok = keel_task_io_cancel();
    CHECK(tok != NULL);
    CHECK(keel_task_ctx_cold_ro(ctx) != NULL);
    CHECK(keel_cancel_is_canceled(tok) == true);

    /* Repeated cancel after cold alloc stays idempotent and keeps token canceled. */
    keel_task_cancel_current();
    CHECK(keel_cancel_is_canceled(tok) == true);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 1u && st.cold_frees == 1u);
    printf("PASS cancel_before_cold_alloc\n");
}

typedef struct {
    keel_task_ctx_t* ctx;
    _Atomic int go;
    _Atomic uint32_t role_done;
} cold_race_t;

static void* race_canceler_fn(void* raw) {
    cold_race_t* r = (cold_race_t*)raw;
    while (!atomic_load_explicit(&r->go, memory_order_acquire)) {}
    keel_task_ctx_notify_canceled(r->ctx);
    atomic_fetch_add_explicit(&r->role_done, 1u, memory_order_release);
    return NULL;
}

static void* race_cold_init_fn(void* raw) {
    cold_race_t* r = (cold_race_t*)raw;
    while (!atomic_load_explicit(&r->go, memory_order_acquire)) {}
    keel_cancel_state_t* tok = keel_task_ctx_task_cancel(r->ctx);
    CHECK(tok != NULL);
    atomic_fetch_add_explicit(&r->role_done, 1u, memory_order_release);
    return NULL;
}

static void test_concurrent_cancel_vs_cold_alloc(void) {
    kova_sl_slab_stats_reset();
    const uint32_t iters = 2000u;
    for (uint32_t i = 0; i < iters; ++i) {
        keel_task_ctx_t* ctx = keel_task_ctx_create(4096u);
        CHECK(ctx != NULL);
        cold_race_t r = {.ctx = ctx};
        pthread_t tc[2], ti[2];
        CHECK(pthread_create(&tc[0], NULL, race_canceler_fn, &r) == 0);
        CHECK(pthread_create(&tc[1], NULL, race_canceler_fn, &r) == 0);
        CHECK(pthread_create(&ti[0], NULL, race_cold_init_fn, &r) == 0);
        CHECK(pthread_create(&ti[1], NULL, race_cold_init_fn, &r) == 0);
        atomic_store_explicit(&r.go, 1, memory_order_release);
        CHECK(pthread_join(tc[0], NULL) == 0);
        CHECK(pthread_join(tc[1], NULL) == 0);
        CHECK(pthread_join(ti[0], NULL) == 0);
        CHECK(pthread_join(ti[1], NULL) == 0);
        CHECK(atomic_load(&r.role_done) == 4u);
        keel_cancel_state_t* tok = keel_task_ctx_task_cancel(ctx);
        CHECK(tok != NULL && keel_cancel_is_canceled(tok));
        keel_task_ctx_free(ctx);
    }
    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == iters && st.cold_frees == iters);
    printf("PASS concurrent_cancel_vs_cold_alloc (iters=%u allocs=%" PRIu64 " frees=%" PRIu64 ")\n",
           iters, st.cold_allocs, st.cold_frees);
}

typedef struct {
    keel_mpmc_chan_t* ch;
    int64_t val;
    int32_t status;
} attach_wait_arg_t;

static _Atomic int g_attach_armed;
static _Atomic int g_attach_dropped;

static int32_t attach_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t attach_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    atomic_store_explicit(&g_attach_dropped, 1, memory_order_release);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* attach_wait_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    attach_wait_arg_t* a = (attach_wait_arg_t*)raw;
    uint32_t flags = 0;
    keel_coro_frame_hdr_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &flags);
    CHECK(parent != NULL);
    keel_coro_frame_link(ctx, parent, attach_parent_resume, attach_parent_destroy,
                         "attach_parent", (uint32_t)sizeof(*parent), flags);
    keel_coro_frame_hdr_t* w =
        keel_sl_mpmc_chan_recv_wait_init(ctx, a->ch, &a->val, NULL, 0, &a->status);
    CHECK(w != NULL);
    atomic_store_explicit(&g_attach_armed, 1, memory_order_release);
    return w;
}

extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t* pool, size_t max_tasks);

static void test_attached_pool_destroy_vs_task_recycle(void) {
    const uint32_t iters = 200u;
    for (uint32_t i = 0; i < iters; ++i) {
        atomic_store_explicit(&g_attach_armed, 0, memory_order_relaxed);
        atomic_store_explicit(&g_attach_dropped, 0, memory_order_relaxed);
        keel_ws_sched_t* pool = keel_ws_sched_create(2, 8);
        CHECK(pool != NULL);
        keel_sl_sched_t* sl = kova_sl_attach(pool, 8);
        CHECK(sl != NULL);
        keel_mpmc_chan_t* ch = keel_mpmc_chan_create(0);
        CHECK(ch != NULL);
        attach_wait_arg_t arg = {.ch = ch};
        CHECK(keel_sl_sched_spawn_frame(sl, attach_wait_init, &arg, NULL) == 0);
        while (!atomic_load_explicit(&g_attach_armed, memory_order_acquire)) {
            sched_yield();
        }
        /* Destroy attached scheduler while pool workers are still running. */
        keel_sl_sched_destroy(sl);
        CHECK(atomic_load_explicit(&g_attach_dropped, memory_order_acquire) == 1);
        keel_ws_sched_destroy(pool);
        keel_mpmc_chan_destroy(ch);
    }
    CHECK(keel_sl_global_stats().active == 0);
    printf("PASS attached_pool_destroy_vs_task_recycle (iters=%u)\n", iters);
}

int main(void) {
    test_inline_spill_and_cold_split();
    test_direct_task_alloc_and_remote_free();
    test_bounded_remote_free_and_reclaim();
    test_cancel_before_cold_alloc();
    test_concurrent_cancel_vs_cold_alloc();
    test_attached_pool_destroy_vs_task_recycle();
    test_200k_churn_slab_reuse();
    printf("ALL test_vtn_task_storage PASS\n");
    return 0;
}
