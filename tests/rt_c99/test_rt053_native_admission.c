#include "rt_sched_internal.h"
#include "rt_sched_credit.h"
#include "rt_sched_sysmon.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { \
    fprintf(stderr, "{\"slice\":\"s4\",\"case\":\"%s\",\"line\":%d,\"expected\":\"%s\",\"actual\":false}\n", \
            __func__, __LINE__, #x); abort(); \
} } while (0)

_Static_assert(sizeof(ready_task_t) <= 224, "native ready record size budget");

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
    CHECK(task && task->group == arg && task->admission_ticket);
    CHECK(task->admission_ticket->owner == arg && task->admission_ticket->generation == 42);
    CHECK(task->admission_ticket->serial == task->task_id);
    CHECK(atomic_load(&task->admission_ticket->state) == KOVA_TICKET_COMMITTED);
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
    CHECK(atomic_load(&((ready_task_t *)a)->admission_ticket->state) == KOVA_TICKET_RESERVED);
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
    CHECK(keel_sched_prepare_spawn(NULL, local, never_run, NULL, &b) == KEEL_SPAWN_OK);
    CHECK(a == b && !((ready_task_t *)b)->group && !((ready_task_t *)b)->admission_ticket);
    keel_sched_abort_spawn(b);
    CHECK(kova_sched_prepare_group(NULL, local, &g, 0, nested, &g, &c) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(c);
    CHECK(keel_local_sched_wait_idle(local, 0));
    CHECK(keel_local_sched_stats(local).completed_total == 2);
    CHECK(g.refs == 1 && !state.live_tasks && !root_state.live_tasks);
    CHECK(state.stats[0].cpu_actual_ns > 37 && state.next_lease_id >= 4);
    CHECK(root_state.stats[0].cpu_actual_ns == state.stats[0].cpu_actual_ns);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

typedef struct {
    kova_resource_group_t *group;
    keel_ws_sched_t *pool;
    keel_carrier_waker_t wake;
    keel_os_mutex_t gate;
} dependency_t;

static void wake_parent(void *arg) {
    dependency_t *test = arg;
    check_owner(test->group);
    CHECK(test->group->shared->cpu.running == 1);
    keel_os_mutex_lock(&test->gate);
    keel_waker_wake(test->wake);
    keel_os_mutex_unlock(&test->gate);
}

static void await_child(void *arg) {
    dependency_t *test = arg;
    test->wake = keel_coro_arm_waker();
    CHECK(test->wake.target);
    CHECK(keel_ws_sched_spawn(test->pool, wake_parent, test) == KEEL_SPAWN_OK);
    /* Model the record gate held by the park observer. Even an expired
     * query must leave the only slot untouched until the gate is open. */
    kova_group_shared_t *s = test->group->shared;
    uint64_t id = s->next_lease_id, actual = s->stats[0].cpu_actual_ns;
    uint64_t until = keel_monotonic_now_ns() + KOVA_CPU_BASE_NS;
    while (keel_monotonic_now_ns() < until) {}
    keel_os_mutex_lock(&test->gate);
    check_owner(test->group);
    CHECK(s->next_lease_id == id && s->stats[0].cpu_actual_ns == actual);
    CHECK(s->active_running == 1 && s->cpu.outstanding_ns);
    keel_os_mutex_unlock(&test->gate);
    CHECK(keel_coro_park_with_waker(test->wake, keel_monotonic_now_ns() + 2ULL * KOVA_CPU_PERIOD_NS));
    keel_coro_disarm_waker(test->wake);
    keel_waker_release(test->wake);
    check_owner(test->group);
    CHECK(test->group->shared->cpu.running == 1);
}

static void single_slot_dependency(void) {
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, 1);
    g.max_parallelism = 1;
    g.cpu_burst_ns = KOVA_CPU_BASE_NS;
    CHECK(kova_credit_init(&g, &state, 0));
    dependency_t test = {.group = &g, .pool = keel_ws_sched_create(1, 2)};
    CHECK(keel_os_mutex_init(&test.gate));
    void *parent;
    CHECK(test.pool && kova_sched_prepare_group(test.pool, NULL, &g, 0, await_child, &test,
                                                &parent) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(parent);
    CHECK(keel_ws_sched_wait_idle(test.pool, keel_monotonic_now_ns() + 3ULL * KOVA_CPU_PERIOD_NS));
    CHECK(keel_ws_sched_stats(test.pool).completed_total == 2);
    CHECK(state.next_lease_id >= 3 && !state.cpu.running && !state.cpu.outstanding_ns);
    CHECK(g.refs == 1);
    keel_ws_sched_destroy(test.pool);
    keel_os_mutex_destroy(&test.gate);
    kova_credit_destroy(&g);
}

typedef struct {
    kova_run_lease_t held[2];
    bool ordinary, cleanup;
} deferred_t;

static void release_cleanup_credit(void *arg) {
    deferred_t *test = arg;
    CHECK(!test->cleanup);
    test->ordinary = true;
    for (unsigned i = 0; i < 2; ++i)
        kova_credit_settle(&test->held[i], keel_monotonic_now_ns(), 0);
}

static void after_refund(void *arg) {
    deferred_t *test = arg;
    CHECK(test->ordinary);
    test->cleanup = true;
}

static void deferred_cleanup(void) {
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, 1);
    g.max_parallelism = 4;
    CHECK(kova_credit_init(&g, &state, 0));
    deferred_t test = {0};
    for (unsigned i = 0; i < 2; ++i)
        CHECK(kova_credit_reserve(&g, KOVA_CPU_CLEANUP, KOVA_CPU_CLEANUP_NS, 0, &test.held[i]));
    keel_ws_sched_t *pool = keel_ws_sched_create(1, 2);
    void *cleanup, *ordinary;
    CHECK(pool && kova_sched_prepare_group(pool, NULL, &g, KEEL_CLEANUP_IO_DRAIN,
                                          after_refund, &test, &cleanup) == KEEL_SPAWN_OK);
    CHECK(kova_sched_prepare_group(pool, NULL, &g, 0, release_cleanup_credit, &test,
                                   &ordinary) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(cleanup);
    for (;;) {
        keel_lightlock_lock(&state.cpu.gate);
        bool deferred = state.stats[KOVA_CPU_CLEANUP].throttle_count != 0;
        keel_lightlock_unlock(&state.cpu.gate);
        if (deferred) break;
        keel_wait_spin_yield();
    }
    keel_sched_commit_spawn(ordinary);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 2ULL * KOVA_CPU_PERIOD_NS));
    CHECK(test.ordinary && test.cleanup && state.stats[KOVA_CPU_CLEANUP].throttle_count);
    CHECK(!state.active_running && !state.cleanup.outstanding_ns);
    keel_ws_sched_destroy(pool);
    kova_credit_destroy(&g);
}

