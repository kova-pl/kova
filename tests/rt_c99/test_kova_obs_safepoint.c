#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include "../../../runtime/native/kova_obs_internal.h"
#include <kova/runtime/kova_obs_safepoint.h>
#include <stdio.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif

extern bool kova_obs_active(void);
extern void kova_obs_wait_edge(uint32_t task, uint64_t arg, uint64_t gen, bool waking, uint8_t reason);

#define KOVA_EXEC_ROUNDS 50000u
static kova_exec_flags_t kova_exec_shared;
static atomic_uint kova_exec_ack[4];

#ifdef _WIN32
static DWORD WINAPI kova_exec_writer(void *arg) {
#else
static void *kova_exec_writer(void *arg) {
#endif
    unsigned id = *(unsigned *)arg;
    for (unsigned n = 1; n <= KOVA_EXEC_ROUNDS; ++n) {
        kova_exec_request(&kova_exec_shared, UINT64_C(1) << id);
        while (atomic_load(&kova_exec_ack[id]) != n) {
        }
    }
    return 0;
}

static void kova_exec_stress(void) {
    unsigned ids[] = {0, 1, 2, 3};
#ifdef _WIN32
    HANDLE writers[4];
#else
    pthread_t writers[4];
#endif
    for (unsigned i = 0; i < 4; ++i) {
#ifdef _WIN32
        writers[i] = CreateThread(NULL, 0, kova_exec_writer, &ids[i], 0, NULL);
        assert(writers[i]);
#else
        assert(!pthread_create(&writers[i], NULL, kova_exec_writer, &ids[i]));
#endif
    }
    uint64_t deadline = kova_obs_mono_ns() + UINT64_C(20000000000);
    unsigned received = 0;
    while (received < 4 * KOVA_EXEC_ROUNDS) {
        assert(kova_obs_mono_ns() < deadline);
        if (!kova_exec_peek(&kova_exec_shared))
            continue;
        uint64_t bits = kova_exec_take(&kova_exec_shared);
        assert(bits && !(bits & ~KOVA_EXEC_KNOWN_MASK));
        for (unsigned i = 0; i < 4; ++i) {
            if (bits & (1u << i)) {
                atomic_fetch_add(&kova_exec_ack[i], 1);
                ++received;
            }
        }
    }
    for (unsigned i = 0; i < 4; ++i) {
#ifdef _WIN32
        assert(WaitForSingleObject(writers[i], 5000) == WAIT_OBJECT_0);
        CloseHandle(writers[i]);
#else
        assert(!pthread_join(writers[i], NULL));
#endif
        assert(atomic_load(&kova_exec_ack[i]) == KOVA_EXEC_ROUNDS);
    }
    assert(!kova_exec_take(&kova_exec_shared));
}

static kova_obs_probe_lease_t kova_obs_make_lease(uint64_t id) {
    return (kova_obs_probe_lease_t){.lease_id = id,
                                    .site_mask = UINT64_C(1) << 3,
                                    .expires_mono_ns = kova_obs_mono_ns() + UINT64_C(60000000000),
                                    .max_events = 8,
                                    .max_bytes = 4096,
                                    .rate_limit_per_sec = 100,
                                    .allowed_field_mask = KOVA_OBS_FIELD_ARG0};
}

static void kova_obs_check_leases(void) {
    assert(kova_exec_bind_worker(17));
    kova_exec_flags_t *f = kova_exec_current_flags();
    assert(sizeof(*f) == 64 && _Alignof(kova_exec_flags_t) == 64);
    assert((uintptr_t)f % 64 == 0 && (void *)f == (void *)&f->pending);
    kova_obs_record_t slot = {.loc_id = 3, .task_id = 99, .arg0 = 41, .arg1 = 55, .flags = 7};
    kova_obs_probe_lease_t p = {.lease_id = 1,
                                .site_mask = 8,
                                .max_events = 5,
                                .max_bytes = 4096,
                                .rate_limit_per_sec = 100,
                                .allowed_field_mask = KOVA_OBS_FIELD_ARG0};
    for (unsigned i = 0; i < 2; ++i) {
        p.expires_mono_ns = kova_obs_mono_ns() + UINT64_C(10000000);
        assert(kova_obs_probe_install(&p));
        assert(!kova_obs_probe_revoke(2));
        kova_exec_safepoint_poll();
        assert(kova_exec_peek(f) == KOVA_EXEC_OBS_CONTROL);
        while (kova_obs_mono_ns() < p.expires_mono_ns) {
        }
        if (i)
            kova_exec_safepoint_poll();
        assert(!kova_obs_probe_try_capture(&slot));
        assert(!kova_exec_peek(f) && !kova_obs_probe_revoke(1));
        assert(!kova_obs_probe_install(&p));
    }
    p.expires_mono_ns = kova_obs_mono_ns() + UINT64_C(60000000000);
    assert(kova_obs_probe_install(&p));
    for (unsigned i = 0; i < 20; ++i) {
        assert(kova_obs_probe_try_capture(&slot) == (i < 5));
        assert(!!kova_exec_peek(f) == (i < 4));
    }
    p.pred_count = KOVA_OBS_MAX_PRED + 1;
    assert(!kova_obs_probe_install(&p));
    p.pred_count = 1;
    p.pred_vm[0] = (kova_obs_pred_t){KOVA_OBS_FIELD_ARG1, UINT64_MAX, 42};
    assert(!kova_obs_probe_install(&p));
    p.pred_vm[0].field = KOVA_OBS_FIELD_ARG0;
    p.max_bytes = 63;
    assert(kova_obs_probe_install(&p));
    assert(!kova_obs_probe_try_capture(&slot));
    slot.arg0 = 42;
    slot.loc_id = 64;
    assert(!kova_obs_probe_try_capture(&slot));
    slot.loc_id = 3;
    assert(kova_obs_probe_try_capture(&slot));
    assert(!kova_exec_peek(f) && !kova_obs_probe_try_capture(&slot));
    p.max_bytes = 1024;
    p.rate_limit_per_sec = 1;
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    assert(!kova_obs_probe_try_capture(&slot));
    assert(kova_obs_probe_revoke(1));
    uint64_t other = KOVA_EXEC_CANCEL | KOVA_EXEC_PGO_SAMPLE | (UINT64_C(1) << 63);
    kova_exec_request(f, other | KOVA_EXEC_OBS_FLUSH);
    kova_exec_safepoint_poll();
    assert(kova_exec_take(f) == other);
    kova_obs_record_t slots[10];
    kova_obs_decoded_snapshot_t snap = {.slots = slots, .capacity = 10};
    assert(!kova_obs_wait_persisted(atomic_load(&ctrl.request), kova_obs_mono_ns() + 2000000000, NULL));
    assert(kova_obs_ring_decode_file(kova_obs_ring_worker_path(17), &snap));
    assert(snap.header.flags & KOVA_OBS_FLAG_FROZEN);
    assert(snap.count == 7 && ctrl.ticket.trigger_kind == KOVA_EXEC_OBS_FLUSH);
    for (unsigned i = 0; i < 7; ++i) {
        assert(slots[i].event_kind == KOVA_OBS_EV_PROBE_HIT && slots[i].loc_id == 3);
        assert(!slots[i].task_id && !slots[i].arg1 && !slots[i].flags);
        assert(slots[i].arg0 == (i < 5 ? 41u : 42u));
    }
    assert(kova_obs_probe_install(&p));
    kova_obs_ring_test_reset();
}

static void kova_obs_check_same_thread_rebind_and_reset(void) {
    kova_exec_flags_t *f = kova_exec_current_flags();
    uint64_t other = KOVA_EXEC_CANCEL | KOVA_EXEC_PGO_SAMPLE;
    kova_obs_record_t slot = {.loc_id = 3, .task_id = 7, .arg0 = 101, .arg1 = 2};
    kova_obs_record_t slots[4];
    kova_obs_decoded_snapshot_t snap = {.slots = slots, .capacity = 4};

    // Normal rebind disarms old lease while preserving unrelated execution flags.
    assert(kova_exec_bind_worker(21));
    assert(kova_obs_active());
    kova_obs_probe_lease_t p = kova_obs_make_lease(10);
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    kova_exec_request(f, other);
    assert(kova_exec_bind_worker(22));
    assert(kova_obs_active());
    assert(kova_exec_take(f) == other);
    assert(!kova_obs_probe_try_capture(&slot));
    assert(!kova_obs_probe_revoke(10));

    p = kova_obs_make_lease(11);
    slot.arg0 = 202;
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    assert(kova_obs_ring_read_worker_snapshot(21, &snap) && snap.count == 1 && slots[0].arg0 == 101);
    assert(kova_obs_ring_read_worker_snapshot(22, &snap) && snap.count == 1 && slots[0].arg0 == 202);

    // Failed rebind (exhausted registry) unbinds callback, disarms lease, and preserves unrelated flags.
    assert(kova_obs_ring_freeze(1, 0, NULL));
    kova_exec_request(f, other);
    for (unsigned i = 0; i < 6; ++i) assert(kova_exec_bind_worker(30 + i));
    assert(!kova_exec_bind_worker(23));
    assert(!kova_obs_active());
    assert(kova_exec_take(f) == other);
    assert(!kova_obs_probe_try_capture(&slot));
    assert(!kova_obs_probe_install(&p));
    assert(!kova_obs_probe_revoke(11));

    // Same-thread reset disarms lease, detaches callback, and allows clean rebind in next epoch.
    kova_obs_ring_test_reset();
    assert(kova_exec_bind_worker(24));
    assert(kova_obs_active());
    p = kova_obs_make_lease(12);
    slot.arg0 = 303;
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    kova_exec_request(f, other);
    kova_obs_ring_test_reset();
    assert(!kova_obs_active());
    assert(kova_exec_take(f) == other);
    assert(!kova_obs_probe_try_capture(&slot));
    assert(!kova_obs_probe_install(&p));
    assert(!kova_obs_probe_revoke(12));

    assert(kova_exec_bind_worker(24));
    assert(kova_obs_active());
    p = kova_obs_make_lease(13);
    slot.arg0 = 404;
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    assert(kova_obs_ring_read_worker_snapshot(24, &snap) && snap.count == 1 && slots[0].arg0 == 404);
    kova_obs_ring_test_reset();
}

enum {
    KOVA_OBS_PHASE_INIT = 0,
    KOVA_OBS_PHASE_QUIESCENT = 1,
    KOVA_OBS_PHASE_RESUME = 2,
    KOVA_OBS_PHASE_DONE = 3
};

enum {
    KOVA_OBS_RESUME_POLL = 0,
    KOVA_OBS_RESUME_CAPTURE = 1,
    KOVA_OBS_RESUME_INSTALL = 2,
    KOVA_OBS_RESUME_FORWARD = 3
};

typedef struct {
    atomic_uint phase;
    unsigned mode;
    uint32_t worker_id;
} kova_obs_lifecycle_ctx_t;

static void kova_obs_wait_phase(atomic_uint *phase, unsigned target) {
    while (atomic_load_explicit(phase, memory_order_acquire) != target) {
    }
}

#ifdef _WIN32
static DWORD WINAPI kova_obs_lifecycle_worker(void *arg) {
#else
static void *kova_obs_lifecycle_worker(void *arg) {
#endif
    kova_obs_lifecycle_ctx_t *ctx = (kova_obs_lifecycle_ctx_t *)arg;
    kova_exec_flags_t *f = kova_exec_current_flags();
    uint64_t other = KOVA_EXEC_CANCEL | KOVA_EXEC_PGO_SAMPLE;
    kova_obs_record_t slot = {.loc_id = 3, .task_id = 50, .arg0 = 500 + ctx->mode, .arg1 = 1};
    kova_obs_probe_lease_t p = kova_obs_make_lease(100 + ctx->mode);

    assert(kova_exec_bind_worker(ctx->worker_id));
    assert(kova_obs_active());
    assert(kova_obs_probe_install(&p));
    assert(kova_obs_probe_try_capture(&slot));
    assert(kova_exec_peek(f) == KOVA_EXEC_OBS_CONTROL);
    kova_exec_request(f, other);

    // Worker becomes quiescent before the control thread shuts down the ring.
    atomic_store_explicit(&ctx->phase, KOVA_OBS_PHASE_QUIESCENT, memory_order_release);
    kova_obs_wait_phase(&ctx->phase, KOVA_OBS_PHASE_RESUME);

    // Resume on a stale binding from the previous ring lifecycle.
    if (ctx->mode == KOVA_OBS_RESUME_POLL) {
        kova_exec_safepoint_poll();
    } else if (ctx->mode == KOVA_OBS_RESUME_CAPTURE) {
        assert(!kova_obs_probe_try_capture(&slot));
    } else if (ctx->mode == KOVA_OBS_RESUME_INSTALL) {
        kova_obs_probe_lease_t fresh = kova_obs_make_lease(200 + ctx->mode);
        assert(!kova_obs_probe_install(&fresh));
    } else {
        kova_obs_wait_edge(50, 77, 1, false, 0);
    }

    // Stale binding must be invalidated, CONTROL cleared, unrelated flags preserved.
    assert(!kova_obs_active());
    assert(kova_exec_take(f) == other);
    assert(!kova_obs_probe_try_capture(&slot));
    assert(!kova_obs_probe_revoke(100 + ctx->mode));
    kova_obs_probe_lease_t rejected = kova_obs_make_lease(300 + ctx->mode);
    assert(!kova_obs_probe_install(&rejected));

    // Rebinding in the new ring lifecycle restores probe and capture functionality.
    assert(kova_exec_bind_worker(ctx->worker_id));
    assert(kova_obs_active());
    kova_obs_probe_lease_t rebound = kova_obs_make_lease(400 + ctx->mode);
    slot.arg0 = 900 + ctx->mode;
    assert(kova_obs_probe_install(&rebound));
    assert(kova_obs_probe_try_capture(&slot));
    assert(kova_exec_peek(f) == KOVA_EXEC_OBS_CONTROL);
    assert(kova_obs_probe_revoke(400 + ctx->mode));
    assert(!kova_exec_peek(f));

    atomic_store_explicit(&ctx->phase, KOVA_OBS_PHASE_DONE, memory_order_release);
    return 0;
}

static void kova_obs_check_cross_lifecycle(void) {
    for (unsigned mode = 0; mode < 4; ++mode) {
        kova_obs_lifecycle_ctx_t ctx = {.mode = mode, .worker_id = 30 + mode};
        atomic_init(&ctx.phase, KOVA_OBS_PHASE_INIT);
#ifdef _WIN32
        HANDLE worker = CreateThread(NULL, 0, kova_obs_lifecycle_worker, &ctx, 0, NULL);
        assert(worker);
#else
        pthread_t worker;
        assert(!pthread_create(&worker, NULL, kova_obs_lifecycle_worker, &ctx));
#endif
        kova_obs_wait_phase(&ctx.phase, KOVA_OBS_PHASE_QUIESCENT);

        // Control thread shuts down the ring while the worker is quiescent.
        if (mode & 1u)
            kova_obs_ring_test_reset();
        else
            kova_obs_ring_shutdown();

        // Start a fresh ring lifecycle before resuming on modes 1 and 3 to ensure
        // stale worker bindings cannot alias newly mapped rings.
        if (mode == KOVA_OBS_RESUME_CAPTURE || mode == KOVA_OBS_RESUME_FORWARD)
            assert(kova_obs_ring_init(1000 + mode, NULL));

        atomic_store_explicit(&ctx.phase, KOVA_OBS_PHASE_RESUME, memory_order_release);
        kova_obs_wait_phase(&ctx.phase, KOVA_OBS_PHASE_DONE);

#ifdef _WIN32
        assert(WaitForSingleObject(worker, 5000) == WAIT_OBJECT_0);
        CloseHandle(worker);
#else
        assert(!pthread_join(worker, NULL));
#endif

        kova_obs_record_t slots[4];
        kova_obs_decoded_snapshot_t snap = {.slots = slots, .capacity = 4};
        assert(kova_obs_ring_read_worker_snapshot(30 + mode, &snap));
        assert(snap.count == 1 && slots[0].arg0 == 900 + mode);
        kova_obs_ring_test_reset();
    }
}

int main(void) {
    kova_exec_stress();
    kova_obs_check_leases();
    kova_obs_check_same_thread_rebind_and_reset();
    kova_obs_check_cross_lifecycle();
    uint64_t start = kova_obs_mono_ns();
    for (unsigned i = 0; i < 10000000; ++i)
        kova_exec_safepoint_poll();
    double ns = (kova_obs_mono_ns() - start) / 1e7;
    printf("inactive poll %.3f ns\n", ns);
    assert(ns > 0 && ns < 50);
    return 0;
}
