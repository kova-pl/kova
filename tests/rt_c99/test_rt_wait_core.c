#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_sync.h"
#include "kova/runtime/rt_types.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(expr) do { if (!(expr)) fail(__LINE__, #expr); } while (0)

static void fail(int line, const char* expression) {
    fprintf(stderr, "test_rt_wait_core.c:%d: %s\n", line, expression);
    abort();
}

enum { RACES = 256, RING_CAPACITY = 512 };

static uint64_t deadline(void) {
    return keel_monotonic_now_ns() + UINT64_C(5000000000);
}

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    unsigned arrivals;
    unsigned phase;
} rendezvous_t;

static void rendezvous_init(rendezvous_t* barrier) {
    *barrier = (rendezvous_t){0};
    CHECK(keel_os_mutex_init(&barrier->gate));
    CHECK(keel_os_cond_init(&barrier->changed));
}

static void rendezvous(rendezvous_t* barrier, unsigned participants) {
    keel_os_mutex_lock(&barrier->gate);
    unsigned phase = barrier->phase;
    if (++barrier->arrivals == participants) {
        barrier->arrivals = 0;
        ++barrier->phase;
        keel_os_cond_broadcast(&barrier->changed);
    } else {
        uint64_t limit = deadline();
        while (phase == barrier->phase)
            CHECK(keel_os_cond_wait(&barrier->changed, &barrier->gate, limit) ||
                  phase != barrier->phase);
    }
    keel_os_mutex_unlock(&barrier->gate);
}

static void rendezvous_destroy(rendezvous_t* barrier) {
    keel_os_cond_destroy(&barrier->changed);
    keel_os_mutex_destroy(&barrier->gate);
}

static keel_os_thread_t start(keel_os_thread_fn_t function, void* context) {
    keel_os_thread_t thread;
    CHECK(keel_os_thread_start(&thread, function, context));
    return thread;
}

extern int32_t keel_wait_exclusive_try_or_reentrant(void*, uint64_t, uint32_t);

enum { EXCLUSIVE_THREADS = 8 };

typedef struct {
    uint32_t state;
    uint32_t waiters;
    uint64_t owner;
    uint32_t resource;
    uint32_t site;
    uint64_t generation;
    uint64_t ticket;
    uint64_t padding[3];
} exclusive_header_t;

typedef struct {
    rendezvous_t* barrier;
    exclusive_header_t* header;
    uint64_t task;
    int32_t result;
} exclusive_attempt_t;

static void try_exclusive(void* context) {
    exclusive_attempt_t* attempt = context;
    for (unsigned race = 0; race < RACES; ++race) {
        rendezvous(attempt->barrier, EXCLUSIVE_THREADS + 1);
        attempt->result = keel_wait_exclusive_try_or_reentrant(
            attempt->header, attempt->task, (uint32_t)attempt->task);
        if (attempt->result == 1) {
            CHECK(keel_wait_exclusive_try_or_reentrant(attempt->header, attempt->task, 20) == -1);
        }
        rendezvous(attempt->barrier, EXCLUSIVE_THREADS + 1);
    }
}

