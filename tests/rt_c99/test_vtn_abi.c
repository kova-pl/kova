#include "rt_sched_internal.h"

#include <string.h>

#define OFFSET(type, member, n) _Static_assert(offsetof(type, member) == (n), #type "." #member)
#define TASK(member, n) OFFSET(keel_sl_task_layout_t, member, n)
TASK(deadline, 136);
TASK(run.next_ready, 160);
TASK(reactor_timer_extra, 224);
TASK(sched_deadline_ns, 232);
TASK(sched_priority, 240);
TASK(sched_flags, 241);
TASK(sched_reserved, 242);
TASK(mail_next, 248);
TASK(bytes, 256);
_Static_assert(sizeof(((keel_sl_task_layout_t*)0)->sched_reserved) == 2, "reserved bytes");
_Static_assert(offsetof(keel_sl_task_layout_t, cancel_inflight) == 244, "cancel_inflight @ +244");
_Static_assert(sizeof(((keel_sl_task_layout_t*)0)->cancel_inflight) == 4, "cancel_inflight size");
_Static_assert(sizeof(_Atomic uintptr_t) == 8 && _Alignof(_Atomic uintptr_t) == 8, "mail link");
_Static_assert(_Alignof(keel_sl_task_layout_t) == 8 && sizeof(keel_run_header_t) <= 64, "task layout");
_Static_assert(_Alignof(ws_worker_t) == 64 && offsetof(ws_worker_t, deque) % 64 == 0, "worker alignment");
_Static_assert(KEEL_TASK_ENVELOPE_BYTES == 64, "task allocation alignment");
_Static_assert((232 + 63) / 64 * 64 == offsetof(keel_sl_task_layout_t, bytes), "same rounded prefix");

_Static_assert(KEEL_SCHED_POLICY_ABI_VERSION == 1, "policy version");
_Static_assert(sizeof(keel_sched_policy_t) == 56 && _Alignof(keel_sched_policy_t) == 8, "policy v1");
OFFSET(keel_sched_policy_t, abi_version, 0);
OFFSET(keel_sched_policy_t, struct_size, 4);
OFFSET(keel_sched_policy_t, flags, 8);
OFFSET(keel_sched_policy_t, context, 16);
OFFSET(keel_sched_policy_t, choose_target, 24);
OFFSET(keel_sched_policy_t, choose_victim, 32);
OFFSET(keel_sched_policy_t, batch_limit, 40);
OFFSET(keel_sched_policy_t, destroy_context, 48);
_Static_assert(sizeof(keel_sched_submit_view_t) == 24, "submit v1");
OFFSET(keel_sched_submit_view_t, worker_count, 0);
OFFSET(keel_sched_submit_view_t, default_target, 4);
OFFSET(keel_sched_submit_view_t, sched_deadline_ns, 8);
OFFSET(keel_sched_submit_view_t, sched_priority, 16);
OFFSET(keel_sched_submit_view_t, sched_flags, 17);
OFFSET(keel_sched_submit_view_t, reserved, 18);
_Static_assert(sizeof(keel_sched_steal_view_t) == 16, "steal v1");
OFFSET(keel_sched_steal_view_t, worker_count, 0);
OFFSET(keel_sched_steal_view_t, thief, 4);
OFFSET(keel_sched_steal_view_t, default_victim, 8);
OFFSET(keel_sched_steal_view_t, attempt, 12);
_Static_assert(sizeof(keel_sched_batch_view_t) == 16, "batch v1");
OFFSET(keel_sched_batch_view_t, worker_count, 0);
OFFSET(keel_sched_batch_view_t, worker, 4);
OFFSET(keel_sched_batch_view_t, available, 8);
OFFSET(keel_sched_batch_view_t, default_limit, 12);
_Static_assert(sizeof(keel_sched_options_t) == 16, "pool options");
OFFSET(keel_sched_options_t, policy, 0);
OFFSET(keel_sched_options_t, compensation_limit, 8);
OFFSET(keel_sched_options_t, flags, 12);

static bool check_allocation(size_t bytes) {
    void* storage = kova_sl_task_alloc(bytes);
    if (!storage) return false;
    keel_sl_task_layout_t* task = storage;
    void* platform;
    memcpy(&platform, (char*)storage + 32, sizeof(platform));
    bool ok = (uintptr_t)storage % KEEL_TASK_ENVELOPE_BYTES == 0 &&
              platform == (char*)storage + 256 && !task->sched_deadline_ns &&
              !task->sched_priority && !task->sched_flags && !atomic_load(&task->mail_next);
    task->deadline = 1;
    task->run.next_ready = 2;
    task->sched_deadline_ns = 3;
    atomic_store(&task->mail_next, 4);
    ok = ok && task->deadline == 1 && task->run.next_ready == 2;
    kova_sl_task_free(storage);
    return ok;
}

int main(void) {
    if (!check_allocation(232) || !check_allocation(256)) return 1;
    keel_sched_policy_t policy = {.abi_version = 0, .struct_size = sizeof(policy)};
    const keel_sched_options_t options = {.policy = &policy};
    if (kova_ws_create_with_options(1, 1, &options)) return 2;
    policy.abi_version = KEEL_SCHED_POLICY_ABI_VERSION;
    policy.struct_size--;
    if (kova_ws_create_with_options(1, 1, &options)) return 3;
    const keel_sched_options_t defaults = {0};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 1, &defaults);
    if (!pool) return 4;
    keel_ws_sched_destroy(pool);
    return 0;
}
