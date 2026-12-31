// Run with run.sh against the same archives as the metered M23 suite.
#ifdef NDEBUG
#undef NDEBUG
#endif
#include "rt_execution_facts.h"
#include "rt_sched_tpc.h"
#include "kova_obs_internal.h"
#include "kova/runtime/rt_sync.h"
#include <assert.h>
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#include <stdio.h>

_Static_assert(sizeof(keel_task_envelope_64b_t) == 64, "task envelope");
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "task platform offset");
extern int32_t kova_sl_local_step(keel_sl_sched_t*);
extern uint32_t kova_replay_wake_decision_v1(uint32_t);
static const uint64_t high = UINT64_C(0x100000007);

static keel_sched_obs_worker_t cursor;
static atomic_bool done;
static _Atomic uint32_t observed_generation;
static void* scan(void* unused) {
    (void)unused;
    uint32_t generation = 0;
    do {
        keel_obs_entity_snap_t s;
        if (kova_sched_obs_read_cell(&cursor, 0, UINT64_MAX, 0, &s)) {
            assert(s.entity_id && s.generation >= generation && s.worker_id == 37);
            generation = s.generation;
            observed_generation = generation;
        }
    } while (!done);
    return NULL;
}

static void lifetime(void) {
    ready_sched_t* scheduler = calloc(1, sizeof(*scheduler));
    assert(scheduler && kova_sched_obs_init(&cursor, scheduler, 37));
    ready_task_t* tasks = calloc(513, sizeof(*tasks));
    assert(tasks);
    for (unsigned i = 0; i < 513; ++i) kova_sched_obs_register(&cursor, tasks+i);
    assert(cursor.slots == 512 && cursor.missed_slots == 1 && !tasks[512].obs_slot);
    uint64_t cutoff = cursor.births;
    for (unsigned i = 0; i < 513; ++i) kova_sched_obs_retire(tasks+i);
    free(tasks);
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, scan, NULL));
    for (unsigned i = 0; i < 20000; ++i) {
        ready_task_t* task = calloc(1, sizeof(*task));
        assert(task);
        kova_sched_obs_register(&cursor, task);
        assert(task->obs_slot == cursor.cells);
        keel_obs_entity_snap_t s;
        assert(!kova_sched_obs_read_cell(&cursor, 0, cutoff, 0, &s));
        // Require the reader to observe repeated reuse while leaving the
        // intervening retire/free cycles unsynchronized with its scans.
        if (i % 256 == 0)
            while (observed_generation < task->progress.generation) sched_yield();
        kova_sched_obs_retire(task);
        free(task);
        assert(!kova_sched_obs_read_cell(&cursor, 0, UINT64_MAX, 0, &s));
    }
    done = true;
    assert(!pthread_join(thread, NULL));
    kova_sched_obs_destroy(&cursor);
    free(scheduler);
}

static void* run(void* arg) {
    ++*(int*)arg;
    return NULL;
}

