#ifdef NDEBUG
#undef NDEBUG
#endif
#include "../../../runtime/native/kova_obs_internal.h"
#include <assert.h>

extern void kova_obs_poll(uint32_t task, uint64_t start, uint64_t end);

static void clock_failure(void) {
    atomic_store(&obs_clock_unavailable, true);
    assert(!kova_obs_mono_ns() && !obs_now_ns(true));
    assert(kova_obs_ring_init(8, NULL) && kova_obs_ring_acquire_worker(0));
    kova_obs_emit(3, 0, 1, 0, 7, 0);
    kova_obs_probe_lease_t lease = {.lease_id=1, .site_mask=1, .expires_mono_ns=UINT64_MAX,
        .max_events=1, .max_bytes=32, .rate_limit_per_sec=1};
    assert(!kova_obs_probe_install(&lease));
    kova_exec_request(kova_exec_current_flags(), KOVA_EXEC_OBS_FLUSH | KOVA_EXEC_CANCEL);
    kova_exec_safepoint_poll();
    assert(kova_exec_take(kova_exec_current_flags()) == KOVA_EXEC_CANCEL);
    uint64_t epoch = atomic_load(&ctrl.request);
    int rc = kova_obs_wait_persisted(epoch, UINT64_MAX, NULL);
    assert(rc == KOVA_OBS_BUSY || rc == KOVA_OBS_PARTIAL);
    for (unsigned i = 0; i < 2000 && obs_pending(); ++i) obs_sleep();
    assert(kova_obs_capture_status(epoch, NULL) == KOVA_OBS_PARTIAL);
    kova_obs_record_t rec[2];
    kova_obs_decoded_snapshot_t out = {.slots=rec, .capacity=2};
    assert(kova_obs_ring_decode_file(obs.path, &out) && out.count == 2);
    assert(rec[0].event_kind == KOVA_OBS_EV_TIME_EPOCH && (rec[0].flags & KOVA_OBS_TIME_UNKNOWN));
    assert(rec[1].arg0 == 7 && (rec[1].flags & KOVA_OBS_TIME_UNKNOWN));
    kova_obs_ring_test_reset();
    atomic_store(&obs_clock_unavailable, false);
}

int main(void) {
    clock_failure();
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
    // Push the oldest marker out, leaving its event as the retained prefix.
    kova_obs_emit_at(now+1, &late, NULL, NULL);
    uint64_t segment = s->frame.segment_gen, anchor = s->frame.retained.epoch_ticks;
    assert(anchor == now - UINT64_C(0xf0000000)*127);
    kova_obs_unbind_v3();
    kova_obs_reader_release(reader);
    assert(kova_obs_ring_freeze(0, 0, NULL));
    kova_obs_record_t records[256];
    kova_obs_header_v3_t frame;
    assert(kova_obs_bundle_read_frame(obs.path, 0, segment, &frame, records, 256));
    assert(frame.retained.valid && frame.retained.epoch_ticks == anchor);
    assert(records[0].event_kind == 0x1002 && !records[0].delta_ticks);
    kova_obs_decoded_snapshot_t snap = {.slots=records, .capacity=256};
    assert(kova_obs_ring_decode_file(obs.path, &snap) && snap.header.origin_ticks == anchor);
    snap.capacity = 1;
    assert(kova_obs_ring_decode_file(obs.path, &snap) && snap.count == 1);
    assert(snap.header.origin_ticks == now && records[0].delta_ticks == 1);
    assert(kova_obs_ring_read_worker_snapshot(0, &snap) && snap.header.origin_ticks == now);
    kova_obs_ring_test_reset();
}
