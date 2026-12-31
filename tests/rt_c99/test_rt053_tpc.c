#include "rt_sched_tpc.h"
#include "kova/runtime/rt_conc.h"
#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#ifndef _WIN32
#include <sys/socket.h>
#include <unistd.h>
#endif

static unsigned calls;
static uint64_t now;
static uint64_t clock_ns(void) { return now; }
static void record(void* payload) {
    ++calls;
    now += (uintptr_t)payload;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    unsigned step;
} receiver_t;

static int64_t channel, slot, result;
static atomic_bool receiving, received;
static atomic_uint signals;

static bool signal_owner(keel_reactor_t* reactor) {
    atomic_fetch_add(&signals, 1);
    return kova_reactor_local_signal(reactor);
}

static int32_t read_channel(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    assert(kova_tpc_current_id() == 0);
    if (!((receiver_t*)hdr)->step++) {
        assert(keel_sl_chan_recv_init(ctx, channel, slot, &result));
        atomic_store(&receiving, true);
        return KEEL_POLL_TAILCALL;
    }
    assert(result == KEEL_WAIT_OK && keel_vthread_slot_value(slot) == 73);
    atomic_store(&received, true);
    hdr->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t drop(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, hdr, hdr->async_hdr.frame_size, hdr->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    uint32_t flags = 0;
    receiver_t* frame = keel_task_frame_alloc(ctx, sizeof(*frame), &flags);
    assert(frame);
    *frame = (receiver_t){0};
    keel_coro_frame_link(ctx, &frame->hdr, read_channel, drop, "local.channel", sizeof(*frame), flags);
    return &frame->hdr;
}

static void launch(void* unused) {
    assert(!keel_vthread_spawn_stackless_frame(kova_tpc_local_manager(), init, NULL, NULL));
}

static void channel_wake(void) {
    channel = keel_vthread_chan_create(1);
    slot = keel_vthread_slot_create();
    kova_tpc_group_t* g = kova_tpc_start_with_signal(1, 1, false, signal_owner);
    assert(g && !kova_tpc_send(g, 0, launch, NULL, NULL));
    while (!atomic_load(&receiving) || !kova_tpc_waiting(kova_tpc_endpoint(g, 0)))
        keel_wait_spin_yield();
    unsigned before = atomic_load(&signals);
    assert(keel_vthread_chan_send(channel, 73) == KEEL_WAIT_OK);
    while (!atomic_load(&received)) keel_wait_spin_yield();
    assert(atomic_load(&signals) > before);
    assert(kova_tpc_join(g));
    kova_tpc_destroy(g);
    keel_vthread_chan_destroy(channel);
    keel_vthread_slot_destroy(slot);
}

extern int32_t kova_vthread_prepare_native(int64_t, keel_coro_fn_t, void*, void**);

static _Atomic int64_t carrier_manager;
static atomic_uint native_calls;

static void capture_manager(void* unused) {
    atomic_store(&carrier_manager, kova_tpc_local_manager());
}

static void native_task(void* unused) {
    assert(kova_tpc_current_id() == 0);
    atomic_fetch_add(&native_calls, 1);
}

static void native_wake(void) {
    kova_tpc_group_t* g = kova_tpc_start_with_signal(1, 1, false, signal_owner);
    assert(g && !kova_tpc_send(g, 0, capture_manager, NULL, NULL));
    keel_sched_tpc_t* endpoint = kova_tpc_endpoint(g, 0);
    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load(&carrier_manager)) {
        assert(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    int64_t manager = atomic_load(&carrier_manager);
    for (unsigned i = 0; i < 2; ++i) {
        void* reservation = NULL;
        if (i) assert(!kova_vthread_prepare_native(manager, native_task, NULL, &reservation));
        while (!kova_tpc_waiting(endpoint)) {
            assert(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
        unsigned before = atomic_load(&signals);
        if (i) keel_sched_commit_spawn(reservation);
        else assert(!keel_vthread_spawn_native(manager, native_task, NULL));
        assert(atomic_load(&signals) > before);
        while (atomic_load(&native_calls) != i + 1) {
            assert(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
    }
    assert(kova_tpc_join(g));
    kova_tpc_destroy(g);
}

static atomic_bool entered, unbinding, returned;
static atomic_uint forwards;

static void held_wake(void* handle) {
    assert(handle);
    atomic_fetch_add(&forwards, 1);
    atomic_store(&entered, true);
    while (!atomic_load(&unbinding)) keel_wait_spin_yield();
    atomic_store(&returned, true);
}

static void notify(void* handle) {
    kova_sl_local_submitted(handle);
}

static void endpoint_lifetime(void) {
    keel_sl_sched_t* sl = keel_sl_sched_create_local(1);
    assert(sl && kova_sl_local_next_deadline(sl) == UINT64_MAX);
    assert(kova_sl_local_bind_wake(sl, held_wake, sl));
    assert(!kova_sl_local_bind_wake(sl, held_wake, sl));
    keel_os_thread_t producer;
    assert(keel_os_thread_start(&producer, notify, sl));
    while (!atomic_load(&entered)) keel_wait_spin_yield();
    atomic_store(&unbinding, true);
    kova_sl_local_unbind_wake(sl);
    assert(atomic_load(&returned));
    keel_os_thread_join(producer);
    notify(sl);
    assert(atomic_load(&forwards) == 1);
    keel_sl_sched_destroy(sl);
}

static void completed_ok(void* arg, keel_io_err_t status) {
    assert(status == KEEL_IO_OK);
    ++*(unsigned*)arg;
}

static unsigned canceled_count;

static void canceled_in_order(void* arg, keel_io_err_t status) {
    assert(status == KEEL_IO_CANCELED);
    assert((uintptr_t)arg == canceled_count);
    ++canceled_count;
}

static void cancellation_fifo(void) {
    enum { TOTAL = 160 };
    keel_reactor_t* r = kova_reactor_local_create();
    assert(r);
    keel_cancel_state_t cancel[TOTAL];
    keel_reactor_timer_t* timers[TOTAL];
    for (uintptr_t i = 0; i < TOTAL; ++i) {
        keel_cancel_init(cancel+i, NULL, 0);
        assert(!keel_reactor_sleep_async(r, 60000000000ULL, cancel+i,
                                         canceled_in_order, (void*)i, timers+i));
        assert(timers[i]);
        keel_cancel_trigger(cancel+i);
        // Keep an older suffix pending as each new burst arrives.
        if ((i+1) % 40 == 0) {
            assert(kova_reactor_local_turn(r, 0));
            assert(canceled_count == (i+1) / 40 * 32);
        }
    }
    assert(kova_reactor_local_turn(r, 0));
    assert(canceled_count == TOTAL);
    for (unsigned i = 0; i < TOTAL; ++i) keel_reactor_timer_release(timers[i]);
    keel_reactor_destroy(r);
}

static void bounded_expiry(void) {
    keel_reactor_t* r = kova_reactor_local_create();
    assert(r);
    unsigned count = 0;
    keel_reactor_timer_t* timers[96];
    for (unsigned i = 0; i < 96; ++i) {
        assert(!keel_reactor_sleep_async(r, 1000000, NULL, completed_ok, &count, timers+i));
        assert(timers[i]);
    }
    uint64_t end = keel_monotonic_now_ns() + 1000000;
    while (keel_monotonic_now_ns() < end) keel_wait_spin_yield();
    // Both the pre-poll and post-poll passes have a 32-entry limit.
    assert(kova_reactor_local_turn(r, 0));
    assert(count <= 64);
    while (count < 96) {
        assert(keel_monotonic_now_ns() < end + 5000000000ULL);
        assert(kova_reactor_local_turn(r, 0));
    }
    for (unsigned i = 0; i < 96; ++i) keel_reactor_timer_release(timers[i]);
    keel_reactor_destroy(r);
}

#ifndef _WIN32
static void timed_out(void* arg, keel_io_err_t status) {
    assert(status == KEEL_IO_WOULD_BLOCK);
    ++*(unsigned*)arg;
}

static void deadline_before_readiness(void) {
    int pair[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    keel_reactor_t* r = kova_reactor_local_create();
    assert(r);
    unsigned count = 0, timeouts = 0, ready = 0;
    keel_reactor_timer_t* timers[96];
    for (unsigned i = 0; i < 96; ++i) {
        assert(!keel_reactor_sleep_async(r, 1000000, NULL, completed_ok, &count, timers+i));
        assert(timers[i]);
    }
    uint64_t deadline = keel_monotonic_now_ns() + 2000000;
    assert(!keel_reactor_watch_fd_async(r, pair[0], KEEL_REACTOR_READ, deadline, timed_out, &timeouts));
    assert(!keel_reactor_watch_fd_async(r, pair[0], KEEL_REACTOR_READ, 0, completed_ok, &ready));
    assert(write(pair[1], "x", 1) == 1);
    assert(!timeouts && !ready);
    while (keel_monotonic_now_ns() < deadline) keel_wait_spin_yield();
    while (count < 96 || !timeouts || !ready) {
        assert(keel_monotonic_now_ns() < deadline + 5000000000ULL);
        assert(kova_reactor_local_turn(r, 0));
    }
    assert(timeouts == 1 && ready == 1);
    for (unsigned i = 0; i < 96; ++i) keel_reactor_timer_release(timers[i]);
    assert(!keel_reactor_close_fd(r, pair[0]));
    close(pair[1]);
    keel_reactor_destroy(r);
}
#endif

int main(void) {
    int64_t manager = keel_vthread_local_create(4);
    assert(manager && kova_vthread_next_deadline(manager) == UINT64_MAX);
    assert(!keel_vthread_spawn_native(manager, record, NULL));
    assert(kova_vthread_next_deadline(manager) == 0);
    assert(kova_vthread_pump_until(manager, 32, keel_monotonic_now_ns()) == 0);
    assert(!calls);
    assert(keel_vthread_pump(manager, 1) == 1 && calls == 1);
    assert(kova_vthread_next_deadline(manager) == UINT64_MAX);
    keel_vthread_destroy(manager);

    keel_local_sched_t* owner = keel_local_sched_create(4);
    keel_sched_tpc_t* shard = kova_sched_shard_create(owner, 0);
    assert(shard);
#ifdef KOVA_RT_TEST_HOOKS
    kova_tpc_set_clock(clock_ns);
#endif
    calls = 0;
    now = 1;
    for (unsigned i = 0; i < 70; ++i)
        assert(kova_sched_shard_submit(shard, record, (void*)(uintptr_t)(i < 2 ? 11000 : 0)));
    assert(kova_sched_shard_drive(shard, 1) == 1);
#ifdef KOVA_RT_TEST_HOOKS
    assert(calls == 2);
    assert(kova_sched_shard_drive(shard, 1) == 1);
    assert(calls == 34);
    kova_tpc_set_clock(NULL);
#else
    assert(calls <= 32);
#endif
    kova_sched_shard_close(shard);
    assert(calls == 70);
    kova_tpc_release_endpoint(shard);
    keel_local_sched_destroy(owner);
    cancellation_fifo();
    bounded_expiry();
#ifndef _WIN32
    deadline_before_readiness();
#endif
    endpoint_lifetime();
    native_wake();
    channel_wake();
    puts("manager deadline, legacy pump and bounded mail turns passed");
}