static void admission(void) {
    int count = 0;
    keel_sl_sched_t* sched = keel_sl_sched_create_local(1);
    assert(sched);
    KovaExecutionMeter meter = {0};
    kova_execution_set_diagnostic_capacity(0);
    uint64_t missing = kova_execution_missing_count();
    assert(kova_sl_spawn_metered(sched, (uintptr_t)run, &count, NULL, false, &meter));
    assert(!keel_sl_sched_stats(sched).active && !count);
    assert(!keel_sl_sched_spawn(sched, run, &count));
    assert(kova_sl_local_step(sched) == 1 && count == 1);
    kova_meter_init(&meter, 17, 5, 0);
    assert(!kova_sl_spawn_metered(sched, (uintptr_t)run, &count, NULL, false, &meter));
    assert(kova_sl_local_step(sched) == 1 && count == 2);
    assert(kova_execution_missing_count() == missing + 2);
    assert(!keel_sl_sched_stats(sched).active && meter.phase == KOVA_FINISHED);
    keel_sl_sched_destroy(sched);
    kova_execution_set_diagnostic_capacity(1);
    uintptr_t key = (uintptr_t)&count;
    assert(kova_execution_attach_v2(key, NULL, 17, high, KOVA_METER_DIAGNOSTIC) == KOVA_METER_ATTACHED);
    kova_execution_set_diagnostic_capacity(0);
    assert(kova_execution_attached(key, high));
    kova_execution_phase_v2(key, high, KOVA_FINISHED);
    assert(!kova_execution_attached(key, high));
    kova_execution_set_diagnostic_capacity(1);
    assert(kova_execution_attach_v2(key, NULL, 18, high+1, KOVA_METER_DIAGNOSTIC) == KOVA_METER_ATTACHED);
    kova_execution_phase_v2(key, high, KOVA_FINISHED);
    assert(kova_execution_attached(key, high+1));
    kova_execution_phase_v2(key, high+1, KOVA_FINISHED);
    assert(!kova_execution_attached(key, high+1));
    kova_execution_set_diagnostic_capacity(4096);
}

// Stop the real compact channel poll after it returns pending, while its
// task is still ARMING. The main thread must complete the wake before park.
static struct {
    keel_mpmc_chan_t* channel;
    keel_coro_resume_fn_t resume;
    atomic_bool armed, sent;
    int64_t value;
    int32_t status;
} early;

static int32_t intercept(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    KovaExecutionFactsViewV1 facts;
    assert(kova_execution_read(&facts) && facts.task_id);
    frame->resume_fn = early.resume;
    assert(early.resume(frame, ctx) == KEEL_POLL_PENDING);
    early.armed = true;
    while (!early.sent) sched_yield();
    return KEEL_POLL_PENDING;
}

static keel_coro_frame_hdr_t* receive(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)arg;
    (void)out;
    keel_coro_frame_hdr_t* frame = keel_sl_mpmc_chan_recv_wait_init(
        ctx, early.channel, &early.value, NULL, 0, &early.status);
    assert(frame);
    early.resume = frame->resume_fn;
    frame->resume_fn = intercept;
    return frame;
}

static uint64_t channel_pair(uint32_t start, unsigned detail) {
    obs_segment_t* s = obs.writers[0].segments[0];
    unsigned count = 0;
    obs_extension_v3_t first = {0};
    for (uint32_t i = start; i < s->frame.record_count; ++i) {
        unsigned kind = s->records[i].event_kind;
        if (kind != OBS_CHANNEL && kind != OBS_CHANNEL + 1) continue;
        obs_extension_v3_t e = s->ext[i];
        if (!count) first = e;
        assert(kind == OBS_CHANNEL + count && e.detail == detail && s->records[i].arg1 == 1);
        assert(e.op_ticket && e.op_ticket == first.op_ticket &&
               e.resource_incarnation && e.resource_incarnation == first.resource_incarnation);
        ++count;
    }
    assert(count == 2);
    return first.resource_incarnation;
}

// Bind the consumer before enabling producer admission, so neither the
// bootstrap message nor the first measured delivery is a half interval.
static void bind_worker(void* unused) {
    (void)unused;
    assert(!kova_obs_bind_v3(1, NULL));
}

static void* bind_stackless(void* unused) {
    bind_worker(unused);
    return NULL;
}