static void exclusive_contention(void) {
    rendezvous_t barrier;
    rendezvous_init(&barrier);
    _Alignas(64) exclusive_header_t header;
    exclusive_attempt_t attempts[EXCLUSIVE_THREADS];
    keel_os_thread_t threads[EXCLUSIVE_THREADS];
    CHECK(keel_wait_exclusive_try_or_reentrant(NULL, 11, 20) == -1);
    for (unsigned i = 0; i < EXCLUSIVE_THREADS; ++i) {
        attempts[i] = (exclusive_attempt_t){&barrier, &header, 11 + i, -99};
        threads[i] = start(try_exclusive, &attempts[i]);
    }
    for (unsigned race = 0; race < RACES; ++race) {
        header = (exclusive_header_t){.resource = 3, .generation = 7};
        rendezvous(&barrier, EXCLUSIVE_THREADS + 1);
        rendezvous(&barrier, EXCLUSIVE_THREADS + 1);

        uint64_t winner = 0;
        for (unsigned i = 0; i < EXCLUSIVE_THREADS; ++i) {
            if (attempts[i].result == 1) {
                CHECK(winner == 0);
                winner = attempts[i].task;
            } else {
                CHECK(attempts[i].result == 0);
            }
        }
        CHECK(winner != 0);
        CHECK(header.owner == winner && header.site == winner);
        CHECK(header.state == 2 && header.waiters == EXCLUSIVE_THREADS - 1);
        CHECK(header.ticket >= 11 && header.ticket < 11 + EXCLUSIVE_THREADS && header.ticket != winner);
        CHECK(header.resource == 3 && header.generation == 7);
    }
    for (unsigned i = 0; i < EXCLUSIVE_THREADS; ++i) keel_os_thread_join(threads[i]);

    uint64_t previous_waiter = header.ticket;
    header.state = 0;
    CHECK(keel_wait_exclusive_try_or_reentrant(&header, previous_waiter, 21) == 1);
    CHECK(header.owner == previous_waiter && header.site == 21);
    rendezvous_destroy(&barrier);
}

typedef struct {
    keel_obs_stub_t* stub;
    uint32_t site;
    unsigned observed;
    unsigned dropped;
} event_ring_t;

typedef struct {
    event_ring_t waits;
    event_ring_t ownership;
    rendezvous_t* on_park;
    unsigned park_participants;
} observations_t;

static uint64_t capture_clock(void* context) {
    (void)context;
    return 100;
}

static event_ring_t capture(uint32_t site, bool full) {
    keel_obs_config_t config = {
        .worker_count = 1,
        .ring_capacity = RING_CAPACITY,
        .attempts_per_worker = 2 * RING_CAPACITY,
        .page_units_per_worker = RING_CAPACITY,
        .probe_units = 8,
        .soft_pressure = 2,
        .hard_pressure = 4,
        .max_ttl_ns = 1000,
        .budget_window_ns = 10,
        .cooldown_ns = 100,
        .probe_window_ns = 20,
        .clock = capture_clock,
    };
    config.auth.token[0] = 1;
    config.auth.build_id[0] = 1;
    keel_obs_stub_t* stub = keel_obs_init(&config);
    CHECK(stub);

    keel_obs_payload_t message = {0};
    message.open.auth = config.auth;
    message.open.idempotency_key[0] = 1;
    message.open.ttl_ns = 500;
    message.open.site_id = site;
    message.open.count = 2;
    message.open.plan[0] = (keel_obs_pred_insn_t){.op = KEEL_OBS_PRED_CONST_I64, .imm = 1};
    message.open.plan[1] = (keel_obs_pred_insn_t){.op = KEEL_OBS_PRED_RET};
    uint32_t bytes = offsetof(keel_obs_open_req_t, plan) + 2 * sizeof(keel_obs_pred_insn_t);
    CHECK(keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &message, &bytes) == KEEL_OBS_OK);
    if (full) {
        keel_obs_event_rec_t filler = {.site_id = site};
        for (unsigned i = 0; i < RING_CAPACITY; ++i)
            CHECK(keel_obs_emit(stub, 0, filler) == KEEL_OBS_EMIT_RECORDED);
        CHECK(keel_obs_emit(stub, 0, filler) == KEEL_OBS_EMIT_DROPPED);
    }
    return (event_ring_t){.stub = stub, .site = site};
}

static void record_wait(void* context, uint16_t kind, keel_wait_identity_t id) {
    observations_t* obs = context;
    CHECK(kind == KEEL_WAIT_OBS_PARK || kind == KEEL_WAIT_OBS_IO_SUBMIT);
    CHECK(id.wait_token != 0);
    event_ring_t* ring = &obs->waits;
    if (kind == KEEL_WAIT_OBS_IO_SUBMIT) {
        CHECK(id.resource_gen && id.in_flight_op_id);
        ring = &obs->ownership;
    }
    keel_obs_emit_result_t result = keel_obs_emit(ring->stub, 0, (keel_obs_event_rec_t){
        .site_id = ring->site, .entity_id = id.wait_token, .request_tag = id.in_flight_op_id,
    });
    CHECK(result == KEEL_OBS_EMIT_RECORDED || result == KEEL_OBS_EMIT_DROPPED);
    ++ring->observed;
    if (result == KEEL_OBS_EMIT_DROPPED) ++ring->dropped;
    if (kind == KEEL_WAIT_OBS_PARK && obs->on_park)
        rendezvous(obs->on_park, obs->park_participants);
}

