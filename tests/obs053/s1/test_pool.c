#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include "../../../runtime/native/kova_obs_internal.h"
#ifndef _WIN32
#include <pthread.h>

static void *mixed_binding(void *unused) {
    (void)unused;
    assert(kova_obs_bind_v3(1, NULL) == KOVA_OBS_INCOMPATIBLE_POOL);
    assert(!kova_obs_ring_acquire_worker(1));
    kova_obs_emit(2, 0, 0, 0, 99, 0);
    return NULL;
}

static void legacy_exclusion(void) {
    assert(kova_obs_ring_init(7, NULL));
    // Sparse ID 1 occupies physical slot 0. Indexed binding would claim slot 1.
    assert(kova_obs_ring_acquire_worker(1));
    assert(kova_obs_bind_v3(1, NULL) == KOVA_OBS_INCOMPATIBLE_POOL);
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, mixed_binding, NULL));
    kova_obs_emit(2, 0, 0, 0, 42, 0);
    assert(!pthread_join(thread, NULL));
    assert(!atomic_load(&obs.writers[1].generation));
    kova_obs_freeze_summary_t summary;
    assert(kova_obs_ring_freeze(0, 0, &summary));
    assert(summary.workers == 1 && summary.retained == 1);

    kova_obs_reader_t *reader;
    assert(!kova_obs_reader_acquire(&reader));
    assert(kova_obs_reader_count(reader) == 1);
    obs_segment_t *pinned = reader->dir->items[0];
    assert(pinned->writer_index == 0 && pinned->frame.base.worker_id == 1);
    assert(atomic_load(&pinned->state) == OBS_SEG_HELD);
    // Fill every spare while the reader holds the original directory.
    for (uint32_t i = 2; i < obs.depth; ++i) {
        kova_obs_emit(2, 0, 0, 0, i, 0);
        assert(kova_obs_ring_freeze(0, 0, &summary));
        if (i == 2) assert(atomic_load(&pinned->state) == OBS_SEG_HELD);
    }
    uint64_t deadline = kova_obs_mono_ns() + 1000000000;
    while (atomic_load(&pinned->state) != OBS_SEG_RETIRED) {
        assert(kova_obs_mono_ns() < deadline);
        obs_sleep();
    }
    assert(!kova_obs_ring_freeze(0, 0, &summary));
    assert(atomic_load(&obs.writers[0].failed) == atomic_load(&ctrl.request));
    assert(atomic_load(&pinned->state) == OBS_SEG_RETIRED);
    kova_obs_record_t rec;
    assert(kova_obs_reader_record(reader, 0, 0, &rec) && rec.arg0 == 42);
    kova_obs_reader_release(reader);
    deadline = kova_obs_mono_ns() + 1000000000;
    while (atomic_load(&pinned->state) != OBS_SEG_FREE) {
        assert(kova_obs_mono_ns() < deadline);
        obs_sleep();
    }
    kova_obs_ring_test_reset();
}

static void *duplicate(void *unused) {
    (void)unused;
    assert(kova_obs_bind_v3(0, NULL) == KOVA_OBS_DUPLICATE_WRITER);
    kova_obs_emit(2, 0, 0, 0, 0, 0);
    return NULL;
}
#endif

static void binding(void) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=2,
                                .mapping_budget_bytes=4 * 65536};
    assert(kova_obs_init_v3(&cfg, 11, NULL) == KOVA_OBS_NO_BUDGET);
    cfg.flags = KOVA_OBS_BEST_EFFORT;
    assert(kova_obs_init_v3(&cfg, 11, NULL) == KOVA_OBS_OK);
    assert(obs.depth == 4 && obs.slots == 256 && obs.workers == 1);
    assert(kova_obs_bind_v3(1, NULL) == KOVA_OBS_NO_BUDGET);
    kova_obs_producer_key_t key;
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 1);
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 1);
#ifndef _WIN32
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, duplicate, NULL));
    assert(!pthread_join(thread, NULL));
#endif
    obs_writer_t *w = obs.writers;
    assert((uintptr_t)w % 128 == 0);
    for (unsigned i = 0; i < 250; ++i)
        kova_obs_emit(3, 0, i, 1, i, ~((uint64_t)i));
    obs_segment_t *s = w->segments[w->active];
    assert(s->frame.base.next_seq == 250);
    for (unsigned i = 0; i < 250; ++i)
        assert(s->records[i].arg0 == i && s->records[i].arg1 == ~(uint64_t)i);
    kova_obs_unbind_v3();
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 2);
    kova_obs_unbind_v3();
    kova_obs_ring_shutdown();
}

static void scale(uint32_t workers) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=workers,
        .slots_per_segment=256, .segments_per_producer=4};
    assert(!kova_obs_init_v3(&cfg, workers, NULL));
    for (uint32_t i = 0; i < workers; ++i) {
        assert(!kova_obs_bind_v3(i, NULL));
        kova_obs_emit(3, 0, 0, 0, i, ~((uint64_t)i));
        kova_obs_unbind_v3();
    }
    kova_obs_capture_ticket_t t;
    kova_obs_capture_result_t result;
    assert(!kova_obs_request_capture(1, 0, &t));
    int rc = kova_obs_wait_persisted(t.capture_epoch, t.requested_mono_ns + 3000000000, &result);
    assert(rc == KOVA_OBS_OK || rc == KOVA_OBS_PARTIAL);
    assert(result.expected == workers && result.retained == workers);
    kova_obs_reader_t *r;
    assert(!kova_obs_reader_acquire(&r));
    assert(kova_obs_reader_count(r) == workers);
    for (uint32_t i = 0; i < workers; ++i) {
        kova_obs_record_t rec;
        assert(kova_obs_reader_frame(r, i)->base.worker_id == i);
        assert(kova_obs_reader_record(r, i, 0, &rec));
        assert(rec.arg0 == i && rec.arg1 == ~rec.arg0);
    }
    kova_obs_reader_release(r);
    kova_obs_ring_test_reset();
}