typedef struct {
    kova_group_shared_t *state;
    uint64_t ordinary_at_entry;
    unsigned calls;
} inline_case_t;

static void emergency_work(void *arg) {
    inline_case_t *test = arg;
    kova_group_shared_t *s = test->state;
    CHECK(s->active_running == 1 && s->cleanup.running == 1 && !s->cpu.running);
    test->ordinary_at_entry = s->stats[KOVA_CPU_ORDINARY].cpu_actual_ns;
    ++test->calls;
    uint64_t until = keel_monotonic_now_ns() + 100000;
    while (keel_monotonic_now_ns() < until) {}
}

static void exhaust_cleanup(void *arg) {
    inline_case_t *test = arg;
    ready_task_t *task = kova_sched_current_ready_task();
    keel_local_sched_t *local = (keel_local_sched_t *)task->sched;
    void *slots[2];
    for (unsigned i = 0; i < 2; ++i)
        CHECK(kova_sched_prepare_group(NULL, local, task->group, KEEL_CLEANUP_IO_DRAIN,
                                       never_run, NULL, &slots[i]) == KEEL_SPAWN_OK);
    keel_local_sched_run_cleanup(local, KEEL_CLEANUP_IO_DRAIN, emergency_work, test);
    CHECK(test->calls == 1 && test->ordinary_at_entry == test->state->stats[0].cpu_actual_ns);
    keel_sched_run_cleanup_inline(KEEL_CLEANUP_RESOURCE_RELEASE, emergency_work, test);
    CHECK(test->calls == 2 && test->ordinary_at_entry == test->state->stats[0].cpu_actual_ns);
    CHECK(test->state->cpu.running == 1 && !test->state->cleanup.running);
    for (unsigned i = 0; i < 2; ++i) keel_sched_abort_spawn(slots[i]);
}