typedef struct {
    rendezvous_t begin;
    rendezvous_t finished;
    keel_wait_op_t op;
    _Atomic unsigned winners;
} wake_race_t;

static void duplicate_deliver(void* context) {
    wake_race_t* race = context;
    for (unsigned i = 0; i < RACES; ++i) {
        rendezvous(&race->begin, 3);
        if (keel_wait_op_try_complete(&race->op, KEEL_WAIT_COMPLETED, 7, 91))
            atomic_fetch_add_explicit(&race->winners, 1, memory_order_relaxed);
        rendezvous(&race->finished, 3);
    }
}

static void wake_before_park_and_duplicate_wake(observations_t* obs) {
    wake_race_t race;
    atomic_init(&race.winners, 0);
    rendezvous_init(&race.begin);
    rendezvous_init(&race.finished);
    keel_os_thread_t first = start(duplicate_deliver, &race);
    keel_os_thread_t second = start(duplicate_deliver, &race);
    for (unsigned i = 0; i < RACES; ++i) {
        unsigned before = obs->waits.observed;
        CHECK(keel_wait_op_init(&race.op));
        rendezvous(&race.begin, 3);
        /* Odd episodes race against park. Even episodes complete both
         * deliveries before the conditional park is attempted. */
        if (!(i & 1)) rendezvous(&race.finished, 3);
        CHECK(keel_wait_op_park(&race.op, deadline()) == KEEL_WAIT_COMPLETED);
        if (i & 1) rendezvous(&race.finished, 3);
        CHECK(obs->waits.observed - before <= (i & 1));
        CHECK(race.op.winning_arm == 7 && race.op.result == 91);
        CHECK(atomic_load_explicit(&race.winners, memory_order_relaxed) == i + 1);
        keel_wait_op_destroy(&race.op);
    }
    keel_os_thread_join(first);
    keel_os_thread_join(second);
    rendezvous_destroy(&race.begin);
    rendezvous_destroy(&race.finished);
}

typedef struct {
    rendezvous_t begin;
    rendezvous_t finished;
    keel_semaphore_t semaphore;
    keel_cancel_source_t cancel;
} permit_race_t;

static void cancel_permit_wait(void* context) {
    permit_race_t* race = context;
    for (unsigned i = 0; i < RACES; ++i) {
        rendezvous(&race->begin, 3);
        keel_cancel_source_cancel(&race->cancel);
        rendezvous(&race->finished, 3);
    }
}

static void deliver_permit(void* context) {
    permit_race_t* race = context;
    for (unsigned i = 0; i < RACES; ++i) {
        rendezvous(&race->begin, 3);
        keel_semaphore_release(&race->semaphore);
        rendezvous(&race->finished, 3);
    }
}

static void cancel_delivery_conserves_permits(observations_t* obs) {
    permit_race_t race;
    rendezvous_init(&race.begin);
    rendezvous_init(&race.finished);
    keel_os_thread_t canceler = start(cancel_permit_wait, &race);
    keel_os_thread_t delivery = start(deliver_permit, &race);
    unsigned before = obs->waits.observed;
    for (unsigned i = 0; i < RACES; ++i) {
        keel_semaphore_init(&race.semaphore, 0);
        keel_cancel_source_init(&race.cancel);
        obs->on_park = &race.begin;
        obs->park_participants = 3;
        int32_t outcome = keel_semaphore_acquire_wait(&race.semaphore,
            keel_cancel_source_token(&race.cancel), (int64_t)deadline());
        obs->on_park = NULL;
        rendezvous(&race.finished, 3);
        CHECK(outcome == KEEL_WAIT_OK || outcome == KEEL_SYNC_WAIT_CANCELED);
        unsigned delivered = outcome == KEEL_WAIT_OK;
        unsigned remaining = keel_semaphore_try_acquire(&race.semaphore);
        CHECK(delivered + remaining == 1 && !keel_semaphore_try_acquire(&race.semaphore));
    }
    CHECK(obs->waits.observed - before == RACES);
    keel_os_thread_join(canceler);
    keel_os_thread_join(delivery);
    rendezvous_destroy(&race.begin);
    rendezvous_destroy(&race.finished);
}