static void diagnostic_early_wake(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(1, 8);
    assert(sched && !keel_sl_sched_spawn(sched, bind_stackless, NULL));
    assert(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL));
    assert(!kova_obs_bind_v3(0, NULL));
    obs_segment_t* s = obs.writers[0].segments[0];
    uint32_t start = s->frame.record_count;
    keel_mpmc_chan_t* buffered = keel_mpmc_chan_create(1);
    int64_t value = 0;
    assert(buffered && keel_mpmc_chan_try_send(buffered, 37));
    assert(!keel_mpmc_chan_try_send(buffered, 38));
    assert(keel_mpmc_chan_try_recv(buffered, &value) && value == 37);
    keel_mpmc_chan_destroy(buffered);
    uint64_t previous = channel_pair(start, 1);
    start = s->frame.record_count;
    early.channel = keel_mpmc_chan_create(1);
    assert(sched && early.channel && !keel_sl_sched_spawn_frame(sched, receive, NULL, NULL));
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (!early.armed) assert(keel_monotonic_now_ns() < deadline);
    assert(keel_mpmc_chan_try_send(early.channel, 73));
    early.sent = true;
    assert(keel_sl_sched_wait_idle(sched, deadline));
    keel_sl_sched_destroy(sched);
    assert(early.status == 1 && early.value == 73);
    keel_mpmc_chan_destroy(early.channel);
    assert(channel_pair(start, 2) != previous);
}

static void simulated_io(void) {
    keel_io_loop_t* loop = keel_io_loop_create_simulated();
    assert(loop);
    keel_io_result_t result = {3, KEEL_IO_OK};
    keel_iobuf_t* buf = keel_iobuf_alloc(4);
    keel_inflight_io_t* io = keel_io_submit_read(loop, 0, &buf, 0);
    assert(io && !buf);
    uint64_t old = keel_io_inflight_id(io);
    keel_io_cancel_inflight(io);
    assert(keel_io_sim_post_cqe(loop, old, result));
    assert(keel_io_reap_orphans(loop) == 1);
    buf = keel_iobuf_alloc(4);
    io = keel_io_submit_read(loop, 0, &buf, 0);
    assert(io && !buf);
    uint64_t next = keel_io_inflight_id(io);
    assert(next != old && next % 64 == old % 64);
    assert(!keel_io_sim_post_cqe(loop, old, result));
    assert(keel_io_sim_post_cqe(loop, next, result));
    assert(!keel_io_sim_post_cqe(loop, next, result));
    keel_io_reap_orphans(loop);
    assert(!keel_io_await_inflight(io, &result, &buf));
    assert(result.transferred == 3 && keel_iobuf_free(buf));
    assert(keel_io_loop_destroy(loop));
}

static atomic_bool started, release;
static void block_owner(void* unused) {
    (void)unused;
    assert(!kova_obs_bind_v3(1, NULL));
    started = true;
    while (!release) sched_yield();
}
static void discard(void* arg) { ++*(int*)arg; }
static void unexpected(void* arg) { (void)arg; abort(); }

static void mailbox(void) {
    int discarded = 0;
    kova_tpc_group_t* g = kova_tpc_start(1, 8, false);
    assert(g && !kova_tpc_send(g, 0, block_owner, NULL, NULL));
    while (!started) sched_yield();
    assert(!kova_obs_bind_v3(0, NULL));
    assert(!kova_tpc_send(g, 0, discard, NULL, &discarded));
    assert(!kova_tpc_send(g, 0, unexpected, discard, &discarded));
    kova_tpc_cancel_pending(g);
    release = true;
    kova_tpc_shutdown(g);
    assert(kova_tpc_join(g));
    assert(discarded == 2);
    kova_tpc_destroy(g);
}

static void edges(void) {
    obs_identity_v3_t id = obs_task_identity(high, NULL);
    uint16_t delivery = obs_enqueue(id, 11, 2, 1, 123, 42, 1);
    assert(delivery);
    obs_transfer(delivery, 7, 37, 1, 1);
    obs_dequeue(delivery);
    obs_mutex(123, high+1, 81, 1, 0, 0);
    obs_mutex(123, high, 81, 2, 1, 43);
    obs_mutex(123, high+1, 81, 1, 3, 0);
    obs_mutex(123, high, 81, 3, 0, 0);
    obs_mutex(123, high, 81, 3, 3, 0);
    obs_mutex(123, high, 81, 2, 1, 44);
    obs_mutex(123, high, 81, 2, 2, 0);
    obs_episode(OBS_ARENA, 99, high, 1024, 1024, 1);
    obs_episode(OBS_ARENA + 1, 99, high, 0, 1024, 2);
    obs_episode(OBS_CANCEL, 100, high, 1, 0, 2);
    obs_episode(OBS_CANCEL + 1, 100, high, 0, 0, 2);
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(2);
    int64_t v;
    assert(ch && keel_mpmc_chan_try_send(ch, 41) && keel_mpmc_chan_try_recv(ch, &v) && v == 41);
    assert(!keel_mpmc_chan_try_recv(ch, &v));
    keel_mpmc_chan_destroy(ch);
    simulated_io();
}

