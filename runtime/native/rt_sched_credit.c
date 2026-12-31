#include "rt_sched_credit.h"

#include "rt_sched_internal.h"

#include <string.h>
#include <time.h>

enum { CREDIT_WALL_SAMPLE = 1 };

static uint64_t add_sat(uint64_t a, uint64_t b) {
    return b > UINT64_MAX - a ? UINT64_MAX : a + b;
}

/* (dt * rate + carry) / period. Only the quotient saturates. Splitting
 * both factors at one second keeps the residual product below 10^18. */
static uint64_t mul_div_rem_u64(uint64_t dt, uint64_t rate, uint64_t *carry) {
    const uint64_t period = KOVA_CPU_PERIOD_NS;
#if defined(__SIZEOF_INT128__)
    __uint128_t n = (__uint128_t)dt * rate + *carry;
    *carry = (uint64_t)(n % period);
    n /= period;
    return n > UINT64_MAX ? UINT64_MAX : (uint64_t)n;
#else
    uint64_t seconds = dt / period, fraction = dt % period;
    uint64_t n = fraction * (rate % period) + *carry;
    *carry = n % period;
    if (seconds && rate > UINT64_MAX / seconds) return UINT64_MAX;
    return add_sat(seconds * rate, fraction * (rate / period) + n / period);
#endif
}

bool kova_credit_init(kova_resource_group_t *group, kova_group_shared_t *shared,
                      uint64_t now_ns) {
    if (!group || !shared || group->shared || !group->max_parallelism ||
        !group->weight || group->weight > 65535 ||
        (group->cleanup_bps && (group->cleanup_bps < 500 || group->cleanup_bps > 1000)) ||
        (group->cpu_rate_ns && group->cpu_rate_ns != UINT64_MAX &&
         group->cpu_burst_ns < 1000)) return false;
    kova_resource_group_t *parent = group->parent;
    if (parent && (!parent->shared || parent->depth >= KOVA_GROUP_MAX_DEPTH)) return false;
    memset(shared, 0, sizeof(*shared));
    if (!keel_lightlock_init(&shared->cpu.gate)) return false;
    group->depth = parent ? parent->depth + 1 : 1;
    if (parent) atomic_fetch_add_explicit(&parent->refs, 1, memory_order_relaxed);
    if (!group->cleanup_bps) group->cleanup_bps = 625;
    shared->cpu.available_ns = group->cpu_rate_ns ? group->cpu_burst_ns : 0;
    shared->deadline.available_ns = group->deadline_rate_ns ? KOVA_CPU_BASE_NS : 0;
    /* Refill cannot overwrite outstanding grants. Keep room for the next
     * wave while a full floor's worth of callbacks is still executing. */
    uint64_t parallel = ((uint64_t)group->max_parallelism * group->cleanup_bps + 9999) / 10000;
    shared->cleanup_burst_ns = 2 * parallel * KOVA_CPU_CLEANUP_NS;
    shared->cleanup.available_ns = shared->cleanup_burst_ns;
    /* Keep an independent floor even at zero ordinary rate. Divide before
     * multiplying so a full uint32_t worker count fits in uint64_t. */
    uint64_t capacity = (uint64_t)group->max_parallelism * KOVA_CPU_PERIOD_NS;
    if (group->cpu_rate_ns < capacity) capacity = group->cpu_rate_ns;
    if (capacity < KOVA_CPU_PERIOD_NS) capacity = KOVA_CPU_PERIOD_NS;
    shared->cleanup_rate_ns = (capacity / 10000) * group->cleanup_bps +
                              (capacity % 10000) * group->cleanup_bps / 10000;
    shared->cpu.last_refill_ns = shared->deadline.last_refill_ns =
        shared->cleanup.last_refill_ns = now_ns;
    shared->cleanup_slots = ((uint64_t)group->max_parallelism + 1) / 2;
    if (shared->cleanup_slots < 2) shared->cleanup_slots = 2;
    group->shared = shared;
    return true;
}

void kova_credit_destroy(kova_resource_group_t *group) {
    keel_lightlock_destroy(&group->shared->cpu.gate);
    group->shared = NULL;
    if (group->parent) atomic_fetch_sub_explicit(&group->parent->refs, 1, memory_order_release);
}

