#include "rt_sched_sysmon.h"
#include "kova/runtime/rt_sync.h"
#include <stdlib.h>
#include <stdio.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d\n", __LINE__); abort(); } } while (0)

int64_t kova_vthread_isolated_with_options(int64_t, int64_t, uintptr_t);
keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t*, size_t);

typedef struct {
    void (*resume)(void*);
    void (*destroy)(void*);
    keel_os_thread_id_t owner;
    unsigned polls;
} frame_t;

static atomic_bool blocked, release, dropped;
static atomic_bool yielding, submitted, served;
static uint64_t until;

static void block_owner(void* arg) {
    (void)arg;
    atomic_store(&blocked, true);
    while (!atomic_load(&release)) CHECK(keel_monotonic_now_ns() < until);
}

static void sentinel(void* arg) {
    frame_t* frame = arg;
    CHECK(kova_running_spare && keel_os_thread_is_current(frame->owner));
    CHECK(!atomic_load(&release) && !atomic_exchange(&served, true));
}

static void step(void* arg) {
    frame_t* frame = arg;
    CHECK(kova_running_spare);
    if (!frame->polls) {
        frame->owner = keel_os_thread_id();
        keel_sl_pin_current();
    }
    CHECK(keel_os_thread_is_current(frame->owner));
    if (++frame->polls == 1) {
        CHECK(keel_sl_sleep_arm(15000000) == 0);
        return;
    }
    if (frame->polls == 2) {
        atomic_store(&yielding, true);
        while (!atomic_load(&submitted)) CHECK(keel_monotonic_now_ns() < until);
    }
    if (atomic_load(&served)) frame->resume = NULL;
    else {
        CHECK(frame->polls <= 1 + 8);
        CHECK(keel_sl_yield_arm() == 1);
    }
}

static void drop_frame(void* arg) {
    frame_t* frame = arg;
    CHECK(keel_os_thread_is_current(frame->owner));
    CHECK(!atomic_exchange(&dropped, true));
}

static void* entry(void* arg) { return arg; }

static void test_yielding_pin(void) {
    keel_sched_options_t options = {.compensation_limit = 1, .flags = 1};
    int64_t manager = kova_vthread_isolated_with_options(1, 4, (uintptr_t)&options);
    CHECK(manager);
    until = keel_monotonic_now_ns() + 3000000000;
    CHECK(!keel_vthread_spawn_native(manager, block_owner, NULL));
    while (!atomic_load(&blocked)) CHECK(keel_monotonic_now_ns() < until);
    frame_t frame = {.resume = step, .destroy = drop_frame};
    CHECK(!keel_vthread_spawn_stackless(manager, entry, &frame));
    while (!atomic_load(&yielding)) CHECK(keel_monotonic_now_ns() < until);
    CHECK(!keel_vthread_spawn_native(manager, sentinel, &frame));
    atomic_store(&submitted, true);
    while (!atomic_load(&dropped)) CHECK(keel_monotonic_now_ns() < until);
    atomic_store(&release, true);
    CHECK(keel_vthread_join(manager, (int64_t)until));
    keel_vthread_destroy(manager);
    CHECK(atomic_load(&served) && frame.polls >= 3);
}

static atomic_bool sleeping;
static keel_os_thread_id_t cleanup_owner;

static int32_t park_frame(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)frame;
    ctx->park_kind = KEEL_SL_PARK_TIMER;
    ctx->park_deadline_ns = keel_monotonic_now_ns() + 60000000000ULL;
    CHECK(!atomic_exchange(&sleeping, true));
    return KEEL_POLL_PENDING;
}