static void matched_tickets(void) {
    for (unsigned w = 0; w < 2; ++w) {
        obs_segment_t* s = obs.writers[w].segments[0];
        for (unsigned i = 0; i < s->frame.record_count; ++i) {
            unsigned kind = s->records[i].event_kind;
            if (kind == OBS_RETIRE) kind = OBS_LOCK + 1;
            if (kind < OBS_SPAWN || kind > OBS_CANCEL + 1) continue;
            obs_extension_v3_t e = s->ext[i];
            assert(e.flags & OBS_TICKET);
            assert(!!(e.flags & OBS_TERMINAL) == (kind & 1));
            unsigned matches = 0;
            for (unsigned peer = 0; peer < 2; ++peer) {
                obs_segment_t* other = obs.writers[peer].segments[0];
                for (unsigned j = 0; j < other->frame.record_count; ++j) {
                    unsigned k = other->records[j].event_kind;
                    if (k == OBS_RETIRE) k = OBS_LOCK + 1;
                    obs_extension_v3_t b = other->ext[j];
                    if (k == (kind ^ 1) && b.op_ticket == e.op_ticket &&
                        b.resource_incarnation == e.resource_incarnation && b.wait_gen == e.wait_gen)
                        ++matches;
                }
            }
            if (matches != 1)
                fprintf(stderr, "kind %x ticket %llu matches %u\n", kind,
                        (unsigned long long)e.op_ticket, matches);
            assert(matches == 1);
        }
    }
}

static void verify(void) {
    uint32_t pairs = 0;
    unsigned canceled_io = 0, canceled_mail = 0, missing = 0;
    bool full = false, duration = false;
    matched_tickets();
    for (unsigned w = 0; w < 2; ++w) {
        obs_segment_t* s = obs.writers[w].segments[0];
        for (uint32_t i = 0; i < s->frame.record_count; ++i) {
            uint16_t k = s->records[i].event_kind;
            obs_extension_v3_t e = s->ext[i];
            if (k == 0x100f) {
                assert(s->ids[i].task_id64 && s->ids[i].incarnation);
                ++missing;
            }
            if (s->ids[i].task_id64 == high) {
                assert(s->ids[i].token == s->records[i].task_id && s->ids[i].incarnation == high);
                full = true;
            }
            if (k == 0x100c && s->records[i].loc_id == 222)
                duration = s->records[i].arg0 == 80000;
            if (k < OBS_SPAWN || k > OBS_CANCEL+1 || !(k & 1)) continue;
            assert((e.flags & (OBS_TERMINAL|OBS_TICKET)) == (OBS_TERMINAL|OBS_TICKET));
            if (!(e.flags & (OBS_CANCELLED | OBS_WIN))) continue;
            if (e.flags & OBS_CANCELLED) {
                assert(!(e.flags & OBS_WIN));
                if (k == OBS_TPC+1) ++canceled_mail;
                if (k == OBS_IO+1) ++canceled_io;
                continue;
            }
            pairs |= 1u << ((k - OBS_SPAWN) / 2);
        }
    }
    assert(full && duration && missing == 2);
    assert(pairs == (1u << ((OBS_CANCEL - OBS_SPAWN) / 2 + 1)) - 1);
    assert(canceled_io == 1 && canceled_mail == 1);
}

