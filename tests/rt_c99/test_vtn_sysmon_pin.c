#include "rt_sched_sysmon.h"
#include <stdlib.h>
#include <stdio.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d\n", __LINE__); abort(); } } while (0)

int64_t kova_vthread_isolated_with_options(int64_t, int64_t, uintptr_t);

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

int main(void) {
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
    return 0;
}
