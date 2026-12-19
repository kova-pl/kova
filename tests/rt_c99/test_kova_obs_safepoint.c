#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <kova/runtime/kova_obs.h>
#include <kova/runtime/kova_obs_safepoint.h>
#include <stdio.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif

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
    assert(kova_obs_ring_decode_file(kova_obs_ring_worker_path(17), &snap));
    assert(snap.header.flags & KOVA_OBS_FLAG_FROZEN);
    assert(snap.count == 8 && slots[7].event_kind == KOVA_OBS_EV_RING_FREEZE && slots[7].arg0 == KOVA_EXEC_OBS_FLUSH);
    for (unsigned i = 0; i < 7; ++i) {
        assert(slots[i].event_kind == KOVA_OBS_EV_PROBE_HIT && slots[i].loc_id == 3);
        assert(!slots[i].task_id && !slots[i].arg1 && !slots[i].flags);
        assert(slots[i].arg0 == (i < 5 ? 41u : 42u));
    }
    assert(!kova_obs_probe_install(&p));
    kova_obs_ring_test_reset();
}

int main(void) {
    kova_exec_stress();
    kova_obs_check_leases();
    uint64_t start = kova_obs_mono_ns();
    for (unsigned i = 0; i < 10000000; ++i)
        kova_exec_safepoint_poll();
    double ns = (kova_obs_mono_ns() - start) / 1e7;
    printf("inactive poll %.3f ns\n", ns);
    assert(ns > 0 && ns < 50);
    return 0;
}