static void heartbeat(void) {
    obs_poll_frame_t outer, inner;
    uint64_t now = keel_monotonic_now_ns();
    obs_poll_enter(&outer, now, 222);
    outer.identity = obs_task_identity(high, NULL);
    obs_live_publish(&outer, now);
    obs_live_sample_t sample;
    unsigned i = 0;
    while (i < OBS_LIVE_CAPACITY && !obs_live_read(i, now+999, &sample)) ++i;
    assert(i < OBS_LIVE_CAPACITY && sample.task_id64 == high && sample.lower_bound_ns == 999);
    obs_poll_enter(&inner, now+10000, 111);
    obs_poll_leave(now+30000, 0);
    assert(obs_live_read(i, now+30001, &sample));
    assert(sample.task_id64 == high && sample.poll_seq == outer.sequence && sample.site_id == 222);
    assert(obs_poll_leave(now+100000, 0) == high);
    assert(!obs_live_read(i, now+100001, &sample));
}

extern void kova_obs_install(uintptr_t, uint32_t);
static kova_obs_record_t legacy[16];
static unsigned records;
static void capture(uintptr_t slot) {
    assert(records < 16);
    legacy[records++] = *(kova_obs_record_t*)slot;
}

static void legacy_bridge(void) {
    void (*callback)(uintptr_t) = capture;
    kova_obs_install((uintptr_t)&callback, 0);
    for (unsigned k = 0x1003; k <= 0x100b; ++k) {
        obs_runtime_event(k, 7, 456, 123, high, 9);
        kova_obs_record_t r = legacy[k - 0x1003];
        assert(r.event_kind == k && r.task_id == 7 && r.loc_id == 456 &&
               r.arg0 == 123 && r.arg1 == high && r.flags == 9);
    }
    obs_poll_frame_t f;
    obs_poll_enter(&f, 1, 123);
    f.identity = obs_task_identity(7, NULL);
    obs_poll_leave(50002, 0);
    assert(records == 11 && legacy[9].event_kind == 0x1001 && legacy[10].event_kind == 0x1002);
    assert(legacy[9].arg1 == legacy[10].arg1 && legacy[10].arg0 == 50001 && legacy[10].task_id == 7);
    uint64_t omitted = obs_poll_omitted();
    kova_obs_install((uintptr_t)&callback, 1);
    obs_poll_enter(&f, 1, 456);
    obs_poll_leave(50001, 0);
    assert(records == 13 && legacy[12].arg0 == 50000 && obs_poll_omitted() == omitted);
    kova_obs_install((uintptr_t)&callback, 0);
    obs_poll_enter(&f, 1, 456);
    obs_poll_leave(2, 0);
    assert(records == 13 && obs_poll_omitted() == omitted + 1);
    kova_obs_install(0, 0);
    obs_poll_enter(&f, 1, 456);
    obs_poll_leave(2, 0);
    assert(records == 13 && obs_poll_omitted() == omitted + 1);
}

static _Thread_local uint64_t live_ticket, last_ticket;
static _Thread_local unsigned completions;
static void episode_record(uint64_t now, uintptr_t record, uintptr_t id, uintptr_t extension) {
    (void)now;
    (void)id;
    unsigned kind = ((kova_obs_record_t*)record)->event_kind;
    if (kind != OBS_ARENA && kind != OBS_ARENA + 1) return;
    uint64_t ticket = ((obs_extension_v3_t*)extension)->op_ticket;
    if (kind == OBS_ARENA) {
        assert(!live_ticket && ticket && ticket != last_ticket);
        live_ticket = ticket;
    } else {
        assert(live_ticket == ticket);
        last_ticket = ticket;
        live_ticket = 0;
        ++completions;
    }
}

typedef struct {
    void (*plain)(uintptr_t);
    void (*timed)(uint64_t, uintptr_t, uintptr_t, uintptr_t);
} episode_sink_t;