typedef struct {
    kova_resource_group_t *nodes[KOVA_GROUP_MAX_DEPTH];
    unsigned count;
} credit_path_t;

/* Immutable ancestry is pinned transitively by the leaf. Never publish a
 * partial grant, even if the last authority rejects the transaction. */
static void path_lock(credit_path_t *path, kova_resource_group_t *group) {
    path->count = group->depth;
    for (unsigned i = path->count; i; --i) {
        path->nodes[i - 1] = group;
        group = group->parent;
    }
    for (unsigned i = 0; i < path->count; ++i)
        keel_lightlock_lock(&path->nodes[i]->shared->cpu.gate);
}

static void path_unlock(credit_path_t *path) {
    while (path->count)
        keel_lightlock_unlock(&path->nodes[--path->count]->shared->cpu.gate);
}

typedef struct {
    kova_cpu_authority_t *authority;
    uint64_t rate, burst;
} bucket_t;

static bucket_t bucket(kova_resource_group_t *g, kova_cpu_lane_t lane) {
    kova_group_shared_t *s = g->shared;
    if (lane == KOVA_CPU_CLEANUP)
        return (bucket_t){&s->cleanup, s->cleanup_rate_ns, s->cleanup_burst_ns};
    if (lane == KOVA_CPU_DEADLINE)
        return (bucket_t){&s->deadline, g->deadline_rate_ns, KOVA_CPU_BASE_NS};
    return (bucket_t){&s->cpu, g->cpu_rate_ns, g->cpu_burst_ns};
}

static void deposit(bucket_t b, uint64_t amount) {
    kova_cpu_authority_t *a = b.authority;
    uint64_t room = b.burst - a->outstanding_ns - a->available_ns;
    a->available_ns += amount < room ? amount : room;
}

static void refill(bucket_t b, uint64_t now) {
    kova_cpu_authority_t *a = b.authority;
    if (b.rate == UINT64_MAX || now <= a->last_refill_ns) return;
    uint64_t produced = mul_div_rem_u64(now - a->last_refill_ns, b.rate, &a->refill_remainder);
    a->last_refill_ns = now;
    uint64_t paid = produced < a->debt_ns ? produced : a->debt_ns;
    a->debt_ns -= paid;
    deposit(b, produced - paid);
}

static void constrain(bucket_t b, uint64_t now, uint64_t *grant, uint64_t *minimum) {
    if (b.rate == UINT64_MAX) return;
    refill(b, now);
    if (b.burst < *minimum) *minimum = b.burst;
    if (!b.rate || b.authority->debt_ns) *grant = 0;
    else if (b.authority->available_ns < *grant) *grant = b.authority->available_ns;
}

static void debit(bucket_t b, uint64_t grant) {
    ++b.authority->running;
    if (b.rate == UINT64_MAX) return;
    b.authority->available_ns -= grant;
    b.authority->outstanding_ns += grant;
}

static void throttle(kova_credit_stats_t *stats, uint64_t now, bool blocked) {
    if (blocked) {
        stats->throttle_count = add_sat(stats->throttle_count, 1);
        if (!stats->throttled) stats->throttle_start_ns = now;
    } else if (stats->throttled && now > stats->throttle_start_ns) {
        stats->throttle_ns = add_sat(stats->throttle_ns, now - stats->throttle_start_ns);
    }
    stats->throttled = blocked;
}

/* Called with the full path locked. A queue probe can refill but never
 * owns a grant. Dispatch must still validate and debit atomically. */
static uint64_t eligible_grant(credit_path_t *path, kova_cpu_lane_t lane,
                               uint64_t quantum_ns, uint64_t now) {
    bool deadline = lane == KOVA_CPU_DEADLINE;
    kova_cpu_lane_t primary = deadline ? KOVA_CPU_ORDINARY : lane;
    uint64_t grant = quantum_ns < KOVA_CPU_MAX_NS ? quantum_ns : KOVA_CPU_MAX_NS;
    uint64_t minimum = KOVA_CPU_MIN_NS;
    for (unsigned i = 0; i < path->count; ++i) {
        kova_resource_group_t *g = path->nodes[i];
        bucket_t b = bucket(g, primary);
        constrain(b, now, &grant, &minimum);
        if (deadline) constrain(bucket(g, lane), now, &grant, &minimum);
        if (g->shared->active_running >= g->max_parallelism ||
            atomic_load_explicit(&g->lifecycle, memory_order_acquire) == KOVA_GROUP_RETIRED)
            grant = 0;
    }
    return grant >= minimum ? grant : 0;
}

