#include "rt_sched_credit.h"
#include "rt053_fixture.h"
#include "kova/runtime/rt_internal.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { \
    fprintf(stderr, "{\"slice\":\"s4\",\"case\":\"%s\",\"line\":%d,\"expected\":\"%s\",\"actual\":false}\n", \
            __func__, __LINE__, #x); abort(); \
} } while (0)

static kova_resource_group_t policy(kova_resource_group_t *parent, uint64_t rate, uint64_t burst) {
    return (kova_resource_group_t){
        .weight = 1024, .max_parallelism = 64, .generation = 42, .parent = parent,
        .cpu_rate_ns = rate, .cpu_burst_ns = burst, .deadline_rate_ns = 500000000, .refs = 1
    };
}

enum { WORKERS = 64 };
typedef struct {
    keel_os_mutex_t lock;
    keel_os_cond_t changed;
    unsigned arrived;
    bool refund;
    kova_resource_group_t *leaf;
} race_t;

static void contender(void *arg) {
    race_t *race = arg;
    kova_run_lease_t lease;
    bool won = kova_credit_reserve(race->leaf, KOVA_CPU_ORDINARY, 10000, rt053_clock_now(), &lease);
    keel_os_mutex_lock(&race->lock);
    if (++race->arrived == WORKERS) keel_os_cond_broadcast(&race->changed);
    while (!race->refund) keel_os_cond_wait(&race->changed, &race->lock, 0);
    keel_os_mutex_unlock(&race->lock);
    if (won) kova_credit_settle(&lease, rt053_clock_now(), 1000);
}

static void concurrent_burst(void) {
    kova_group_shared_t root_state, leaf_state;
    kova_resource_group_t root = policy(NULL, KOVA_CPU_PERIOD_NS, 50000);
    kova_resource_group_t leaf = policy(&root, KOVA_CPU_PERIOD_NS, 100000);
    CHECK(kova_credit_init(&root, &root_state, 0));
    CHECK(kova_credit_init(&leaf, &leaf_state, 0));
    race_t race = {.leaf = &leaf};
    CHECK(keel_os_mutex_init(&race.lock) && keel_os_cond_init(&race.changed));
    keel_os_thread_t threads[WORKERS];
    rt053_clock_set(0);
    for (int i = 0; i < WORKERS; ++i)
        CHECK(keel_os_thread_start(&threads[i], contender, &race));
    keel_os_mutex_lock(&race.lock);
    while (race.arrived != WORKERS) keel_os_cond_wait(&race.changed, &race.lock, 0);
    CHECK(root_state.cpu.running == 5 && root_state.cpu.outstanding_ns == 50000);
    CHECK(!root_state.cpu.available_ns && leaf_state.cpu.available_ns == 50000);
    CHECK(root_state.stats[0].throttle_count == WORKERS - 5 && leaf.refs == 6);
    rt053_clock_set(1000000); /* Refill may not overwrite outstanding credit. */
    race.refund = true;
    keel_os_cond_broadcast(&race.changed);
    keel_os_mutex_unlock(&race.lock);
    for (int i = 0; i < WORKERS; ++i) keel_os_thread_join(threads[i]);
    CHECK(leaf.refs == 1 && !root_state.cpu.running && !leaf_state.cpu.outstanding_ns);
    CHECK(root_state.cpu.available_ns == 45000 && leaf_state.cpu.available_ns == 95000);
    CHECK(root_state.stats[0].cpu_actual_ns == 5000 && leaf_state.stats[0].cpu_refunded_ns == 45000);
    keel_os_cond_destroy(&race.changed);
    keel_os_mutex_destroy(&race.lock);
    kova_credit_destroy(&leaf);
    CHECK(root.refs == 1);
    kova_credit_destroy(&root);
}

static void debt_and_refill(void) {
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, 500000000, 5000);
    CHECK(kova_credit_init(&g, &state, 0));
    kova_run_lease_t lease;
    CHECK(kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 4000, 0, &lease));
    kova_credit_settle(&lease, 0, 7000);
    kova_credit_settle(&lease, 0, 7000);
    CHECK(state.cpu.debt_ns == 2000 && !state.cpu.available_ns);
    CHECK(state.stats[0].cpu_overshoot_ns == 3000 && state.stats[0].cpu_actual_ns == 7000);
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 5000, 3999, &lease));
    CHECK(state.cpu.debt_ns == 1 && state.cpu.refill_remainder == 500000000);
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 5000, 7999, &lease));
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 5000, 0, &lease));
    CHECK(kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 5000, 8000, &lease));
    CHECK(lease.reserved_cpu_ns == 2000 && state.stats[0].throttle_ns == 4001);
    kova_credit_settle(&lease, 8000, 0);
    kova_credit_destroy(&g);
}