static int32_t cancel_frame(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    keel_sl_task_layout_t* task = ctx->sched_task_view;
    CHECK(frame->flags & KEEL_CORO_HDR_CANCELLING);
    CHECK(kova_running_spare && !kova_sched_active_worker());
    if (++frame->state == 1) {
        CHECK(!task->run.pin);
        cleanup_owner = keel_os_thread_id();
        keel_sl_pin_current();
        /* Recover the worker while cleanup sleeps past the quiet period. */
        atomic_store(&release, true);
        ctx->park_kind = KEEL_SL_PARK_TIMER;
        ctx->park_deadline_ns = keel_monotonic_now_ns() + 3 * KOVA_STALL_NS;
        return KEEL_POLL_PENDING;
    }
    CHECK(keel_os_thread_is_current(cleanup_owner));
    CHECK(task->run.pin == (uintptr_t)kova_running_spare->physical);
    if (frame->state == 2) {
        keel_sl_pin_current();
        return KEEL_POLL_PENDING;
    }
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init_frame(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    keel_coro_frame_link(ctx, arg, park_frame, cancel_frame, "cancel_pin",
                         sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static void wait_for_retirement(keel_ws_sched_t* pool) {
    keel_sched_sysmon_t* monitor = pool->ready.sysmon;
    while (!atomic_load(&monitor->peak) || atomic_load(&monitor->active))
        CHECK(keel_monotonic_now_ns() < until);
}

static void test_cancel_pin(void) {
    until = keel_monotonic_now_ns() + 3000000000;
    atomic_store(&blocked, false);
    atomic_store(&release, false);
    keel_sched_options_t options = {.compensation_limit = 1, .flags = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 4, &options);
    CHECK(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 4);
    keel_coro_frame_hdr_t frame = {0};
    CHECK(sl && !keel_sl_sched_spawn_frame(sl, init_frame, &frame, NULL));
    while (!atomic_load(&sleeping)) CHECK(keel_monotonic_now_ns() < until);
    CHECK(!keel_ws_sched_spawn(pool, block_owner, NULL));
    while (!atomic_load(&blocked)) CHECK(keel_monotonic_now_ns() < until);
    keel_sl_sched_destroy(sl);
    wait_for_retirement(pool);
    keel_ws_sched_destroy(pool);
    CHECK(frame.state == 3);
}

static void unrelated_sleep(void* arg) {
    frame_t* frame = arg;
    CHECK(!frame->polls++);
    CHECK(!keel_sl_sleep_arm(60000000000LL));
    atomic_store(&sleeping, true);
}

static frame_t borrowers[2];
static unsigned bound;

static void borrow_spare(void* arg) {
    frame_t* frame = arg;
    CHECK(kova_running_spare);
    if (!frame->polls++) {
        frame->owner = keel_os_thread_id();
        ++bound;
        keel_sl_pin_current();
        CHECK(keel_sl_yield_arm() == 1);
        return;
    }
    CHECK(keel_os_thread_is_current(frame->owner));
    CHECK(keel_monotonic_now_ns() < until);
    keel_sl_pin_current();
    keel_task_clear_retry_budget();
    if (bound < 2) {
        CHECK(keel_sl_yield_arm() == 1);
    } else if (frame == &borrowers[0] && !atomic_load(&release)) {
        /* One pin retires while its sibling sleeps across a quiet period. */
        atomic_store(&release, true);
        CHECK(!keel_sl_sleep_arm(3 * KOVA_STALL_NS));
    } else {
        frame->resume = NULL;
    }
}

static void test_spare_retirement(void) {
    until = keel_monotonic_now_ns() + 3000000000;
    atomic_store(&sleeping, false);
    atomic_store(&blocked, false);
    atomic_store(&release, false);
    keel_sched_options_t options = {.compensation_limit = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 4, &options);
    CHECK(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 4);
    frame_t unrelated = {.resume = unrelated_sleep};
    CHECK(sl && !keel_sl_sched_spawn(sl, entry, &unrelated));
    while (!atomic_load(&sleeping)) CHECK(keel_monotonic_now_ns() < until);
    CHECK(!keel_ws_sched_spawn(pool, block_owner, NULL));
    while (!atomic_load(&blocked)) CHECK(keel_monotonic_now_ns() < until);
    for (unsigned i = 0; i < 2; ++i) {
        borrowers[i].resume = borrow_spare;
        CHECK(!keel_sl_sched_spawn(sl, entry, &borrowers[i]));
    }
    while (keel_sl_sched_stats(sl).completed != 2) CHECK(keel_monotonic_now_ns() < until);
    wait_for_retirement(pool);
    CHECK(keel_sl_sched_stats(sl).active == 1 && unrelated.polls == 1);
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
}

typedef struct {
    frame_t frame;
    keel_mpmc_chan_t* channel;
    int64_t slot;
    bool pin;
    atomic_bool armed;
} receiver_t;

static void arm_receiver(void* arg) {
    receiver_t* r = arg;
    CHECK(kova_running_spare && !r->frame.polls++);
    r->frame.owner = keel_os_thread_id();
    if (r->pin) keel_sl_pin_current();
    CHECK(keel_sl_chan_recv_arm((intptr_t)r->channel, (intptr_t)&r->slot) == KEEL_SL_PENDING);
    keel_sl_task_layout_t* task = keel_sl_current_ctx()->sched_task_view;
    keel_sl_sched_layout_t* sched = (void*)(uintptr_t)task->sched;
    kova_sched_park_t* park = (void*)(uintptr_t)sched->park;
    atomic_store(&r->armed, true);
    /* Destroy is the only sleeper. Keep the poll running through its first
     * scan without establishing a happens-before edge back to unbind. */
    while (!atomic_load_explicit(&park->sleepers, memory_order_relaxed))
        CHECK(keel_monotonic_now_ns() < until);
}

static void drop_receiver(void* arg) {
    receiver_t* r = arg;
    keel_sl_task_layout_t* task = keel_sl_current_ctx()->sched_task_view;
    CHECK(kova_running_spare);
    CHECK(task->run.pin == (r->pin ? (uintptr_t)kova_running_spare->physical : 0));
    drop_frame(&r->frame);
}

static void test_channel_shutdown(bool pin) {
    until = keel_monotonic_now_ns() + 3000000000;
    atomic_store(&blocked, false);
    atomic_store(&release, false);
    atomic_store(&dropped, false);
    keel_sched_options_t options = {.compensation_limit = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 4, &options);
    CHECK(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 4);
    CHECK(sl && !keel_ws_sched_spawn(pool, block_owner, NULL));
    while (!atomic_load(&blocked)) CHECK(keel_monotonic_now_ns() < until);
    receiver_t r = {.frame = {.resume = arm_receiver, .destroy = drop_receiver},
                    .channel = keel_mpmc_chan_create(0), .pin = pin};
    CHECK(r.channel && !keel_sl_sched_spawn(sl, entry, &r));
    while (!atomic_load(&r.armed)) CHECK(keel_monotonic_now_ns() < until);

    /* Mirror retirement's gated pin read for TSan builds where the Kova
     * scheduler itself is uninstrumented. */
    extern void* kova_sl_sched_raw_ptr(uintptr_t handle);
    keel_sl_sched_layout_t* sched = kova_sl_sched_raw_ptr((uintptr_t)sl);
    keel_os_mutex_t* gate = (void*)(uintptr_t)sched->gate;
    keel_os_mutex_lock(gate);
    keel_sl_task_layout_t* waiter = (void*)(uintptr_t)sched->wait_head;
    CHECK(waiter && waiter->run.wait_armed && !waiter->run.pin);
    keel_os_mutex_unlock(gate);
    keel_sl_sched_destroy(sl);
    CHECK(atomic_load(&dropped) && r.frame.polls == 1);
    atomic_store(&release, true);
    keel_ws_sched_destroy(pool);
    CHECK(!keel_mpmc_chan_try_send(r.channel, 1));
    keel_mpmc_chan_destroy(r.channel);
}

int main(void) {
    test_yielding_pin();
    test_cancel_pin();
    test_spare_retirement();
    test_channel_shutdown(false);
    test_channel_shutdown(true);
    return 0;
}