bool kova_credit_cleanup_ready(kova_resource_group_t *group) {
    credit_path_t path;
    path_lock(&path, group);
    uint64_t now = keel_monotonic_now_ns();
    bool ready = eligible_grant(&path, KOVA_CPU_CLEANUP, KOVA_CPU_CLEANUP_NS, now) != 0;
    for (unsigned i = 0; !ready && i < path.count; ++i) {
        kova_credit_stats_t *stats = &path.nodes[i]->shared->stats[KOVA_CPU_CLEANUP];
        if (!stats->throttled) throttle(stats, now, true);
    }
    path_unlock(&path);
    return ready;
}

bool kova_credit_reserve(kova_resource_group_t *group, kova_cpu_lane_t lane,
                         uint64_t quantum_ns, uint64_t now, kova_run_lease_t *out) {
    if (!group || !group->shared || !out || (unsigned)lane > KOVA_CPU_DEADLINE) return false;
    bool deadline = lane == KOVA_CPU_DEADLINE;
    kova_cpu_lane_t primary = deadline ? KOVA_CPU_ORDINARY : lane;
    credit_path_t path;
    path_lock(&path, group);
    uint64_t grant = eligible_grant(&path, lane, quantum_ns, now);
    bool admitted = grant != 0;
    for (unsigned i = 0; i < path.count; ++i) {
        kova_resource_group_t *g = path.nodes[i];
        kova_credit_stats_t *stats = &g->shared->stats[lane];
        throttle(stats, now, !admitted);
        if (!admitted) continue;
        ++g->shared->active_running;
        debit(bucket(g, primary), grant);
        if (deadline) debit(bucket(g, lane), grant);
        stats->cpu_reserved_ns = add_sat(stats->cpu_reserved_ns, grant);
    }
    if (admitted) {
        atomic_fetch_add_explicit(&group->refs, 1, memory_order_relaxed);
        *out = (kova_run_lease_t){
            .group = group, .group_generation = group->generation,
            .lease_id = ++group->shared->next_lease_id, .reserved_cpu_ns = grant,
            .start_wall_ns = now, .dispatch_limit_ns = add_sat(now, grant), .lane = lane
        };
    }
    path_unlock(&path);
    return admitted;
}

/* Emergency cleanup cannot depend on tokens or admission slots. A
 * zero-reservation lease charges all actual CPU to cleanup (including debt)
 * and still occupies exactly one execution slot along the entire path. */
bool kova_credit_emergency(kova_resource_group_t *group, uint64_t now, kova_run_lease_t *out) {
    credit_path_t path;
    path_lock(&path, group);
    for (unsigned i = 0; i < path.count; ++i) {
        kova_resource_group_t *g = path.nodes[i];
        if (g->shared->active_running >= g->max_parallelism) {
            path_unlock(&path);
            return false;
        }
    }
    for (unsigned i = 0; i < path.count; ++i) {
        kova_group_shared_t *s = path.nodes[i]->shared;
        ++s->active_running;
        ++s->cleanup.running;
    }
    atomic_fetch_add_explicit(&group->refs, 1, memory_order_relaxed);
    *out = (kova_run_lease_t){
        .group = group, .group_generation = group->generation,
        .lease_id = ++group->shared->next_lease_id, .start_wall_ns = now,
        .dispatch_limit_ns = UINT64_MAX, .lane = KOVA_CPU_CLEANUP, .flags = KOVA_CREDIT_EMERGENCY
    };
    path_unlock(&path);
    return true;
}

