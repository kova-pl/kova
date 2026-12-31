#ifdef NDEBUG
#undef NDEBUG
#endif
#include "../../../runtime/native/kova_obs_internal.h"
#include <assert.h>

extern void kova_obs_poll(uint32_t task, uint64_t start, uint64_t end);

int main(void) {
    ClockDomainCalibration a = {1234567, 1700000000000000000ull, 10, 1};
    ClockDomainCalibration b = a;
    uint64_t u, err;
    b.anchor_mono_ns += 10000;
    b.anchor_unix_ns += 10000;
    assert(!obs_clock_step(&a, &b));
    b.anchor_unix_ns -= 100000001;
    assert(obs_clock_step(&a, &b));
    assert(kova_obs_clock_convert(&a, 1, a.anchor_mono_ns-1, &u, &err));
    assert(u == a.anchor_unix_ns-1 && err == 11);
    assert(!kova_obs_clock_convert(&a, 2, a.anchor_mono_ns, &u, &err));
    assert(!kova_obs_clock_convert(&a, 1, a.anchor_mono_ns+10000000001ull, &u, &err));
    a.anchor_unix_ns = UINT64_MAX;
    assert(!kova_obs_clock_convert(&a, 1, a.anchor_mono_ns+1, &u, &err));

    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=1,
        .slots_per_segment=256, .segments_per_producer=4};
    assert(!kova_obs_init_v3(&cfg, 12, NULL));
    assert(!kova_obs_bind_v3(0, NULL));
    obs_writer_t *w = obs.writers;
    uint64_t end = w->ticks + 100000;
    kova_obs_poll(7, end - 50000, end);
    assert(w->header.next_seq == 0);
    kova_obs_poll(7, end - 50001, end);
    const kova_obs_record_t *poll = w->segments[w->active]->records;
    assert(w->header.next_seq == 1 && poll->event_kind == KOVA_OBS_EV_POLL_DURATION);
    assert(poll->delta_ticks == 100000 && poll->arg0 == 50001 && (poll->flags & KOVA_OBS_DURATION));
    // Pin the first cut, then consume the two remaining spares. The
    // collector cannot recycle the active ring during the wrap assertions.
    kova_obs_reader_t *reader = NULL;
    for (int i = 0; i < 3; ++i) {
        assert(kova_obs_ring_freeze(0, 0, NULL));
        if (!i) assert(!kova_obs_reader_acquire(&reader));
    }
    uint64_t now = w->ticks;
    for (unsigned i = 0; i < 4096; ++i) {
        now += UINT64_C(0xf0000000);
        kova_obs_record_t ev = {.event_kind=0x1002,.arg0=i};
        kova_obs_emit_at(now,&ev,NULL,NULL);
    }
    obs_segment_t *s = w->segments[w->active];
    assert(s->frame.record_count == 256 && s->frame.retained.valid);
    assert(s->records[s->head].event_kind == KOVA_OBS_EV_TIME_EPOCH);
    assert(s->frame.retained.epoch_ticks == now - UINT64_C(0xf0000000)*128);
    assert(s->frame.retained.epoch_seq + 2 == s->frame.retained.first_seq);
    kova_obs_record_t late = {.event_kind=0x1002};
    kova_obs_emit_at(now-1,&late,NULL,NULL);
    assert(w->lost == 1 && w->header.next_seq == 8193);
    kova_obs_reader_release(reader);
    kova_obs_ring_test_reset();
}