static void inline_cleanup(void) {
    kova_group_shared_t root_state, state;
    kova_resource_group_t root = policy(NULL, 1), g = policy(&root, 2);
    root.max_parallelism = 1;
    CHECK(kova_credit_init(&root, &root_state, 0) && kova_credit_init(&g, &state, 0));
    keel_local_sched_t *local = keel_local_sched_create(1);
    inline_case_t test = {.state = &state};
    void *parent;
    CHECK(local && kova_sched_prepare_group(NULL, local, &g, 0, exhaust_cleanup, &test,
                                           &parent) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(parent);
    CHECK(keel_local_sched_wait_idle(local, 0));
    kova_credit_stats_t stats = state.stats[KOVA_CPU_CLEANUP];
    CHECK(stats.emergency_cpu_ns && stats.cpu_actual_ns == stats.emergency_cpu_ns);
    CHECK(root_state.stats[KOVA_CPU_CLEANUP].emergency_cpu_ns == stats.emergency_cpu_ns);
    CHECK(!state.active_running && !state.cleanup_tasks && g.refs == 1);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

static void cross_budget(void *arg) {
    kova_group_shared_t *s = arg;
    for (unsigned i = 0; i < 3; ++i) {
        uint64_t id = s->next_lease_id;
        uint64_t actual = s->stats[0].cpu_actual_ns;
        uint64_t until = keel_monotonic_now_ns() + KOVA_CPU_BASE_NS;
        while (keel_monotonic_now_ns() < until) {}
        if (!i) keel_coro_yield();
        else if (i == 1) CHECK(!kova_sched_help_one());
        else kova_sched_consume_op();
        CHECK(s->next_lease_id > id && s->stats[0].cpu_actual_ns > actual);
        CHECK(s->active_running == 1 && s->cpu.outstanding_ns && !s->cpu.debt_ns);
    }
}

static void cooperative_renewal(void) {
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, 1);
    g.max_parallelism = 1;
    g.cpu_burst_ns = KOVA_CPU_MIN_NS;
    CHECK(kova_credit_init(&g, &state, 0));
    keel_local_sched_t *local = keel_local_sched_create(1);
    void *parent;
    CHECK(local && kova_sched_prepare_group(NULL, local, &g, 0, cross_budget, &state,
                                           &parent) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(parent);
    CHECK(keel_local_sched_wait_idle(local, 0));
    CHECK(!state.cpu.outstanding_ns && !state.active_running && g.refs == 1);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&g);
}

typedef enum { DIRECT_YIELD, NESTED_DISPATCH, INLINE_CLEANUP } boundary_t;

typedef struct {
    kova_resource_group_t *a, *b;
    boundary_t boundary;
    keel_local_sched_t *nested;
    bool ran_b;
} renewal_t;

static void eligible_peer(void *arg) {
    renewal_t *test = arg;
    check_owner(test->b);
    kova_group_shared_t *s = test->a->shared;
    CHECK(s->stats[0].throttled && s->stats[0].throttle_count == 1);
    CHECK(s->cpu.debt_ns && !s->active_running && !s->cpu.outstanding_ns);
    test->ran_b = true;
}

static void throttled_boundary(void *arg) {
    renewal_t *test = arg;
    check_owner(test->a);
    uint64_t until = keel_monotonic_now_ns() + KOVA_CPU_MAX_NS;
    while (keel_monotonic_now_ns() < until) {}
    switch (test->boundary) {
    case DIRECT_YIELD:
        keel_coro_yield();
        break;
    case NESTED_DISPATCH:
        CHECK(keel_local_sched_wait_idle(test->nested, 0));
        break;
    case INLINE_CLEANUP:
        keel_sched_run_cleanup_inline(KEEL_CLEANUP_IO_DRAIN, check_owner, test->a);
        break;
    }
    check_owner(test->a);
    kova_group_shared_t *s = test->a->shared;
    CHECK(test->ran_b && !s->stats[0].throttled && !s->cpu.debt_ns);
    CHECK(s->active_running == 1 && s->cpu.outstanding_ns);
}

static void single_worker_renewal(boundary_t boundary) {
    kova_group_shared_t sa, sb;
    kova_resource_group_t a = policy(NULL, 1), b = policy(NULL, 2);
    a.cpu_burst_ns = KOVA_CPU_MIN_NS;
    a.cpu_rate_ns = KOVA_CPU_PERIOD_NS / 50;
    CHECK(kova_credit_init(&a, &sa, 0) && kova_credit_init(&b, &sb, 0));
    /* Local reservations run only on the draining thread. B cannot make
     * progress through a spare or a handoff while A repays its debt. */
    keel_local_sched_t *local = keel_local_sched_create(2);
    renewal_t test = {.a = &a, .b = &b, .boundary = boundary};
    if (boundary == NESTED_DISPATCH) {
        test.nested = keel_local_sched_create(1);
        void *peer;
        CHECK(test.nested && kova_sched_prepare_group(NULL, test.nested, &b, 0, check_owner,
                                                     &b, &peer) == KEEL_SPAWN_OK);
        keel_sched_commit_spawn(peer);
    }
    void *first, *second;
    CHECK(local && kova_sched_prepare_group(NULL, local, &a, 0, throttled_boundary, &test,
                                           &first) == KEEL_SPAWN_OK);
    CHECK(kova_sched_prepare_group(NULL, local, &b, 0, eligible_peer, &test,
                                   &second) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(first);
    keel_sched_commit_spawn(second);
    CHECK(keel_local_sched_wait_idle(local, 0));
    CHECK(keel_local_sched_stats(local).completed_total == 2);
    CHECK(a.refs == 1 && b.refs == 1 && !sa.active_running && !sb.active_running);
    if (test.nested) keel_local_sched_destroy(test.nested);
    keel_local_sched_destroy(local);
    kova_credit_destroy(&b);
    kova_credit_destroy(&a);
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

typedef struct {
    keel_ws_sched_t *pool;
    kova_resource_group_t *group;
    atomic_bool blocked, release, normal, cleanup;
} spare_case_t;

static void block_carrier(void *arg) {
    spare_case_t *test = arg;
    kova_sched_blocking_enter();
    atomic_store(&test->blocked, true);
    while (!atomic_load(&test->release)) keel_wait_spin_yield();
    kova_sched_blocking_leave();
}

static void verify_spare(void *arg) {
    spare_case_t *test = arg;
    check_owner(test->group);
    CHECK(kova_running_spare && kova_running_spare->physical);
    ws_worker_t *logical = &test->pool->ready.workers[0];
    CHECK(kova_sched_active_worker() == logical && kova_running_spare->physical != logical);
    ready_task_t *task = kova_sched_current_ready_task();
    kova_group_shared_t *root = test->group->parent->shared;
    keel_lightlock_lock(&root->cpu.gate);
    CHECK(root->active_running == 1 && root->cpu.running + root->cleanup.running == 1);
    CHECK(test->group->shared->active_running == 1);
    keel_lightlock_unlock(&root->cpu.gate);
    if (task->admission_lane) {
        CHECK(task->admission_ticket->kind == KOVA_RES_CLEANUP);
        CHECK(!atomic_exchange(&test->cleanup, true));
    } else {
        CHECK(task->admission_ticket->kind == KOVA_RES_LIVE_TASK);
        CHECK(!atomic_exchange(&test->normal, true));
    }
}

static void compensation(void) {
    kova_group_shared_t root_state, state;
    kova_resource_group_t root = policy(NULL, 1), g = policy(&root, 2);
    root.max_parallelism = 1;
    CHECK(kova_credit_init(&root, &root_state, 0) && kova_credit_init(&g, &state, 0));
    kova_run_lease_t held;
    CHECK(kova_credit_reserve(&root, KOVA_CPU_ORDINARY, 50000, 0, &held));
    keel_sched_options_t options = {.compensation_limit = 1};
    spare_case_t test = {.pool = kova_ws_create_with_options(1, 2, &options), .group = &g};
    CHECK(test.pool && keel_ws_sched_spawn(test.pool, block_carrier, &test) == KEEL_SPAWN_OK);
    while (!atomic_load(&test.blocked)) keel_wait_spin_yield();
    void *normal, *cleanup;
    CHECK(kova_sched_prepare_group(test.pool, NULL, &g, 0, verify_spare, &test,
                                   &normal) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(normal);
    /* Wait for an actual rejection, independently of monitor sampling time. */
    for (;;) {
        keel_lightlock_lock(&root_state.cpu.gate);
        bool rejected = root_state.stats[0].throttle_count != 0;
        keel_lightlock_unlock(&root_state.cpu.gate);
        if (rejected) break;
        keel_wait_spin_yield();
    }
    CHECK(kova_credit_pending(&test.pool->ready.workers[0]));
    CHECK(kova_sched_prepare_group(test.pool, NULL, &g, KEEL_CLEANUP_IO_DRAIN, verify_spare,
                                   &test, &cleanup) == KEEL_SPAWN_OK);
    keel_sched_commit_spawn(cleanup);
    for (;;) {
        keel_lightlock_lock(&root_state.cpu.gate);
        bool rejected = root_state.stats[KOVA_CPU_CLEANUP].throttle_count != 0;
        CHECK(root_state.active_running == 1 && !root_state.cleanup.running);
        CHECK(!state.active_running);
        keel_lightlock_unlock(&root_state.cpu.gate);
        if (rejected) break;
        keel_wait_spin_yield();
    }
    CHECK(!atomic_load(&test.normal) && !atomic_load(&test.cleanup));
    kova_credit_settle(&held, keel_monotonic_now_ns(), 0);
    while (!atomic_load(&test.cleanup)) keel_wait_spin_yield();
    while (!atomic_load(&test.normal)) keel_wait_spin_yield();
    atomic_store(&test.release, true);
    CHECK(keel_ws_sched_wait_idle(test.pool, 0));
    CHECK(!kova_credit_pending(&test.pool->ready.workers[0]));
    CHECK(keel_ws_sched_stats(test.pool).completed_total == 3);
    keel_ws_sched_destroy(test.pool);
    CHECK(!state.live_tasks && !state.cleanup_tasks && !root_state.active_running && g.refs == 1);
    CHECK(state.stats[0].cpu_actual_ns && state.stats[KOVA_CPU_CLEANUP].cpu_actual_ns);
    CHECK(state.stats[0].compensation_cpu_ns == state.stats[0].cpu_actual_ns);
    CHECK(root_state.stats[0].compensation_cpu_ns == state.stats[0].cpu_actual_ns);
    CHECK(state.stats[KOVA_CPU_CLEANUP].compensation_cpu_ns ==
          state.stats[KOVA_CPU_CLEANUP].cpu_actual_ns);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

int main(void) {
    cooperative_renewal();
    single_worker_renewal(DIRECT_YIELD);
    single_worker_renewal(NESTED_DISPATCH);
    single_worker_renewal(INLINE_CLEANUP);
    inline_cleanup();
    deferred_cleanup();
    single_slot_dependency();
    compensation();
    admission_and_reuse();
    cleanup_under_zero_credit();
    puts("s4 native: tickets, retirement, nested dispatch, cleanup, compensation passed");
    return 0;
}
