#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include "../../../runtime/native/kova_obs_internal.h"

static kova_obs_capture_result_t capture(int expected) {
    kova_obs_capture_ticket_t t;
    kova_obs_capture_result_t r;
    assert(!kova_obs_request_capture(1, 42, &t));
    assert(kova_obs_wait_persisted(t.capture_epoch, t.requested_mono_ns + 2000000000, &r) == expected);
    return r;
}

int main(void) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=1,
        .slots_per_segment=256, .segments_per_producer=4, .max_readers=1};
    assert(!kova_obs_init_v3(&cfg, 12, NULL));
    assert(!kova_obs_bind_v3(0, NULL));
    kova_obs_emit(2, 0, 1, 0, 42, 12);
    assert(capture(KOVA_OBS_OK).retained == 1);
    kova_obs_reader_t *r, *other;
    assert(!kova_obs_reader_acquire(&r));
    assert(kova_obs_reader_acquire(&other) == KOVA_OBS_BUSY);
    assert(kova_obs_reader_count(r) == 1);
    for (unsigned i = 0; i < 2; ++i) {
        kova_obs_emit(2, 0, 1, 0, i, 0);
        capture(KOVA_OBS_OK);
    }
    for (unsigned i = 0; i < 1024; ++i)
        kova_obs_emit(2, 0, 1, 0, i, 0);
    assert(!capture(KOVA_OBS_PARTIAL).participating);
    assert(atomic_load(&obs.writers->failed) == atomic_load(&ctrl.request));
    assert(obs.writers->header.dropped_events == 768);
    kova_obs_record_t rec;
    assert(kova_obs_reader_record(r, 0, 0, &rec) && rec.arg0 == 42 && rec.arg1 == 12);
    kova_obs_reader_release(r);
    uint64_t end = kova_obs_mono_ns() + 1000000000;
    while (atomic_load(&obs.writers->segments[0]->state) != OBS_SEG_FREE) {
        assert(kova_obs_mono_ns() < end);
        obs_sleep();
    }
    kova_obs_capture_result_t result = capture(KOVA_OBS_OK);
    assert(result.retained + result.overwritten == 1027);
    kova_obs_ring_test_reset();

    assert(!kova_obs_init_v3(&cfg, 13, NULL));
    assert(!kova_obs_bind_v3(0, NULL));
    kova_obs_emit(2, 0, 1, 0, 42, 0);
    capture(KOVA_OBS_OK);
    assert(!kova_obs_reader_acquire(&r));
    capture(KOVA_OBS_OK);
    capture(KOVA_OBS_OK);
    kova_obs_emit(2, 0, 1, 0, 43, 0);
    kova_obs_capture_ticket_t ticket;
    assert(!kova_obs_request_capture(1, 0, &ticket));
    assert(atomic_load(&obs.writers->failed) == ticket.capture_epoch);
    kova_obs_unbind_v3();
    assert(kova_obs_wait_persisted(ticket.capture_epoch, ticket.requested_mono_ns + 2000000000,
                                    &result) == KOVA_OBS_PARTIAL);
    assert(!result.participating && ctrl.rows[0].status == KOVA_OBS_NO_SPARE);
    kova_obs_reader_release(r);
    // The next request starts after unbind, so its final seal is usable.
    assert(capture(KOVA_OBS_OK).participating == 1);
    kova_obs_ring_test_reset();
}
