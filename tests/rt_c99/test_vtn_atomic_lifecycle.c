#include "rt_stackless_internal.h"

#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #cond);         \
            abort();                                                           \
        }                                                                      \
    } while (0)

extern void kova_sl_wait_wake(void* task, int32_t status);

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
        task->task = keel_sl_current_ctx()->sched_task_view;
        atomic_store_explicit(&task->arm_published, 1, memory_order_release);
        if (keel_sl_park_commit(keel_sl_current_ctx(), KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL) !=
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
        kova_sl_wait_wake(park_tasks[i].task, WAKE_STATUS);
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

int main(void) {
    int64_t baseline_active = keel_sl_global_stats().active;
    run_normal_stress(baseline_active);
    shutdown_spawn_race(baseline_active);
    shutdown_park_race(baseline_active);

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