static void stale_triple_does_not_wake(void) {
    keel_wait_slot_core_t slot = {0};
    CHECK(keel_wait_core_init(&slot, 5, 7, 9));
    CHECK(keel_wait_core_park(&slot, 5, 7, 9) == KEEL_WAIT_CORE_PARKED);
    CHECK(keel_wait_core_cancel(&slot, 5, 7, 9) == 1);
    CHECK(!keel_wait_core_init(&slot, 5, 7, 10));
    CHECK(!keel_wait_core_complete_io(&slot, 5, 7, 10));
    CHECK(!keel_wait_core_complete_io(&slot, 6, 7, 9));
    CHECK(!keel_wait_core_complete_io(&slot, 5, 8, 9));
    CHECK(keel_wait_core_complete_io(&slot, 5, 7, 9) == KEEL_WAIT_IO_QUIESCED);
    CHECK(keel_wait_core_state(&slot, 5, 7, 9) == KEEL_WAIT_CORE_CANCELED);
    CHECK(!keel_wait_core_complete_io(&slot, 5, 7, 9));

    CHECK(keel_wait_core_init(&slot, 5, 7, 10));
    CHECK(keel_wait_core_park(&slot, 5, 7, 10) == KEEL_WAIT_CORE_PARKED);
    CHECK(!keel_wait_core_complete_io(&slot, 5, 7, 9));
    CHECK(keel_wait_core_state(&slot, 5, 7, 10) == KEEL_WAIT_CORE_PARKED);
    CHECK(keel_wait_core_complete_io(&slot, 5, 7, 10) == KEEL_WAIT_IO_DELIVER);
    CHECK(!keel_wait_core_complete_io(&slot, 5, 7, 10));
}

typedef struct {
    keel_io_loop_t* loop;
    rendezvous_t parked;
    uint64_t retired_id;
    uint64_t current_id;
} io_race_t;

static void deliver_reused_slot(void* context) {
    io_race_t* race = context;
    rendezvous(&race->parked, 2);
    CHECK(!keel_io_sim_post_cqe(race->loop, race->retired_id, (keel_io_result_t){1, KEEL_IO_OK}));
    CHECK(!keel_io_reap_orphans(race->loop));
    CHECK(keel_io_sim_post_cqe(race->loop, race->current_id, (keel_io_result_t){2, KEEL_IO_OK}));
    CHECK(!keel_io_reap_orphans(race->loop));
}

static void canceled_io_drains_silently(observations_t* obs) {
    size_t live = keel_iobuf_live_count();
    io_race_t race = {.loop = keel_io_loop_create_simulated()};
    CHECK(race.loop);
    rendezvous_init(&race.parked);

    keel_iobuf_t* buf = keel_iobuf_alloc(4);
    CHECK(buf);
    keel_inflight_io_t* old = keel_io_submit_read(race.loop, -1, &buf, 0);
    CHECK(old && !buf);
    race.retired_id = keel_io_inflight_id(old);
    keel_io_cancel_inflight(old);
    CHECK(keel_io_orphan_count(race.loop) == 1 && keel_iobuf_live_count() == live + 1);
    CHECK(!keel_io_reap_orphans(race.loop));
    CHECK(keel_io_sim_post_cqe(race.loop, race.retired_id, (keel_io_result_t){0, KEEL_IO_CANCELED}));
    CHECK(keel_io_reap_orphans(race.loop) == 1 && keel_iobuf_live_count() == live);

    buf = keel_iobuf_alloc(4);
    CHECK(buf);
    keel_inflight_io_t* current = keel_io_submit_read(race.loop, -1, &buf, 0);
    CHECK(current && !buf);
    race.current_id = keel_io_inflight_id(current);
    CHECK(race.current_id != race.retired_id);
    keel_os_thread_t backend = start(deliver_reused_slot, &race);
    obs->on_park = &race.parked;
    obs->park_participants = 2;
    keel_io_result_t result;
    CHECK(keel_io_await_inflight(current, &result, &buf) == KEEL_IO_OK);
    obs->on_park = NULL;
    keel_os_thread_join(backend);
    CHECK(result.transferred == 2 && result.error == KEEL_IO_OK && buf);
    CHECK(keel_iobuf_free(buf));
    CHECK(keel_io_loop_destroy(race.loop) && keel_iobuf_live_count() == live);
    rendezvous_destroy(&race.parked);
}

