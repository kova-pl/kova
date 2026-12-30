#include "rt_stackless_internal.h"

#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #cond);         \
            abort();                                                           \
        }                                                                      \
    } while (0)

extern void kova_sl_wait_wake(void* task, int32_t status);
extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen);
extern int32_t kova_sl_wait_wake_cancel(void* task);
extern void* keel_offload_pool_create(size_t workers, size_t queue_cap);
extern void keel_offload_pool_destroy(void* pool);
extern void* kova_sl_sched_raw_ptr(uintptr_t handle);
extern void* kova_sl_sched_reg_acquire(uintptr_t handle, void** out_sched);
extern void kova_sl_sched_reg_release(void* slot);
extern void kova_sl_sched_reg_test_set_slot_gen(uintptr_t handle, uint64_t gen);

enum {
    WORKERS = 8,
    PRODUCERS = 4,
    SIMPLE_TASKS = 120000,
    YIELD_TASKS = 40000,
    PARK_TASKS = 30000,
    TIMER_TASKS = 10000,
    NORMAL_TASKS = SIMPLE_TASKS + YIELD_TASKS + PARK_TASKS + TIMER_TASKS,
    WAKE_STATUS = 4242,
    SHUTDOWN_WORKERS = 4,
    RACE_PARENTS = 2048,
    RACE_CHILDREN = 4,
    RACE_PARK_TASKS = 4096,
};

static atomic_int duplicate_dispatches;
static atomic_int unexpected_polls;
static atomic_int unexpected_events;
static atomic_int lost_wakes;
static atomic_int duplicate_drops;
static atomic_int spawn_failures;

typedef struct {
    atomic_int in_poll;
    atomic_int polls;
} simple_task_t;

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    atomic_int in_poll;
    atomic_int polls;
    atomic_int drops;
} yield_task_t;

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* task;
    uint32_t gen;
    atomic_int in_poll;
    atomic_int polls;
    atomic_int drops;
    atomic_int arm_published;
} park_task_t;

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    _Atomic uint64_t deadline;
    atomic_int in_poll;
    atomic_int polls;
    atomic_int drops;
} timer_task_t;

static simple_task_t simple_tasks[SIMPLE_TASKS];
static yield_task_t yield_tasks[YIELD_TASKS];
static park_task_t park_tasks[PARK_TASKS];
static timer_task_t timer_tasks[TIMER_TASKS];

static void poll_enter(atomic_int* in_poll) {
    if (atomic_exchange_explicit(in_poll, 1, memory_order_acq_rel))
        atomic_fetch_add_explicit(&duplicate_dispatches, 1, memory_order_relaxed);
}

static void poll_leave(atomic_int* in_poll) {
    atomic_store_explicit(in_poll, 0, memory_order_release);
}