static void settle_bucket(bucket_t b, uint64_t now, uint64_t reserved, uint64_t actual) {
    kova_cpu_authority_t *a = b.authority;
    refill(b, now);
    --a->running;
    if (b.rate == UINT64_MAX) return;
    a->outstanding_ns -= reserved;
    if (actual <= reserved) {
        deposit(b, reserved - actual);
    } else {
        uint64_t excess = actual - reserved;
        uint64_t paid = excess < a->available_ns ? excess : a->available_ns;
        a->available_ns -= paid;
        a->debt_ns = add_sat(a->debt_ns, excess - paid);
    }
}

void kova_credit_settle(kova_run_lease_t *lease, uint64_t now, uint64_t actual) {
    kova_resource_group_t *group = lease->group;
    if (!group || group->generation != lease->group_generation) return;
    uint64_t reserved = lease->reserved_cpu_ns;
    kova_cpu_lane_t lane = lease->lane;
    credit_path_t path;
    path_lock(&path, group);
    for (unsigned i = 0; i < path.count; ++i) {
        kova_resource_group_t *g = path.nodes[i];
        kova_credit_stats_t *stats = &g->shared->stats[lane];
        --g->shared->active_running;
        settle_bucket(bucket(g, lane), now, reserved, actual);
        if (lane == KOVA_CPU_DEADLINE)
            settle_bucket(bucket(g, KOVA_CPU_ORDINARY), now, reserved, actual);
        if (lease->flags & CREDIT_WALL_SAMPLE)
            g->shared->conservative_wall_samples = add_sat(g->shared->conservative_wall_samples, 1);
        if (lease->flags & KOVA_CREDIT_EMERGENCY)
            stats->emergency_cpu_ns = add_sat(stats->emergency_cpu_ns, actual);
        if (lease->flags & KOVA_CREDIT_COMPENSATION)
            stats->compensation_cpu_ns = add_sat(stats->compensation_cpu_ns, actual);
        stats->cpu_actual_ns = add_sat(stats->cpu_actual_ns, actual);
        if (actual > reserved)
            stats->cpu_overshoot_ns = add_sat(stats->cpu_overshoot_ns, actual - reserved);
        else
            stats->cpu_refunded_ns = add_sat(stats->cpu_refunded_ns, reserved - actual);
    }
    lease->group = NULL;
    path_unlock(&path);
    atomic_fetch_sub_explicit(&group->refs, 1, memory_order_release);
}

/* Admission.gate is outermost. The registered cleanup lanes are still
 * authoritative for the scheduler, independent of the group slots here. */
bool kova_credit_admit(ready_task_t *task, kova_resource_group_t *group) {
    if (!group->shared) return false;
    bool cleanup = task->admission_lane != KEEL_ADMISSION_NORMAL;
    credit_path_t path;
    path_lock(&path, group);
    for (unsigned i = 0; i < path.count; ++i) {
        kova_resource_group_t *g = path.nodes[i];
        uint32_t state = atomic_load_explicit(&g->lifecycle, memory_order_acquire);
        if (state == KOVA_GROUP_RETIRED ||
            (cleanup ? g->shared->cleanup_tasks >= g->shared->cleanup_slots
                     : state != KOVA_GROUP_OPEN || !g->cpu_rate_ns)) {
            path_unlock(&path);
            return false;
        }
    }
    for (unsigned i = 0; i < path.count; ++i) {
        kova_group_shared_t *s = path.nodes[i]->shared;
        if (cleanup) ++s->cleanup_tasks;
        else ++s->live_tasks;
    }
    atomic_fetch_add_explicit(&group->refs, 1, memory_order_relaxed);
    task->group = group;
    task->resource_ticket = (kova_resource_ticket_t){
        .resource_id = group->id, .generation = group->generation, .amount = 1,
        .serial = task->task_id, .kind = cleanup ? KOVA_RES_CLEANUP : KOVA_RES_LIVE_TASK,
        .state = KOVA_TICKET_RESERVED, .owner = group
    };
    path_unlock(&path);
    return true;
}