typedef struct {
    keel_cancel_source_t cancel;
    keel_semaphore_t semaphore;
    keel_io_loop_t* loop;
    uint64_t orphan_id;
    keel_iobuf_t* to_release;
    keel_completion_t release_holders;
    bool waiter_done;
    bool cleanup_done;
    unsigned reserve_holders_done;
} cleanup_chain_t;

static void wait_for_cancel(void* context) {
    cleanup_chain_t* chain = context;
    CHECK(keel_semaphore_acquire_wait(&chain->semaphore, keel_cancel_source_token(&chain->cancel),
        (int64_t)deadline()) == KEEL_SYNC_WAIT_CANCELED);
    chain->waiter_done = true;
}

static void run_production_cleanup(void* context) {
    cleanup_chain_t* chain = context;
    CHECK(!chain->waiter_done && !chain->reserve_holders_done);
    keel_cancel_source_cancel(&chain->cancel);
    CHECK(keel_io_sim_post_cqe(chain->loop, chain->orphan_id, (keel_io_result_t){0, KEEL_IO_CANCELED}));
    CHECK(keel_io_reap_orphans(chain->loop) == 1);
    CHECK(keel_io_orphan_count(chain->loop) == 0);
    CHECK(keel_iobuf_free(chain->to_release));
    chain->cleanup_done = true;
    keel_completion_signal(&chain->release_holders);
}

static void finish_reserve_holder(void* context) {
    cleanup_chain_t* chain = context;
    CHECK(!chain->cleanup_done);
    CHECK(keel_completion_wait(&chain->release_holders, NULL, deadline()) == KEEL_WAIT_OK);
    CHECK(chain->cleanup_done);
    ++chain->reserve_holders_done;
}

static void cleanup_overload(void) {
    size_t live = keel_iobuf_live_count();
    keel_local_sched_t* scheduler = keel_local_sched_create(2);
    CHECK(scheduler);
    for (unsigned pass = 0; pass < 2; ++pass) {
        cleanup_chain_t chain = {.loop = keel_io_loop_create_simulated(), .to_release = keel_iobuf_alloc(4)};
        keel_iobuf_t* buf = keel_iobuf_alloc(4);
        CHECK(chain.loop && chain.to_release && buf);
        keel_inflight_io_t* pending = keel_io_submit_read(chain.loop, -1, &buf, 0);
        CHECK(pending && !buf);
        chain.orphan_id = keel_io_inflight_id(pending);
        keel_io_cancel_inflight(pending);
        CHECK(keel_io_orphan_count(chain.loop) == 1);

        keel_cancel_source_init(&chain.cancel);
        keel_completion_init(&chain.release_holders);
        keel_semaphore_init(&chain.semaphore, 0);
        CHECK(keel_local_sched_spawn(scheduler, wait_for_cancel, &chain) == KEEL_SPAWN_OK);
        CHECK(keel_local_sched_spawn(scheduler, run_production_cleanup, &chain) == KEEL_SPAWN_OK);
        if (pass) {
            /* Priority holders park with all lanes occupied until production cleanup finishes. */
            keel_local_sched_run_cleanup(scheduler, KEEL_CLEANUP_CANCEL_PROPAGATION, finish_reserve_holder, &chain);
            keel_local_sched_run_cleanup(scheduler, KEEL_CLEANUP_IO_DRAIN, finish_reserve_holder, &chain);
            keel_local_sched_run_cleanup(scheduler, KEEL_CLEANUP_RESOURCE_RELEASE, finish_reserve_holder, &chain);
        }
        CHECK(keel_local_sched_stats(scheduler).active_tasks == 2 + pass * 3);
        CHECK(keel_local_sched_spawn(scheduler, wait_for_cancel, &chain) == KEEL_SPAWN_OVERLOADED);
        CHECK(keel_local_sched_wait_idle(scheduler, deadline()));
        CHECK(chain.waiter_done && chain.cleanup_done && chain.reserve_holders_done == pass * 3);
        CHECK(keel_local_sched_stats(scheduler).active_tasks == 0);
        CHECK(keel_io_loop_destroy(chain.loop) && keel_iobuf_live_count() == live);
    }
    keel_local_sched_destroy(scheduler);
}