static void hierarchy_limits(void) {
    kova_group_shared_t root_state, state;
    kova_resource_group_t root = policy(NULL, UINT64_MAX, UINT64_MAX);
    kova_resource_group_t g = policy(&root, UINT64_MAX - 1, 999);
    CHECK(kova_credit_init(&root, &root_state, 0));
    CHECK(!kova_credit_init(&g, &state, 0));
    g.cpu_burst_ns = 1000;
    g.max_parallelism = 1;
    CHECK(kova_credit_init(&g, &state, 0));
    kova_run_lease_t a, b;
    CHECK(kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 50000, 0, &a));
    CHECK(a.reserved_cpu_ns == 1000);
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 50000, 0, &b));
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_CLEANUP, 10000, 0, &b));
    CHECK(root_state.cpu.running == 1 && state.active_running == 1);
    kova_credit_settle(&a, 0, 1000);
    CHECK(kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 50000, UINT64_MAX, &a));
    CHECK(a.dispatch_limit_ns == UINT64_MAX && a.reserved_cpu_ns == 1000);
    kova_credit_settle(&a, UINT64_MAX, 1000);
    CHECK(kova_credit_reserve(&root, KOVA_CPU_DEADLINE, 100000, 0, &a));
    CHECK(a.reserved_cpu_ns == KOVA_CPU_BASE_NS && root_state.active_running == 1);
    CHECK(!kova_credit_reserve(&root, KOVA_CPU_DEADLINE, 50000, 0, &b));
    CHECK(kova_credit_reserve(&root, KOVA_CPU_ORDINARY, UINT64_MAX, 0, &b));
    CHECK(b.reserved_cpu_ns == KOVA_CPU_MAX_NS);
    kova_credit_settle(&a, 0, 123);
    kova_credit_settle(&b, 0, 0);
    CHECK(!root_state.active_running && !root_state.cpu.running && root_state.deadline.available_ns == KOVA_CPU_BASE_NS - 123);
    kova_credit_destroy(&g);
    kova_credit_destroy(&root);
}

static void cleanup_and_clock_quality(void) {
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, 0, 0);
    g.max_parallelism = 1;
    CHECK(kova_credit_init(&g, &state, 0));
    kova_run_lease_t lease;
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_ORDINARY, 50000, 0, &lease));
    CHECK(kova_credit_reserve(&g, KOVA_CPU_CLEANUP, 10000, 0, &lease));
    lease.start_cpu_ns = 77;
    kova_fair_settle(NULL, &lease, 22000, 77);
    CHECK(state.cleanup.debt_ns == 2000 && !state.cpu.debt_ns);
    CHECK(!kova_credit_reserve(&g, KOVA_CPU_CLEANUP, 10000, 85999, &lease));
    CHECK(kova_credit_reserve(&g, KOVA_CPU_CLEANUP, 10000, 86000, &lease));
    CHECK(lease.reserved_cpu_ns == 2000);
    lease.start_cpu_ns = 4000;
    kova_fair_settle(NULL, &lease, 88000, 4200);
    CHECK(state.conservative_wall_samples == 1);
    CHECK(state.stats[KOVA_CPU_CLEANUP].cpu_actual_ns == 22200);
    kova_credit_destroy(&g);
}

static void sustained_cleanup_floor(void) {
    enum { workers = 32, rounds = 1000 };
    kova_group_shared_t state;
    kova_resource_group_t g = policy(NULL, UINT64_MAX, UINT64_MAX);
    g.max_parallelism = workers;
    CHECK(kova_credit_init(&g, &state, 0));
    kova_run_lease_t wave[workers];
    uint64_t now = 0;
    for (unsigned i = 0; i < rounds; ++i) {
        for (unsigned j = 0; j < workers; ++j) {
            kova_cpu_lane_t lane = j < 2 ? KOVA_CPU_CLEANUP : KOVA_CPU_ORDINARY;
            CHECK(kova_credit_reserve(&g, lane, KOVA_CPU_CLEANUP_NS, now, &wave[j]));
            CHECK(wave[j].reserved_cpu_ns == KOVA_CPU_CLEANUP_NS);
        }
        now += KOVA_CPU_CLEANUP_NS;
        for (unsigned j = 0; j < workers; ++j)
            kova_credit_settle(&wave[j], now, KOVA_CPU_CLEANUP_NS);
    }
    CHECK(state.stats[KOVA_CPU_CLEANUP].cpu_actual_ns * 10000 >= now * workers * g.cleanup_bps);
    CHECK(!state.cleanup.outstanding_ns && !state.cleanup.debt_ns);
    kova_credit_destroy(&g);
}

int main(void) {
    sustained_cleanup_floor();
    cleanup_and_clock_quality();
    concurrent_burst();
    debt_and_refill();
    hierarchy_limits();
    puts("s4 credit: burst, refunds, debt, hierarchy passed");
    return 0;
}
