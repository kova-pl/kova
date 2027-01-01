// One stealable lane, many publishers, exactly one consumer. No scheduling,
// admission, task allocation or wakeups in the publication path.
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#if __has_include("rt_sched_internal.h")
#include "rt_sched_internal.h"
#else
// Before Step-0 the lane operations are inline in rt_sched.c
// (kova_ws_submit / take_mail). Isolate their lane-zero critical sections.
#include "rt_stackless_internal.h"
typedef struct {
    keel_os_mutex_t gate;
    atomic_bool available;
    keel_sl_task_layout_t *head, *tail;
} ws_worker_t;

static bool kova_sched_mail_init(ws_worker_t *w) {
    return keel_os_mutex_init(&w->gate);
}
static void kova_sched_mail_destroy(ws_worker_t *w) {
    keel_os_mutex_destroy(&w->gate);
}
static void kova_sched_mail_push(ws_worker_t *w, unsigned lane, keel_sl_task_layout_t *t) {
    (void)lane;
    keel_os_mutex_lock(&w->gate);
    t->run.next_ready = 0;
    if (w->tail) w->tail->run.next_ready = (uintptr_t)t;
    else w->head = t;
    w->tail = t;
    atomic_store_explicit(&w->available, true, memory_order_release);
    keel_os_mutex_unlock(&w->gate);
}
static keel_sl_task_layout_t *kova_sched_mail_try_pop(ws_worker_t *w, unsigned lane) {
    (void)lane;
    if (!atomic_load_explicit(&w->available, memory_order_acquire)) return NULL;
    keel_os_mutex_lock(&w->gate);
    keel_sl_task_layout_t *t = w->head;
    if (t) {
        w->head = (void *)(uintptr_t)t->run.next_ready;
        if (!w->head) {
            w->tail = NULL;
            atomic_store_explicit(&w->available, false, memory_order_release);
        }
        t->run.next_ready = 0;
    }
    keel_os_mutex_unlock(&w->gate);
    return t;
}
#endif

static ws_worker_t inbox;
static keel_sl_task_layout_t *tasks;
static size_t n, producers;
static atomic_size_t ready;
static atomic_bool start;
static uint64_t *latencies;
static uint64_t finished[32];

static uint64_t now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void *publish(void *arg) {
    size_t p = (uintptr_t)arg;
    size_t first = n * p / producers, end = n * (p + 1) / producers;
    atomic_fetch_add(&ready, 1);
    while (!atomic_load(&start)) sched_yield();
    for (size_t i = first; i < end; ++i) {
        uint64_t before = now();
        kova_sched_mail_push(&inbox, 0, &tasks[i]);
        latencies[i] = now() - before;
    }
    finished[p] = now();
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 3) return 1;
    n = strtoul(argv[1], NULL, 10);
    producers = strtoul(argv[2], NULL, 10);
    if (!producers || producers > 32 || n < producers || n > 1000000) return 1;
#if __has_include("rt_sched_idle.h")
    // Retrying a contested drain can notify another consumer.
    ready_sched_t sched = {.num_workers = 1, .workers = &inbox};
    inbox.sched = &sched;
    if (!kova_sched_idle_init(&inbox)) return 2;
#endif
    tasks = calloc(n, sizeof(*tasks));
    latencies = calloc(n, sizeof(*latencies));
    bool *seen = calloc(n, sizeof(*seen));
    if (!tasks || !latencies || !seen || !kova_sched_mail_init(&inbox)) return 2;
    for (size_t i = 0; i < n; ++i) tasks[i].run.next_ready = 0;
    pthread_t threads[32];
    for (size_t p = 0; p < producers; ++p)
        if (pthread_create(&threads[p], NULL, publish, (void *)(uintptr_t)p)) return 3;
    while (atomic_load(&ready) != producers) sched_yield();
    uint64_t begin = now(), checksum = 0, misses = 0;
    atomic_store(&start, true);
    size_t received = 0;
    while (received < n) {
        keel_sl_task_layout_t *t = kova_sched_mail_try_pop(&inbox, 0);
        if (!t) { ++misses; continue; }
        size_t i = t - tasks;
        if (i >= n || seen[i]) return 4;
        seen[i] = true;
        checksum += i + 1;
        ++received;
    }
    uint64_t end = now(), last = 0;
    for (size_t p = 0; p < producers; ++p) {
        if (pthread_join(threads[p], NULL)) return 5;
        if (finished[p] > last) last = finished[p];
    }
    if (kova_sched_mail_try_pop(&inbox, 0)) return 6;
    if (last > end) end = last;
    printf("result %" PRIu64 " %zu %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
           end - begin, received, checksum, last - begin, misses);
    for (size_t i = 0; i < n; ++i) printf("%" PRIu64 "\n", latencies[i]);
    kova_sched_mail_destroy(&inbox);
#if __has_include("rt_sched_idle.h")
    kova_sched_idle_destroy(&inbox);
#endif
    free(tasks);
    free(seen);
    free(latencies);
    return 0;
}