static void* simple_entry(void* raw) {
    simple_task_t* task = raw;
    poll_enter(&task->in_poll);
    if (atomic_fetch_add_explicit(&task->polls, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
    poll_leave(&task->in_poll);
    return NULL;
}

static void yield_destroy(void* raw) {
    yield_task_t* task = raw;
    if (atomic_fetch_add_explicit(&task->drops, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&duplicate_drops, 1, memory_order_relaxed);
}

static void yield_resume(void* raw) {
    yield_task_t* task = raw;
    poll_enter(&task->in_poll);
    int poll = atomic_fetch_add_explicit(&task->polls, 1, memory_order_relaxed);
    if (poll == 0) {
        if (keel_sl_yield_arm() != KEEL_SL_PENDING)
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
    } else if (poll == 1) {
        task->resume = NULL;
    } else {
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
    }
    poll_leave(&task->in_poll);
}

static void* yield_entry(void* raw) {
    yield_task_t* task = raw;
    task->resume = yield_resume;
    task->destroy = yield_destroy;
    return task;
}

static void park_destroy(void* raw) {
    park_task_t* task = raw;
    if (atomic_fetch_add_explicit(&task->drops, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&duplicate_drops, 1, memory_order_relaxed);
}

static void park_resume(void* raw) {
    park_task_t* task = raw;
    poll_enter(&task->in_poll);
    int poll = atomic_fetch_add_explicit(&task->polls, 1, memory_order_relaxed);
    if (poll == 0) {
        keel_task_ctx_t* ctx = keel_sl_current_ctx();
        task->task = ctx->sched_task_view;
        task->gen = kova_sl_task_begin_wait_gen(ctx);
        atomic_store_explicit(&task->arm_published, 1, memory_order_release);
        if (keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL) !=
            KEEL_POLL_PENDING)
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
    } else if (poll == 1) {
        if (keel_sl_last_status() != (int64_t)WAKE_STATUS)
            atomic_fetch_add_explicit(&lost_wakes, 1, memory_order_relaxed);
        task->resume = NULL;
    } else {
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
    }
    poll_leave(&task->in_poll);
}

static void* park_entry(void* raw) {
    park_task_t* task = raw;
    task->resume = park_resume;
    task->destroy = park_destroy;
    return task;
}

static void timer_destroy(void* raw) {
    timer_task_t* task = raw;
    if (atomic_fetch_add_explicit(&task->drops, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&duplicate_drops, 1, memory_order_relaxed);
}

static void timer_resume(void* raw) {
    timer_task_t* task = raw;
    poll_enter(&task->in_poll);
    int poll = atomic_fetch_add_explicit(&task->polls, 1, memory_order_relaxed);
    if (poll == 0) {
        uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(1000000);
        atomic_store_explicit(&task->deadline, deadline, memory_order_relaxed);
        if (keel_sl_park_commit(keel_sl_current_ctx(), KEEL_SL_PARK_TIMER, deadline, NULL, NULL) !=
            KEEL_POLL_PENDING)
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
    } else if (poll == 1) {
        if (keel_monotonic_now_ns() <
            atomic_load_explicit(&task->deadline, memory_order_relaxed))
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
        task->resume = NULL;
    } else {
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
    }
    poll_leave(&task->in_poll);
}

static void* timer_entry(void* raw) {
    timer_task_t* task = raw;
    task->resume = timer_resume;
    task->destroy = timer_destroy;
    return task;
}

typedef struct {
    keel_sl_sched_t* sched;
    unsigned simple_begin, simple_end;
    unsigned yield_begin, yield_end;
    unsigned park_begin, park_end;
    unsigned timer_begin, timer_end;
} producer_t;

static void spawn_producer_range(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry,
                                 void* tasks, size_t stride, unsigned begin, unsigned end) {
    for (unsigned i = begin; i < end; ++i) {
        void* task = (void*)((char*)tasks + (size_t)i * stride);
        if (keel_sl_sched_spawn(sched, entry, task) != KEEL_SPAWN_OK)
            atomic_fetch_add_explicit(&spawn_failures, 1, memory_order_relaxed);
    }
}

static void* producer_main(void* raw) {
    producer_t* producer = raw;
    spawn_producer_range(producer->sched, simple_entry, simple_tasks, sizeof(simple_tasks[0]),
                         producer->simple_begin, producer->simple_end);
    spawn_producer_range(producer->sched, yield_entry, yield_tasks, sizeof(yield_tasks[0]),
                         producer->yield_begin, producer->yield_end);
    spawn_producer_range(producer->sched, park_entry, park_tasks, sizeof(park_tasks[0]),
                         producer->park_begin, producer->park_end);
    spawn_producer_range(producer->sched, timer_entry, timer_tasks, sizeof(timer_tasks[0]),
                         producer->timer_begin, producer->timer_end);
    return NULL;
}

static void* waker_main(void* raw) {
    (void)raw;
    uint64_t limit = keel_monotonic_now_ns() + UINT64_C(60000000000);
    for (unsigned i = 0; i < PARK_TASKS; ++i) {
        while (atomic_load_explicit(&park_tasks[i].arm_published, memory_order_acquire) == 0) {
            if (keel_monotonic_now_ns() >= limit) abort();
            keel_wait_spin_yield();
        }
        CHECK(kova_sl_wait_wake_gen(park_tasks[i].task, WAKE_STATUS, park_tasks[i].gen) == 1);
    }
    return NULL;
}

static void init_normal_tasks(void) {
    for (unsigned i = 0; i < SIMPLE_TASKS; ++i) {
        atomic_init(&simple_tasks[i].in_poll, 0);
        atomic_init(&simple_tasks[i].polls, 0);
    }
    for (unsigned i = 0; i < YIELD_TASKS; ++i) {
        atomic_init(&yield_tasks[i].in_poll, 0);
        atomic_init(&yield_tasks[i].polls, 0);
        atomic_init(&yield_tasks[i].drops, 0);
    }
    for (unsigned i = 0; i < PARK_TASKS; ++i) {
        atomic_init(&park_tasks[i].in_poll, 0);
        atomic_init(&park_tasks[i].polls, 0);
        atomic_init(&park_tasks[i].drops, 0);
        atomic_init(&park_tasks[i].arm_published, 0);
    }
    for (unsigned i = 0; i < TIMER_TASKS; ++i) {
        atomic_init(&timer_tasks[i].in_poll, 0);
        atomic_init(&timer_tasks[i].polls, 0);
        atomic_init(&timer_tasks[i].drops, 0);
        atomic_init(&timer_tasks[i].deadline, 0);
    }
}

static void run_normal_stress(int64_t baseline_active) {
    init_normal_tasks();
    keel_sl_sched_t* sched = keel_sl_sched_create(WORKERS, 0);
    CHECK(sched != NULL);

    pthread_t producers[PRODUCERS];
    pthread_t waker;
    producer_t work[PRODUCERS];
    const unsigned simple_chunk = SIMPLE_TASKS / PRODUCERS;
    const unsigned yield_chunk = YIELD_TASKS / PRODUCERS;
    const unsigned park_chunk = PARK_TASKS / PRODUCERS;
    const unsigned timer_chunk = TIMER_TASKS / PRODUCERS;

    CHECK(pthread_create(&waker, NULL, waker_main, NULL) == 0);
    for (unsigned i = 0; i < PRODUCERS; ++i) {
        work[i] = (producer_t){
            .sched = sched,
            .simple_begin = i * simple_chunk,
            .simple_end = (i + 1) * simple_chunk,
            .yield_begin = i * yield_chunk,
            .yield_end = (i + 1) * yield_chunk,
            .park_begin = i * park_chunk,
            .park_end = (i + 1) * park_chunk,
            .timer_begin = i * timer_chunk,
            .timer_end = (i + 1) * timer_chunk,
        };
        CHECK(pthread_create(&producers[i], NULL, producer_main, &work[i]) == 0);
    }
    for (unsigned i = 0; i < PRODUCERS; ++i) CHECK(pthread_join(producers[i], NULL) == 0);
    CHECK(pthread_join(waker, NULL) == 0);

    uint64_t limit = keel_monotonic_now_ns() + UINT64_C(60000000000);
    CHECK(keel_sl_sched_wait_idle(sched, (int64_t)limit) == 1);

    keel_sl_stats_t stats = keel_sl_sched_stats(sched);
    CHECK(stats.spawned == NORMAL_TASKS);
    CHECK(stats.completed == NORMAL_TASKS);
    CHECK(stats.active == 0);
    CHECK(keel_sl_global_stats().active == baseline_active);

    for (unsigned i = 0; i < SIMPLE_TASKS; ++i)
        CHECK(atomic_load_explicit(&simple_tasks[i].polls, memory_order_relaxed) == 1);
    for (unsigned i = 0; i < YIELD_TASKS; ++i) {
        CHECK(atomic_load_explicit(&yield_tasks[i].polls, memory_order_relaxed) == 2);
        CHECK(atomic_load_explicit(&yield_tasks[i].drops, memory_order_relaxed) == 1);
        CHECK(yield_tasks[i].resume == NULL);
    }
    for (unsigned i = 0; i < PARK_TASKS; ++i) {
        CHECK(atomic_load_explicit(&park_tasks[i].polls, memory_order_relaxed) == 2);
        CHECK(atomic_load_explicit(&park_tasks[i].drops, memory_order_relaxed) == 1);
        CHECK(atomic_load_explicit(&park_tasks[i].arm_published, memory_order_relaxed) == 1);
        CHECK(park_tasks[i].resume == NULL);
    }
    for (unsigned i = 0; i < TIMER_TASKS; ++i) {
        CHECK(atomic_load_explicit(&timer_tasks[i].polls, memory_order_relaxed) == 2);
        CHECK(atomic_load_explicit(&timer_tasks[i].drops, memory_order_relaxed) == 1);
        CHECK(timer_tasks[i].resume == NULL);
    }
    keel_sl_sched_destroy(sched);
    CHECK(keel_sl_global_stats().active == baseline_active);
}

typedef struct race_child {
    atomic_int in_poll;
    atomic_int polls;
} race_child_t;

typedef struct {
    keel_sl_sched_t* sched;
    race_child_t* children;
    unsigned child_count;
    atomic_int in_poll;
} race_parent_t;

static atomic_int race_parents_started;
static atomic_int race_children_accepted;
static atomic_int race_children_rejected;
static atomic_int race_children_started;

static void* race_child_entry(void* raw) {
    race_child_t* child = raw;
    poll_enter(&child->in_poll);
    if (atomic_fetch_add_explicit(&child->polls, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&race_children_started, 1, memory_order_relaxed);
    poll_leave(&child->in_poll);
    return NULL;
}

static void* race_parent_entry(void* raw) {
    race_parent_t* parent = raw;
    poll_enter(&parent->in_poll);
    atomic_fetch_add_explicit(&race_parents_started, 1, memory_order_relaxed);
    for (unsigned i = 0; i < parent->child_count; ++i) {
        int32_t status =
            keel_sl_sched_spawn(parent->sched, race_child_entry, &parent->children[i]);
        if (status == KEEL_SPAWN_OK) {
            atomic_fetch_add_explicit(&race_children_accepted, 1, memory_order_relaxed);
        } else if (status == KEEL_SPAWN_SHUTTING_DOWN || status == KEEL_SPAWN_OVERLOADED) {
            atomic_fetch_add_explicit(&race_children_rejected, 1, memory_order_relaxed);
        } else {
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
        }
    }
    poll_leave(&parent->in_poll);
    return NULL;
}

static void shutdown_spawn_race(int64_t baseline_active) {
    keel_sl_sched_t* sched = keel_sl_sched_create(SHUTDOWN_WORKERS, 0);
    CHECK(sched != NULL);
    race_parent_t* parents = calloc(RACE_PARENTS, sizeof(*parents));
    race_child_t* children = calloc((size_t)RACE_PARENTS * RACE_CHILDREN, sizeof(*children));
    CHECK(parents && children);
    for (unsigned i = 0; i < RACE_PARENTS; ++i) {
        atomic_init(&parents[i].in_poll, 0);
        parents[i].sched = sched;
        parents[i].children = &children[i * RACE_CHILDREN];
        parents[i].child_count = RACE_CHILDREN;
    }
    for (unsigned i = 0; i < (unsigned)RACE_PARENTS * RACE_CHILDREN; ++i) {
        atomic_init(&children[i].in_poll, 0);
        atomic_init(&children[i].polls, 0);
    }
    for (unsigned i = 0; i < RACE_PARENTS; ++i)
        CHECK(keel_sl_sched_spawn(sched, race_parent_entry, &parents[i]) == KEEL_SPAWN_OK);

    uint64_t limit = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (atomic_load_explicit(&race_parents_started, memory_order_relaxed) == 0) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    keel_sl_sched_destroy(sched);
    CHECK(keel_sl_global_stats().active == baseline_active);
    int parents_started = atomic_load_explicit(&race_parents_started, memory_order_relaxed);
    int accepted = atomic_load_explicit(&race_children_accepted, memory_order_relaxed);
    int rejected = atomic_load_explicit(&race_children_rejected, memory_order_relaxed);
    CHECK(accepted + rejected == parents_started * RACE_CHILDREN);
    CHECK(atomic_load_explicit(&race_children_started, memory_order_relaxed) <= accepted);
    free(parents);
    free(children);
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* task;
    atomic_int in_poll;
    atomic_int polls;
    atomic_int drops;
} race_park_task_t;

static atomic_int race_park_entered;
static atomic_int race_park_drops;

static void race_park_destroy(void* raw) {
    race_park_task_t* task = raw;
    if (atomic_fetch_add_explicit(&task->drops, 1, memory_order_relaxed) != 0)
        atomic_fetch_add_explicit(&duplicate_drops, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&race_park_drops, 1, memory_order_relaxed);
}

static void race_park_resume(void* raw) {
    race_park_task_t* task = raw;
    poll_enter(&task->in_poll);
    int poll = atomic_fetch_add_explicit(&task->polls, 1, memory_order_relaxed);
    if (poll == 0) {
        task->task = keel_sl_current_ctx()->sched_task_view;
        atomic_fetch_add_explicit(&race_park_entered, 1, memory_order_relaxed);
        if (keel_sl_park_commit(keel_sl_current_ctx(), KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL) !=
            KEEL_POLL_PENDING)
            atomic_fetch_add_explicit(&unexpected_events, 1, memory_order_relaxed);
    } else {
        atomic_fetch_add_explicit(&unexpected_polls, 1, memory_order_relaxed);
        task->resume = NULL;
    }
    poll_leave(&task->in_poll);
}

static void* race_park_entry(void* raw) {
    race_park_task_t* task = raw;
    task->resume = race_park_resume;
    task->destroy = race_park_destroy;
    return task;
}

static void shutdown_park_race(int64_t baseline_active) {
    keel_sl_sched_t* sched = keel_sl_sched_create(SHUTDOWN_WORKERS, 0);
    CHECK(sched != NULL);
    race_park_task_t* tasks = calloc(RACE_PARK_TASKS, sizeof(*tasks));
    CHECK(tasks != NULL);
    for (unsigned i = 0; i < RACE_PARK_TASKS; ++i) {
        atomic_init(&tasks[i].in_poll, 0);
        atomic_init(&tasks[i].polls, 0);
        atomic_init(&tasks[i].drops, 0);
    }
    for (unsigned i = 0; i < RACE_PARK_TASKS; ++i)
        CHECK(keel_sl_sched_spawn(sched, race_park_entry, &tasks[i]) == KEEL_SPAWN_OK);

    uint64_t limit = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (atomic_load_explicit(&race_park_entered, memory_order_relaxed) < 16) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    keel_sl_sched_destroy(sched);
    CHECK(keel_sl_global_stats().active == baseline_active);
    CHECK(atomic_load_explicit(&race_park_drops, memory_order_relaxed) ==
          atomic_load_explicit(&race_park_entered, memory_order_relaxed));
    free(tasks);
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_sl_task_layout_t* task;
    uint32_t gen_a;
    uint32_t gen_b;
    atomic_int polls;
    atomic_int drops;
} gen_guard_task_t;

static void gen_guard_destroy(void* raw) {
    gen_guard_task_t* t = raw;
    atomic_fetch_add_explicit(&t->drops, 1, memory_order_relaxed);
}

static void gen_guard_resume(void* raw) {
    gen_guard_task_t* t = raw;
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    int poll = atomic_fetch_add_explicit(&t->polls, 1, memory_order_relaxed);
    if (poll == 0) {
        t->task = ctx->sched_task_view;
        t->gen_a = kova_sl_task_begin_wait_gen(ctx);
        CHECK(t->gen_a != 0u);
        keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
    } else if (poll == 1) {
        CHECK(keel_sl_last_status() == 111);
        kova_sl_task_invalidate_wait_gen(ctx, t->gen_a);
        t->gen_b = kova_sl_task_begin_wait_gen(ctx);
        CHECK(t->gen_b != 0u && t->gen_b != t->gen_a);
        keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
    } else if (poll == 2) {
        CHECK(keel_sl_last_status() == 222);
        t->resume = NULL;
    } else {
        abort();
    }
}

static void* gen_guard_entry(void* raw) {
    gen_guard_task_t* t = raw;
    t->resume = gen_guard_resume;
    t->destroy = gen_guard_destroy;
    return t;
}

extern int32_t kova_sl_local_step(keel_sl_sched_t* sched);

static void test_f6_gen_zero_and_stale_rejected(int64_t baseline_active) {
    keel_sl_sched_t* sched = keel_sl_sched_create_local(1);
    CHECK(sched != NULL);
    gen_guard_task_t t = {0};
    atomic_init(&t.polls, 0);
    atomic_init(&t.drops, 0);
    CHECK(keel_sl_sched_spawn(sched, gen_guard_entry, &t) == KEEL_SPAWN_OK);
    CHECK(kova_sl_local_step(sched) == 1);
    CHECK(t.task != NULL && t.gen_a != 0u);

    /* Legacy gen==0 notifications must not wake, alter status, or unlink. */
    kova_sl_wait_wake(t.task, 999);
    CHECK(kova_sl_wait_wake_gen(t.task, 999, 0u) == 0);
    keel_task_ctx_t fake_ctx = {0};
    fake_ctx.sched_task_view = t.task;
    keel_sl_park_notify(&fake_ctx, 999, 0);
    CHECK(t.task->run.state == 0);
    CHECK(t.task->status != 999);
    CHECK(kova_sl_local_step(sched) == 0);

    /* Valid generation A wakes suspension A. */
    CHECK(kova_sl_wait_wake_gen(t.task, 111, t.gen_a) == 1);
    CHECK(kova_sl_local_step(sched) == 1);
    CHECK(t.gen_b != 0u && t.gen_b != t.gen_a);

    /* Delayed duplicate for suspension A must be rejected while parked on B. */
    CHECK(kova_sl_wait_wake_gen(t.task, 888, t.gen_a) == 0);
    kova_sl_wait_wake(t.task, 888);
    CHECK(kova_sl_wait_wake_gen(t.task, 888, 0u) == 0);
    keel_sl_park_notify(&fake_ctx, 888, 0);
    CHECK(t.task->status == 111);
    CHECK(kova_sl_local_step(sched) == 0);

    /* Valid generation B completes suspension B. */
    CHECK(kova_sl_wait_wake_gen(t.task, 222, t.gen_b) == 1);
    CHECK(kova_sl_local_step(sched) == 1);
    CHECK(atomic_load_explicit(&t.polls, memory_order_relaxed) == 3);
    CHECK(atomic_load_explicit(&t.drops, memory_order_relaxed) == 1);
    keel_sl_sched_destroy(sched);
    CHECK(keel_sl_global_stats().active == baseline_active);
}

typedef struct {
    keel_sl_sched_t* sched;
    atomic_int stop;
    atomic_int accepted;
    atomic_int rejected;
} ext_spawn_arg_t;

static void* ext_noop_entry(void* raw) {
    (void)raw;
    return NULL;
}

static void* ext_spawner_main(void* raw) {
    ext_spawn_arg_t* arg = raw;
    while (!atomic_load_explicit(&arg->stop, memory_order_acquire)) {
        int32_t st = keel_sl_sched_spawn(arg->sched, ext_noop_entry, NULL);
        if (st == KEEL_SPAWN_OK) {
            atomic_fetch_add_explicit(&arg->accepted, 1, memory_order_relaxed);
        } else if (st == KEEL_SPAWN_SHUTTING_DOWN || st == KEEL_SPAWN_OVERLOADED) {
            atomic_fetch_add_explicit(&arg->rejected, 1, memory_order_relaxed);
        } else {
            abort();
        }
    }
    return NULL;
}

static void test_f3_external_destroy_spawn_race(int64_t baseline_active) {
    for (int iter = 0; iter < 64; ++iter) {
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
        CHECK(sched != NULL);
        ext_spawn_arg_t arg = {.sched = sched};
        atomic_init(&arg.stop, 0);
        atomic_init(&arg.accepted, 0);
        atomic_init(&arg.rejected, 0);
        pthread_t threads[4];
        for (int i = 0; i < 4; ++i) CHECK(pthread_create(&threads[i], NULL, ext_spawner_main, &arg) == 0);
        keel_wait_spin_yield();
        keel_sl_sched_destroy(sched);
        /* Post-destroy calls on the closed handle must return SHUTTING_DOWN safely. */
        CHECK(keel_sl_sched_spawn(sched, ext_noop_entry, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
        CHECK(keel_sl_sched_wait_idle(sched, 0) == 0);
        atomic_store_explicit(&arg.stop, 1, memory_order_release);
        for (int i = 0; i < 4; ++i) CHECK(pthread_join(threads[i], NULL) == 0);
    }
    CHECK(keel_sl_global_stats().active == baseline_active);
}

typedef struct {
    keel_sl_sched_t* sched;
    atomic_int done;
} idle_submit_arg_t;

static void* slow_noop_entry(void* raw) {
    (void)raw;
    for (volatile int i = 0; i < 2000; ++i) {}
    return NULL;
}

static void* idle_submit_main(void* raw) {
    idle_submit_arg_t* arg = raw;
    for (int i = 0; i < 20000; ++i) {
        int32_t st = keel_sl_sched_spawn(arg->sched, slow_noop_entry, NULL);
        CHECK(st == KEEL_SPAWN_OK);
    }
    atomic_store_explicit(&arg->done, 1, memory_order_release);
    return NULL;
}

static void test_wait_idle_indefinite_never_fails(int64_t baseline_active) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    CHECK(sched != NULL);
    idle_submit_arg_t arg = {.sched = sched};
    atomic_init(&arg.done, 0);
    pthread_t submitter;
    CHECK(pthread_create(&submitter, NULL, idle_submit_main, &arg) == 0);
    for (int i = 0; i < 200; ++i) {
        CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
        if (atomic_load_explicit(&arg.done, memory_order_acquire)) break;
    }
    CHECK(pthread_join(submitter, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
    keel_sl_sched_destroy(sched);
    CHECK(keel_sl_global_stats().active == baseline_active);
}

typedef struct {
    atomic_int allow_exit;
    atomic_int entered;
} offload_gate_t;

static int64_t offload_gated_fn(void* raw) {
    offload_gate_t* g = raw;
    atomic_store_explicit(&g->entered, 1, memory_order_release);
    while (!atomic_load_explicit(&g->allow_exit, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
    return 77;
}

typedef struct {
    void* pool;
    offload_gate_t* gate;
    keel_cancel_state_t* cancel;
    keel_task_ctx_t* task_ctx;
    int64_t result;
    int32_t status;
    atomic_int armed;
    atomic_int done;
} offload_race_arg_t;

static keel_coro_frame_hdr_t* offload_race_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    offload_race_arg_t* arg = raw;
    arg->task_ctx = ctx;
    keel_coro_frame_hdr_t* frame = keel_sl_offload_run_init(
        ctx, arg->pool, offload_gated_fn, arg->gate, arg->cancel, &arg->result, &arg->status);
    atomic_store_explicit(&arg->armed, 1, memory_order_release);
    if (!frame) atomic_store_explicit(&arg->done, 1, memory_order_release);
    return frame;
}

static void test_offload_cancel_wake_never_lost(int64_t baseline_active) {
    void* pool = keel_offload_pool_create(2, 16);
    CHECK(pool != NULL);
    for (int iter = 0; iter < 128; ++iter) {
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
        CHECK(sched != NULL);
        offload_gate_t gate;
        atomic_init(&gate.allow_exit, 0);
        atomic_init(&gate.entered, 0);
        keel_cancel_state_t cancel;
        keel_cancel_init(&cancel, NULL, 0);
        offload_race_arg_t arg = {
            .pool = pool,
            .gate = &gate,
            .cancel = &cancel,
            .task_ctx = NULL,
            .result = 0,
            .status = -1,
        };
        atomic_init(&arg.armed, 0);
        atomic_init(&arg.done, 0);
        CHECK(keel_sl_sched_spawn_frame(sched, offload_race_init, &arg, NULL) == KEEL_SPAWN_OK);
        uint64_t limit = keel_monotonic_now_ns() + UINT64_C(5000000000);
        while (!atomic_load_explicit(&gate.entered, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
        keel_cancel_trigger(&cancel);
        if (arg.task_ctx && arg.task_ctx->sched_task_view) {
            kova_sl_wait_wake_cancel(arg.task_ctx->sched_task_view);
        }
        /* Release worker concurrently with the cancel poll re-parking. */
        if ((iter & 1) == 0) {
            atomic_store_explicit(&gate.allow_exit, 1, memory_order_release);
        } else {
            for (volatile int s = 0; s < 500; ++s) {}
            atomic_store_explicit(&gate.allow_exit, 1, memory_order_release);
        }
        CHECK(keel_sl_sched_wait_idle(sched, (int64_t)limit) == 1);
        keel_sl_sched_destroy(sched);
    }
    keel_offload_pool_destroy(pool);
    CHECK(keel_sl_global_stats().active == baseline_active);
}

static atomic_int aba_b_ran;

static void* aba_b_entry(void* raw) {
    (void)raw;
    atomic_fetch_add_explicit(&aba_b_ran, 1, memory_order_release);
    return NULL;
}

static void test_f3_handle_aba_and_aligned_blocks(int64_t baseline_active) {
    atomic_init(&aba_b_ran, 0);
    keel_sl_sched_t* handle_a = keel_sl_sched_create(2, 0);
    CHECK(handle_a != NULL);
    void* raw_a = kova_sl_sched_raw_ptr((uintptr_t)handle_a);
    CHECK(raw_a != NULL);
    keel_sl_sched_destroy(handle_a);

    /* Recreate B immediately so it reuses slot 0 (and likely raw_a). */
    keel_sl_sched_t* handle_b = keel_sl_sched_create(2, 0);
    CHECK(handle_b != NULL);
    CHECK(((uintptr_t)handle_a & 0xFFFFu) == ((uintptr_t)handle_b & 0xFFFFu));
    CHECK(handle_a != handle_b);

    /* Delayed external acquisition, spawn, wait_idle, and destroy using A's
     * stale handle must ALL fail without touching B. */
    void* acquired_sched = (void*)(uintptr_t)1;
    CHECK(kova_sl_sched_reg_acquire((uintptr_t)handle_a, &acquired_sched) == NULL);
    CHECK(acquired_sched == NULL);
    CHECK(kova_sl_sched_raw_ptr((uintptr_t)handle_a) == NULL);
    CHECK(keel_sl_sched_spawn(handle_a, aba_b_entry, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
    CHECK(keel_sl_sched_wait_idle(handle_a, 0) == 0);
    keel_sl_sched_destroy(handle_a);
    CHECK(atomic_load_explicit(&aba_b_ran, memory_order_acquire) == 0);

    /* B must remain completely live and healthy. */
    CHECK(keel_sl_sched_spawn(handle_b, aba_b_entry, NULL) == KEEL_SPAWN_OK);
    CHECK(keel_sl_sched_wait_idle(handle_b, 0) == 1);
    CHECK(atomic_load_explicit(&aba_b_ran, memory_order_acquire) == 1);
    keel_sl_sched_destroy(handle_b);

    /* Create 70 simultaneously live schedulers to force dynamic 64-byte-aligned
     * registry block allocation beyond the 64-slot static block. */
    enum { MANY_SCHEDS = 70 };
    keel_sl_sched_t* many[MANY_SCHEDS];
    for (int i = 0; i < MANY_SCHEDS; ++i) {
        many[i] = keel_sl_sched_create_local(1);
        CHECK(many[i] != NULL);
        void* s = NULL;
        void* slot = kova_sl_sched_reg_acquire((uintptr_t)many[i], &s);
        CHECK(slot != NULL && s != NULL);
        CHECK(((uintptr_t)slot & 63u) == 0u);
        kova_sl_sched_reg_release(slot);
    }
    for (int i = 0; i < MANY_SCHEDS; ++i) {
        keel_sl_sched_destroy(many[i]);
    }
    CHECK(keel_sl_global_stats().active == baseline_active);
}

static void test_f3_gen_exhaustion_retires_slot(int64_t baseline_active) {
    enum { GEN_MASK = 0x7FFFFFFFULL };
    atomic_init(&aba_b_ran, 0);
    keel_sl_sched_t* handle_a = keel_sl_sched_create(2, 0);
    CHECK(handle_a != NULL);
    uintptr_t idx_a = (uintptr_t)handle_a & 0xFFFFu;
    keel_sl_sched_t* exhausted = (keel_sl_sched_t*)(((uintptr_t)GEN_MASK << 16) | idx_a);
    kova_sl_sched_reg_test_set_slot_gen((uintptr_t)handle_a, GEN_MASK);
    CHECK(kova_sl_sched_raw_ptr((uintptr_t)exhausted) != NULL);
    CHECK(kova_sl_sched_raw_ptr((uintptr_t)handle_a) == NULL);

    /* Destroying at MAX_GEN must permanently retire the slot instead of wrapping. */
    keel_sl_sched_destroy(exhausted);
    void* tmp = NULL;
    CHECK(kova_sl_sched_reg_acquire((uintptr_t)exhausted, &tmp) == NULL);
    CHECK(kova_sl_sched_raw_ptr((uintptr_t)exhausted) == NULL);

    keel_sl_sched_t* handle_b = keel_sl_sched_create(2, 0);
    CHECK(handle_b != NULL);
    CHECK(((uintptr_t)handle_b & 0xFFFFu) != idx_a);
    CHECK(handle_b != handle_a && handle_b != exhausted);

    /* Both stale handles must stay dead and never touch B. */
    CHECK(keel_sl_sched_spawn(handle_a, aba_b_entry, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
    CHECK(keel_sl_sched_spawn(exhausted, aba_b_entry, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
    CHECK(keel_sl_sched_wait_idle(handle_a, 0) == 0);
    CHECK(keel_sl_sched_wait_idle(exhausted, 0) == 0);
    keel_sl_sched_destroy(handle_a);
    keel_sl_sched_destroy(exhausted);
    CHECK(atomic_load_explicit(&aba_b_ran, memory_order_acquire) == 0);

    CHECK(keel_sl_sched_spawn(handle_b, aba_b_entry, NULL) == KEEL_SPAWN_OK);
    CHECK(keel_sl_sched_wait_idle(handle_b, 0) == 1);
    CHECK(atomic_load_explicit(&aba_b_ran, memory_order_acquire) == 1);
    keel_sl_sched_destroy(handle_b);
    CHECK(keel_sl_global_stats().active == baseline_active);
}

int main(void) {
    int64_t baseline_active = keel_sl_global_stats().active;
    test_f6_gen_zero_and_stale_rejected(baseline_active);
    test_f3_external_destroy_spawn_race(baseline_active);
    test_f3_handle_aba_and_aligned_blocks(baseline_active);
    test_wait_idle_indefinite_never_fails(baseline_active);
    test_offload_cancel_wake_never_lost(baseline_active);
    run_normal_stress(baseline_active);
    shutdown_spawn_race(baseline_active);
    shutdown_park_race(baseline_active);
    test_f3_gen_exhaustion_retires_slot(baseline_active);

    CHECK(atomic_load_explicit(&duplicate_dispatches, memory_order_relaxed) == 0);
    CHECK(atomic_load_explicit(&unexpected_polls, memory_order_relaxed) == 0);
    CHECK(atomic_load_explicit(&unexpected_events, memory_order_relaxed) == 0);
    CHECK(atomic_load_explicit(&lost_wakes, memory_order_relaxed) == 0);
    CHECK(atomic_load_explicit(&duplicate_drops, memory_order_relaxed) == 0);
    CHECK(atomic_load_explicit(&spawn_failures, memory_order_relaxed) == 0);
    printf("atomic lifecycle stress passed: %d tasks, 0 duplicates, 0 lost wakes, 0 active leaks\n",
           NORMAL_TASKS);
    return 0;
}
