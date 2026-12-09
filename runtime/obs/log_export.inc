// Native producer/consumer queue for log payloads. Only scalar anchors can enter SHM.
#if defined(__linux__)
#pragma weak keel_obs_flight_log_anchor
#endif

static keel_obs_log_record_t log_queue[KEEL_LOG_EXPORT_CAPACITY];
static atomic_flag log_queue_claim = ATOMIC_FLAG_INIT;
static _Atomic uint64_t log_sequence;
static _Atomic uint64_t log_dropped;
static unsigned log_head, log_count;

keel_obs_log_submit_t keel_obs_log_submit(keel_obs_log_record_t record, uint32_t limit) {
    keel_obs_log_anchor_t* anchor = &record.anchor;
    const keel_task_envelope_64b_t* task = keel_obs_task_envelope_current();
    if (task->trace_id_hi || task->trace_id_lo || task->span_id) {
        anchor->trace_id_hi = task->trace_id_hi;
        anchor->trace_id_lo = task->trace_id_lo;
        anchor->span_id = task->span_id;
    }
    if (!anchor->site_id) {
        const keel_carrier_heartbeat_128b_t* heartbeat = keel_carrier_hb128_current();
        anchor->site_id = atomic_load_explicit(&heartbeat->last_site_id, memory_order_relaxed);
    }
    anchor->task_id_gen = keel_carrier_current_owner_id();
    anchor->mono_ns = keel_monotonic_now_ns();

    uint32_t depth = 0;
    const bool claimed = !atomic_flag_test_and_set_explicit(&log_queue_claim, memory_order_acquire);
    anchor->log_seq = atomic_fetch_add_explicit(&log_sequence, 1u, memory_order_relaxed) + 1u;
    if (claimed) {
        if (log_count < limit && log_count < KEEL_LOG_EXPORT_CAPACITY) {
            log_queue[(log_head + log_count) % KEEL_LOG_EXPORT_CAPACITY] = record;
            depth = ++log_count;
        }
        atomic_flag_clear_explicit(&log_queue_claim, memory_order_release);
    }
    if (!depth) atomic_fetch_add_explicit(&log_dropped, 1u, memory_order_relaxed);
#if defined(__linux__)
    if (anchor->severity >= 2u && keel_obs_flight_log_anchor) keel_obs_flight_log_anchor(anchor);
#endif
    return (keel_obs_log_submit_t){.anchor = *anchor, .depth = depth};
}

keel_obs_log_record_t keel_obs_log_poll(void) {
    keel_obs_log_record_t record = {0};
    if (atomic_flag_test_and_set_explicit(&log_queue_claim, memory_order_acquire)) return record;
    if (log_count) {
        record = log_queue[log_head];
        log_head = (log_head + 1u) % KEEL_LOG_EXPORT_CAPACITY;
        --log_count;
    }
    atomic_flag_clear_explicit(&log_queue_claim, memory_order_release);
    return record;
}

uint64_t keel_obs_log_dropped(void) {
    return atomic_load_explicit(&log_dropped, memory_order_relaxed);
}