static void run_races(bool full) {
    observations_t obs = {
        .waits = capture(KEEL_OBS_TASK_PARK, full),
        .ownership = capture(KEEL_OBS_IO_SUBMIT, full),
    };
    keel_wait_obs_set_thread_sink(record_wait, &obs);
    keel_semaphore_t available;
    keel_semaphore_init(&available, 1);
    CHECK(keel_semaphore_acquire_wait(&available, NULL, (int64_t)deadline()) == KEEL_WAIT_OK);
    CHECK(!obs.waits.observed && !obs.ownership.observed);

    wake_before_park_and_duplicate_wake(&obs);
    cancel_delivery_conserves_permits(&obs);
    stale_triple_does_not_wake();
    canceled_io_drains_silently(&obs);
    cleanup_overload();

    CHECK(obs.waits.observed >= RACES + 1 && obs.ownership.observed == 4);
    CHECK(obs.waits.dropped == (full ? obs.waits.observed : 0));
    CHECK(obs.ownership.dropped == (full ? obs.ownership.observed : 0));
    keel_wait_obs_set_thread_sink(NULL, NULL);
    keel_obs_destroy(obs.waits.stub);
    keel_obs_destroy(obs.ownership.stub);
}

static void mpmc_direct_commit_empty_waker_retires_waiter(void) {
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(2);
    CHECK(ch != NULL);
    keel_wait_op_t op;
    CHECK(keel_wait_op_init(&op));
    keel_carrier_wait_node_t node = {0};
    int64_t received = 0;
    keel_wait_status_t status = KEEL_WAIT_OK;
    CHECK(!keel_mpmc_chan_wait_op_arm_recv(ch, &op, &node, &received, &status));
    CHECK(keel_mpmc_chan_try_send(ch, 12345));
    CHECK(received == 12345);
    CHECK(keel_wait_op_outcome(&op) == KEEL_WAIT_OK);
    int64_t extra = 0;
    CHECK(!keel_mpmc_chan_try_recv(ch, &extra));
    keel_mpmc_chan_wait_op_cancel_recv(ch, &op, &node);
    keel_wait_op_destroy(&op);
    keel_mpmc_chan_destroy(ch);
}

static void c_abi_null_guards(void) {
    int64_t sel = keel_abi_select_create(1);
    CHECK(sel != 0);
    CHECK(keel_abi_select_wait_fair(sel, NULL) == -1);
    uint64_t cursor = 0;
    CHECK(keel_abi_select_wait_fair(0, &cursor) == -1);
    CHECK(cursor == 0);
    keel_abi_select_destroy(sel);

    keel_vscope_cancel(NULL);
    CHECK(keel_vscope_join(NULL) == -1);
    int64_t err = keel_vthread_scope_join_error(0);
    CHECK(err != 0);
    const char* code = keel_cold_err_code((keel_cold_err_t)err);
    CHECK(code != NULL && strcmp(code, "TASK_FAILED") == 0);
    keel_cold_err_free((keel_cold_err_t)err);
}

int main(void) {
    exclusive_contention();
    run_races(false);
    run_races(true);
    mpmc_direct_commit_empty_waker_retires_waiter();
    c_abi_null_guards();
    return 0;
}
