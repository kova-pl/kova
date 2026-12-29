#include "rt_sched_internal.h"

#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)
void kova_ws_submit(keel_ws_sched_t*, keel_sl_task_layout_t*, bool);

static atomic_uint targets, drops;
static atomic_bool completed;
static uint32_t invalid(void* ctx, const keel_sched_submit_view_t* view) {
    CHECK(ctx == &targets);
    atomic_fetch_add(&targets, 1);
    return view->worker_count;
}

static uint32_t self(void* ctx, const keel_sched_steal_view_t* view) {
    CHECK(ctx == &targets);
    return view->thief;
}

static void destroy(void* ctx) {
    CHECK(ctx == &targets && atomic_load(&completed));
    atomic_fetch_add(&drops, 1);
}

static void poll_task(void* arg) {
    keel_sl_task_layout_t* task = arg;
    CHECK((uintptr_t)kova_sched_active_worker() == task->run.pin);
    atomic_store(&completed, true);
}

int main(void) {
    keel_sched_policy_t policy = {
        .abi_version = KEEL_SCHED_POLICY_ABI_VERSION, .struct_size = sizeof(policy),
        .context = &targets, .choose_target = invalid, .choose_victim = self,
        .destroy_context = destroy, .flags = 1,
    };
    keel_sched_options_t options = {.policy = &policy};
    CHECK(!kova_ws_create_with_options(2, 2, &options));
    CHECK(!atomic_load(&drops));
    policy.flags = 0;
    keel_ws_sched_t* pool = kova_ws_create_with_options(2, 2, &options);
    CHECK(pool);
    ready_sched_t* sched = &pool->ready;
    CHECK(!kova_sched_policy_init(sched, &options));
    policy = (keel_sched_policy_t){0};
    CHECK(kova_sched_policy_choose_target(sched, &(keel_sched_submit_view_t){
        .worker_count = 2, .default_target = 1}) == 1);
    CHECK(kova_sched_policy_choose_victim(sched, &(keel_sched_steal_view_t){
        .worker_count = 2, .thief = 0, .default_victim = 1}) == 1);
    sched->poll = poll_task;
    keel_sl_task_layout_t task = {.run.pin = (uintptr_t)&sched->workers[1]};
    kova_ws_submit(pool, &task, true);
    uint64_t until = keel_monotonic_now_ns() + 2000000000;
    while (!atomic_load(&completed)) CHECK(keel_monotonic_now_ns() < until);
    CHECK(atomic_load(&targets) == 1 && !atomic_load(&drops));
    keel_ws_sched_destroy(pool);
    CHECK(atomic_load(&drops) == 1);
    return 0;
}
