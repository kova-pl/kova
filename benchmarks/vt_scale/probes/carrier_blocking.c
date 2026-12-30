// C1. A native blocking syscall occupies the sole regular carrier.
// Record whether a different physical thread ran before the owner returned.
#include "rt_sched_internal.h"
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

typedef struct {
    pthread_t owner;
    atomic_bool entered;
    uint64_t resumed, delivered, id, observed;
    bool spare;
} trial;

static void stall(void *arg) {
    trial *t = arg;
    t->owner = pthread_self();
    atomic_store(&t->entered, true);
    struct timespec delay = {.tv_nsec = 30000000};
    while (nanosleep(&delay, &delay) != 0) {}
    t->resumed = keel_monotonic_now_ns();
}

static void sentinel(void *arg) {
    trial *t = arg;
    t->delivered = keel_monotonic_now_ns();
    t->observed = t->id;
    t->spare = !pthread_equal(t->owner, pthread_self());
}

int main(void) {
    size_t n = strtoul(getenv("VT_N"), NULL, 10);
    if (!n || n > 1000) return 1;
    uint64_t latency[1000], sum = 0, recovery = 0, spares = 0;
    keel_sched_options_t options = {.compensation_limit = 1};
    keel_ws_sched_t *pool = kova_ws_create_with_options(1, 0, &options);
    if (!pool) return 77;
    uint64_t start = keel_monotonic_now_ns();
    for (size_t i = 0; i < n; ++i) {
        trial t = {.id = i + 1};
        uint64_t limit = keel_monotonic_now_ns() + 2000000000;
        if (keel_ws_sched_spawn(pool, stall, &t) != KEEL_SPAWN_OK) return 2;
        while (!atomic_load(&t.entered)) {
            if (keel_monotonic_now_ns() > limit) return 3;
            sched_yield();
        }
        uint64_t sent = keel_monotonic_now_ns();
        if (keel_ws_sched_spawn(pool, sentinel, &t) != KEEL_SPAWN_OK ||
            !keel_ws_sched_wait_idle(pool, limit) || !t.observed) return 4;
        uint64_t idle = keel_monotonic_now_ns();
        if (t.spare && t.delivered < t.resumed) spares = 1;
        latency[i] = t.delivered - sent;
        recovery += idle - t.resumed;
        sum += t.observed;
    }
    uint64_t elapsed = keel_monotonic_now_ns() - start;
    keel_ws_sched_destroy(pool);
    printf("result %" PRIu64 " %zu %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
           elapsed, n, sum, spares, recovery / n);
    for (size_t i = 0; i < n; ++i) printf("%" PRIu64 "\n", latency[i]);
    return 0;
}