#ifndef _WIN32
static atomic_bool stop;
static atomic_uint ready;

static void *produce(void *arg) {
    uint32_t id = *(uint32_t *)arg;
    assert(!kova_obs_bind_v3(id, NULL));
    atomic_fetch_add(&ready, 1);
    while (!atomic_load(&stop)) {
        kova_obs_emit(3, 0, 0, 0, id, ~((uint64_t)id));
        obs_sleep();
    }
    kova_obs_unbind_v3();
    return NULL;
}

static void *observe(void *unused) {
    (void)unused;
    atomic_fetch_add(&ready, 1);
    size_t checked = 0;
    while (!atomic_load(&stop)) {
        kova_obs_reader_t *r;
        if (kova_obs_reader_acquire(&r) != KOVA_OBS_OK) continue;
        for (size_t i = 0; i < kova_obs_reader_count(r); ++i) {
            const kova_obs_header_v3_t *h = kova_obs_reader_frame(r, i);
            if (!h->record_count) continue;
            kova_obs_record_t rec;
            assert(kova_obs_reader_record(r, i, h->record_count - 1, &rec));
            assert(rec.arg0 == h->base.worker_id && rec.arg1 == ~rec.arg0);
            ++checked;
        }
        kova_obs_reader_release(r);
        obs_sleep();
    }
    assert(checked);
    return NULL;
}

enum { WRITERS = 4, ROUNDS = 8 };
static atomic_uint pool_round, bound;

static void *rebind_writer(void *arg) {
    uint32_t id = *(uint32_t *)arg;
    for (unsigned round = 1; round <= ROUNDS; ++round) {
        while (atomic_load(&pool_round) < round) obs_sleep();
        // Deliberately carry stale TLS across unmap and initialization.
        kova_obs_emit(3, 0, 0, 0, UINT64_MAX, 0);
        kova_obs_producer_key_t key;
        assert(!kova_obs_bind_v3(id, &key));
        assert(key.binding_gen == 1);
        obs_writer_t *w = &obs.writers[id];
        assert(!w->header.next_seq);
        kova_obs_emit(3, 0, 0, 0, id, round);
        assert(w->header.next_seq);
        atomic_fetch_add(&bound, 1);
        while (atomic_load(&pool_round) == round)
            kova_obs_emit(3, 0, 0, 0, id, round);
    }
    kova_obs_unbind_v3();
    return NULL;
}

static void shutdown_races(void) {
    pthread_t threads[WRITERS];
    uint32_t ids[WRITERS];
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=WRITERS,
        .slots_per_segment=256, .segments_per_producer=4};
    for (unsigned i = 0; i < WRITERS; ++i) {
        ids[i] = i;
        assert(!pthread_create(&threads[i], NULL, rebind_writer, ids+i));
    }
    for (unsigned round = 1; round <= ROUNDS; ++round) {
        assert(!kova_obs_init_v3(&cfg, round, NULL));
        atomic_store(&pool_round, round);
        while (atomic_load(&bound) < round * WRITERS) obs_sleep();
        kova_obs_crash_publish(1, round);
        assert(atomic_load(&ctrl.fatal_state) == 2 && ctrl.fatal.task == round);
        kova_obs_ring_test_reset();
    }
    atomic_store(&pool_round, ROUNDS + 1);
    for (unsigned i = 0; i < WRITERS; ++i) assert(!pthread_join(threads[i], NULL));
}

static void reader_races(void) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=64,
        .slots_per_segment=256, .max_readers=4};
    assert(!kova_obs_init_v3(&cfg, 1, NULL));
    pthread_t threads[68];
    uint32_t ids[64];
    for (uint32_t i = 0; i < 64; ++i) {
        ids[i] = i;
        assert(!pthread_create(&threads[i], NULL, produce, &ids[i]));
    }
    for (unsigned i = 64; i < 68; ++i)
        assert(!pthread_create(&threads[i], NULL, observe, NULL));
    while (atomic_load(&ready) != 68) obs_sleep();
    for (unsigned i = 0; i < 10; ++i) {
        kova_obs_capture_ticket_t t;
        kova_obs_capture_result_t result;
        assert(!kova_obs_request_capture(1, 0, &t));
        int rc = kova_obs_wait_persisted(t.capture_epoch, t.requested_mono_ns + 3000000000, &result);
        assert(rc == KOVA_OBS_OK || rc == KOVA_OBS_PARTIAL);
    }
    atomic_store(&stop, true);
    for (unsigned i = 0; i < 68; ++i) assert(!pthread_join(threads[i], NULL));
    kova_obs_ring_test_reset();
}
#endif

int main(void) {
    binding();
    for (uint32_t n = 64; n <= 512; n *= 2) scale(n);
#ifndef _WIN32
    legacy_exclusion();
    reader_races();
    shutdown_races();
#endif
}