static void* collide(void* arg) {
    episode_sink_t sink = {capture, episode_record};
    uint64_t resource = (uintptr_t)arg;
    kova_obs_install((uintptr_t)&sink, 0x80000000u);
    for (unsigned i = 0; i < 20000; ++i) {
        obs_episode(OBS_ARENA, resource, 0, i, 1, 1);
        obs_episode(OBS_ARENA + 1, resource, 0, i, 1, 2);
        assert(!live_ticket);
    }
    assert(completions);
    kova_obs_install(0, 0);
    return NULL;
}

static void interval_retirement(void) {
    pthread_t threads[4];
    for (unsigned i = 0; i < 4; ++i)
        assert(!pthread_create(&threads[i], NULL, collide, (void*)(uintptr_t)(99 + 4096 * i)));
    for (unsigned i = 0; i < 4; ++i) assert(!pthread_join(threads[i], NULL));
    episode_sink_t sink = {capture, episode_record};
    kova_obs_install((uintptr_t)&sink, 0x80000000u);
    obs_episode(OBS_ARENA, 99, 0, 1, 1, 1);
    assert(live_ticket);
    last_ticket = live_ticket;
    live_ticket = 0;
    kova_obs_install(0, 0);
    obs_episode(OBS_ARENA + 1, 99, 0, 0, 1, 2);
    kova_obs_install((uintptr_t)&sink, 0x80000000u);
    obs_episode(OBS_ARENA, 99, 0, 1, 1, 1);
    assert(live_ticket && live_ticket != last_ticket);
    obs_episode(OBS_ARENA + 1, 99, 0, 0, 1, 2);
    assert(!live_ticket && completions == 1);
    kova_obs_install(0, 0);
}

static void nested_spawn(void* arg) {
    keel_ws_sched_t* pool = arg;
    static int count;
    assert(!keel_ws_sched_spawn(pool, discard, &count));
    assert(!keel_ws_sched_spawn(pool, discard, &count));
}

static void destinations(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 4);
    assert(pool && !keel_ws_sched_spawn(pool, bind_worker, NULL));
    assert(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
    assert(!kova_obs_bind_v3(0, NULL));
    assert(!keel_ws_sched_spawn(pool, nested_spawn, pool));
    assert(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
    uint64_t queues[] = {pool->ready.injection.incarnation, pool->ready.workers[0].deque_incarnation};
    assert(queues[0] && queues[1] && queues[0] != queues[1]);
    keel_ws_sched_destroy(pool);
    for (unsigned w = 0; w < 2; ++w) {
        obs_segment_t* s = obs.writers[w].segments[0];
        unsigned count = 0;
        for (unsigned i = 0; i < s->frame.record_count; ++i) {
            if (s->records[i].event_kind != OBS_ENQUEUE) continue;
            assert(s->ext[i].resource_incarnation == queues[w]);
            assert(s->records[i].arg0 == ++count);
        }
        assert(count == w + 1);
    }
}

int main(void) {
    legacy_bridge();
    interval_retirement();
    lifetime();
    assert(kova_replay_wake_decision_v1(0) == 1 && kova_replay_wake_decision_v1(1) == 1);
    assert(kova_replay_wake_decision_v1(2) == 3 && kova_replay_wake_decision_v1(3) == 3);
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=2,
        .slots_per_segment=256, .segments_per_producer=4, .max_readers=1};
    assert(!kova_obs_init_v3(&cfg, 123, NULL));
    mailbox();
    admission();
    edges();
    heartbeat();
    verify();
    kova_obs_ring_test_reset();
    assert(!kova_obs_init_v3(&cfg, 124, NULL));
    diagnostic_early_wake();
    matched_tickets();
    kova_obs_ring_test_reset();
    assert(!kova_obs_init_v3(&cfg, 125, NULL));
    destinations();
    matched_tickets();
    kova_obs_ring_test_reset();
    return 0;
}
