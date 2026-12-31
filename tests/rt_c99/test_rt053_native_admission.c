#include "rt_sched_internal.h"
#include "rt_sched_credit.h"
#include "rt053_fixture.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { \
    fprintf(stderr, "{\"slice\":\"s4\",\"case\":\"%s\",\"line\":%d,\"expected\":\"%s\",\"actual\":false}\n", \
            __func__, __LINE__, #x); abort(); \
} } while (0)

static kova_resource_group_t policy(kova_resource_group_t *parent, uint64_t id) {
    return (kova_resource_group_t){
        .id = id, .generation = 42, .weight = 1024, .max_parallelism = 2, .parent = parent,
        .cpu_rate_ns = KOVA_CPU_PERIOD_NS, .cpu_burst_ns = 100000, .refs = 1
    };
}

static void never_run(void *arg) {
    (void)arg;
    abort();
}

static void check_owner(void *arg) {
    ready_task_t *task = kova_sched_current_ready_task();
    CHECK(task && task->group == arg);
    CHECK(task->resource_ticket.owner == arg && task->resource_ticket.generation == 42);
    CHECK(task->resource_ticket.serial == task->task_id);
    CHECK(atomic_load(&task->resource_ticket.state) == KOVA_TICKET_COMMITTED);
}

static void nested(void *arg) {
    check_owner(arg);
    ready_task_t *task = kova_sched_current_ready_task();
    keel_local_sched_t *local = (keel_local_sched_t *)task->sched;
    CHECK(keel_local_sched_spawn(local, check_owner, arg) == KEEL_SPAWN_OK);
    CHECK(kova_sched_help_one());
    check_owner(arg);
}

static void admission_and_reuse(void) {
    kova_group_shared_t root_state, state;
    kova_resource_group_t root = policy(NULL, 1), g = policy(&root, 2);
    CHECK(kova_credit_init(&root, &root_state, 0) && kova_credit_init(&g, &state, 0));
    keel_local_sched_t *local = keel_local_sched_create(2);
    void *a, *b, *c;
    CHECK(local);
    CHECK(kova_sched_prepare_group(NULL, local, &g, 0, never_run, NULL, &a) == KEEL_SPAWN_OK);
    CHECK(atomic_load(&((ready_task_t *)a)->resource_ticket.state) == KOVA_TICKET_RESERVED);
    CHECK(g.refs == 2 && root_state.live_tasks == 1 && state.live_tasks == 1);
    kova_run_lease_t lease;
    CHECK(kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 50000, 0, &lease));
    keel_sched_abort_spawn(a);
    CHECK(g.refs == 2 && !root_state.live_tasks && !state.live_tasks);
    CHECK(kova_sched_prepare_group(NULL, local, &root, 0, never_run, NULL, &b) == KEEL_SPAWN_OK);
    CHECK(a == b && ((ready_task_t *)b)->group == &root);
    kova_credit_settle(&lease, 1, 37);
    CHECK(g.refs == 1 && state.stats[0].cpu_actual_ns == 37 && !state.cpu.running);
    keel_sched_abort_spawn(b);
    CHECK(kova_sched_prepare_group(NULL, local, &g, 0, nested, &g, &c) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(c);
    CHECK(keel_local_sched_wait_idle(local, 0));
    CHECK(keel_local_sched_stats(local).completed_total == 2);
    CHECK(g.refs == 1 && !state.live_tasks && !root_state.live_tasks);
    CHECK(state.stats[0].cpu_actual_ns > 37 && state.stats[0].cpu_reserved_ns == 150000);
    CHECK(root_state.stats[0].cpu_actual_ns == state.stats[0].cpu_actual_ns);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

static void cleanup_under_zero_credit(void) {
    kova_group_shared_t root_state, state;
    kova_resource_group_t root = policy(NULL, 1), g = policy(&root, 2);
    root.cpu_rate_ns = 0;
    CHECK(kova_credit_init(&root, &root_state, 0) && kova_credit_init(&g, &state, 0));
    keel_local_sched_t *local = keel_local_sched_create(1);
    void *a, *b, *c, *normal;
    CHECK(local);
    CHECK(kova_sched_prepare_group(NULL, local, &g, 0, never_run, NULL, &a) == KEEL_SPAWN_OVERLOADED);
    CHECK(!state.live_tasks && g.refs == 1);
    CHECK(keel_sched_prepare_spawn(NULL, local, never_run, NULL, &normal) == KEEL_SPAWN_OK);
    atomic_store(&root.lifecycle, KOVA_GROUP_CLOSING);
    CHECK(kova_sched_prepare_group(NULL, local, &g, KEEL_CLEANUP_CANCEL_PROPAGATION,
                                   check_owner, &g, &a) == KEEL_SPAWN_OK);
    CHECK(kova_sched_prepare_group(NULL, local, &g, KEEL_CLEANUP_IO_DRAIN,
                                   never_run, NULL, &b) == KEEL_SPAWN_OK);
    CHECK(kova_sched_prepare_group(NULL, local, &g, KEEL_CLEANUP_RESOURCE_RELEASE,
                                   never_run, NULL, &c) == KEEL_SPAWN_OVERLOADED);
    CHECK(state.cleanup_tasks == 2 && root_state.cleanup_tasks == 2);
    keel_sched_abort_spawn(b);
    keel_sched_abort_spawn(normal);
    keel_sched_commit_spawn(a);
    CHECK(keel_local_sched_wait_idle(local, 0));
    CHECK(!state.cleanup_tasks && !root_state.cleanup_tasks && g.refs == 1);
    CHECK(!root_state.cpu.available_ns && !root_state.stats[0].cpu_actual_ns);
    CHECK(root_state.stats[KOVA_CPU_CLEANUP].cpu_actual_ns > 0);
    CHECK(root_state.stats[KOVA_CPU_CLEANUP].cpu_reserved_ns == KOVA_CPU_CLEANUP_NS);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

int main(void) {
    admission_and_reuse();
    cleanup_under_zero_credit();
    puts("s4 native: tickets, retirement, nested dispatch, cleanup passed");
    return 0;
}
