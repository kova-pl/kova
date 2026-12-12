#include "keel/runtime/rt_internal.h"
#include "../../runtime/native/rt_sched_deque.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expr); abort(); } } while (0)

enum { CAPACITY = 1024, JOBS = 200000, THIEVES = 8 };

typedef struct {
    size_t ticket;
    atomic_uint claims;
} job_t;

typedef struct {
    kova_sched_deque_t deque;
    job_t* jobs;
    atomic_uint finished;
    atomic_uint stolen;
} test_t;

static void claim(test_t* test, uintptr_t value) {
    job_t* job = (job_t*)value;
    CHECK(job >= test->jobs && job < test->jobs + JOBS);
    CHECK(job->ticket == (size_t)(job - test->jobs) + 1);
    CHECK(atomic_fetch_add_explicit(&job->claims, 1, memory_order_relaxed) == 0);
    atomic_fetch_add_explicit(&test->finished, 1, memory_order_relaxed);
}

static void steal(void* arg) {
    test_t* test = arg;
    while (atomic_load_explicit(&test->finished, memory_order_relaxed) < JOBS) {
        uintptr_t task = kova_sched_deque_steal(&test->deque);
        if (task) {
            atomic_fetch_add_explicit(&test->stolen, 1, memory_order_relaxed);
            claim(test, task);
        }
    }
}

int main(void) {
    test_t test = {0};
    test.deque.slots = calloc(CAPACITY, sizeof(*test.deque.slots));
    test.deque.mask = CAPACITY - 1;
    test.jobs = calloc(JOBS, sizeof(*test.jobs));
    CHECK(test.deque.slots && test.jobs);
    for (size_t i = 0; i < JOBS; ++i) atomic_init(&test.jobs[i].claims, 0);

    // Force the counters through wraparound and exercise the full path.
    test.deque.top = test.deque.bottom = UINT64_MAX - 64;
    CHECK(kova_sched_deque_pop(&test.deque) == 0);
    for (size_t i = 0; i < CAPACITY; ++i) {
        test.jobs[i].ticket = i + 1;
        CHECK(kova_sched_deque_push(&test.deque, (uintptr_t)&test.jobs[i]));
    }
    CHECK(!kova_sched_deque_push(&test.deque, (uintptr_t)&test.jobs[CAPACITY]));

    keel_os_thread_t thieves[THIEVES];
    for (size_t i = 0; i < THIEVES; ++i) CHECK(keel_os_thread_start(&thieves[i], steal, &test));
    while (!atomic_load_explicit(&test.stolen, memory_order_relaxed)) { }
    for (size_t i = CAPACITY; i < JOBS; ++i) {
        test.jobs[i].ticket = i + 1;
        while (!kova_sched_deque_push(&test.deque, (uintptr_t)&test.jobs[i])) {
            uintptr_t task = kova_sched_deque_pop(&test.deque);
            if (task) claim(&test, task);
        }
        if ((i & 3) == 0) {
            uintptr_t task = kova_sched_deque_pop(&test.deque);
            if (task) claim(&test, task);
        }
    }
    while (atomic_load_explicit(&test.finished, memory_order_relaxed) < JOBS) {
        uintptr_t task = kova_sched_deque_pop(&test.deque);
        if (task) claim(&test, task);
    }
    for (size_t i = 0; i < THIEVES; ++i) keel_os_thread_join(thieves[i]);
    CHECK(kova_sched_deque_pop(&test.deque) == 0 && kova_sched_deque_steal(&test.deque) == 0);
    for (size_t i = 0; i < JOBS; ++i) CHECK(atomic_load_explicit(&test.jobs[i].claims, memory_order_relaxed) == 1);
    free(test.jobs);
    free(test.deque.slots);
}