void kova_credit_retire(ready_task_t *task, bool completed) {
    kova_resource_group_t *group = task->group;
    if (!group) return;
    kova_resource_ticket_t *ticket = &task->resource_ticket;
    uint32_t expected = completed ? KOVA_TICKET_COMMITTED : KOVA_TICKET_RESERVED;
    if (ticket->owner != group || ticket->generation != group->generation ||
        !atomic_compare_exchange_strong(&ticket->state, &expected,
            completed ? KOVA_TICKET_SETTLED : KOVA_TICKET_ROLLED_BACK))
        keel_rt_fatal_trap("invalid native resource ticket retirement");
    credit_path_t path;
    path_lock(&path, group);
    for (unsigned i = 0; i < path.count; ++i) {
        kova_group_shared_t *s = path.nodes[i]->shared;
        if (ticket->kind == KOVA_RES_CLEANUP) --s->cleanup_tasks;
        else --s->live_tasks;
    }
    path_unlock(&path);
    ticket->owner = NULL;
    task->group = NULL;
    atomic_fetch_sub_explicit(&group->refs, 1, memory_order_release);
}

/* Match rt_execution_facts.c's private sample(true) without entering the
 * optional task-meter lookup. UINT64_MAX denotes a missing sample. */
uint64_t kova_credit_thread_cpu_ns(void) {
#if defined(__APPLE__)
    uint64_t ns = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID);
    return ns ? ns : UINT64_MAX;
#elif defined(_WIN32)
    FILETIME created, exited, kernel, user;
    if (!GetThreadTimes(GetCurrentThread(), &created, &exited, &kernel, &user))
        return UINT64_MAX;
    uint64_t k = ((uint64_t)kernel.dwHighDateTime << 32) | kernel.dwLowDateTime;
    uint64_t u = ((uint64_t)user.dwHighDateTime << 32) | user.dwLowDateTime;
    return (k + u) * 100;
#elif defined(CLOCK_THREAD_CPUTIME_ID)
    struct timespec ts;
    if (!clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts))
        return (uint64_t)ts.tv_sec * KOVA_CPU_PERIOD_NS + (uint64_t)ts.tv_nsec;
    return UINT64_MAX;
#else
    return UINT64_MAX;
#endif
}

void kova_fair_settle(ws_worker_t *worker, kova_run_lease_t *lease,
                      uint64_t end_wall_ns, uint64_t end_cpu_ns) {
    (void)worker;
    uint64_t actual;
    if (end_cpu_ns != UINT64_MAX && end_cpu_ns > lease->start_cpu_ns) {
        actual = end_cpu_ns - lease->start_cpu_ns;
    } else {
        lease->flags |= CREDIT_WALL_SAMPLE;
        actual = end_wall_ns > lease->start_wall_ns ? end_wall_ns - lease->start_wall_ns : 0;
    }
    kova_credit_settle(lease, end_wall_ns, actual);
}

static kova_credit_worker_t *worker_state(ws_worker_t *worker) {
    ready_sched_t *sched = worker->sched;
    kova_credit_worker_t *states = (void *)(sched->workers + sched->num_workers);
    return &states[worker->index];
}

void kova_credit_worker_init(ws_worker_t *worker) {
    atomic_init(&worker_state(worker)->runnable, 0);
}

void kova_credit_worker_destroy(ws_worker_t *worker) {
    if (kova_credit_pending(worker))
        keel_rt_fatal_trap("managed work remains after scheduler drain");
}

bool kova_credit_pending(ws_worker_t *worker) {
    return atomic_load_explicit(&worker_state(worker)->runnable, memory_order_acquire) != 0;
}

/* Count once before initial publication and consume only on grant. Batch
 * moves, steals and throttled requeues all retain the same logical owner. */
void kova_credit_publish(ready_task_t *task) {
    if (task->sched->local_obs) return;
    ws_worker_t *home = &task->sched->workers[task->obs_owner->worker_id];
    atomic_fetch_add_explicit(&worker_state(home)->runnable, 1, memory_order_release);
}

void kova_credit_taken(ready_task_t *task) {
    if (task->sched->local_obs) return;
    ws_worker_t *home = &task->sched->workers[task->obs_owner->worker_id];
    if (!atomic_fetch_sub_explicit(&worker_state(home)->runnable, 1, memory_order_acq_rel))
        keel_rt_fatal_trap("native runnable count underflow");
}
