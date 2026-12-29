// L1, one native callback per owner. Use the scalar runtime channel ABI.
#include "rt_sched_internal.h"
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>

static int64_t request, reply;
static size_t n;
static uint64_t *samples, elapsed, checksum;
static keel_sched_tpc_t *shards[2];
static atomic_int ready;
static atomic_bool done[2], stop;

static void exchange(void *arg) {
    size_t id = (uintptr_t)arg;
    int64_t slot = keel_vthread_slot_create();
    if (!slot) abort();
    uint64_t start = keel_monotonic_now_ns();
    for (size_t i = 1; i <= n; ++i) {
        uint64_t before = keel_monotonic_now_ns();
        if (!id && keel_vthread_chan_send(request, i) != KEEL_WAIT_OK) abort();
        if (keel_vthread_chan_recv(id ? request : reply, slot) != KEEL_WAIT_OK) abort();
        int64_t value = keel_vthread_slot_value(slot);
        if (value != (int64_t)i) abort();
        if (id) {
            if (keel_vthread_chan_send(reply, value) != KEEL_WAIT_OK) abort();
        } else {
            samples[i-1] = keel_monotonic_now_ns() - before;
            checksum += value;
        }
    }
    if (!id) elapsed = keel_monotonic_now_ns() - start;
    keel_vthread_slot_destroy(slot);
    atomic_store(&done[id], true);
}

static void *drive(void *arg) {
    size_t id = (uintptr_t)arg;
    keel_local_sched_t *pool = keel_local_sched_create(0);
    if (!pool) abort();
    shards[id] = kova_sched_shard_create(pool, id);
    atomic_fetch_add(&ready, 1);
    if (shards[id]) {
        while (!atomic_load(&stop))
            if (kova_sched_shard_drive(shards[id], keel_monotonic_now_ns()+1000000) < 0)
                abort();
        kova_sched_shard_close(shards[id]);
    }
    keel_local_sched_destroy(pool);
    return NULL;
}

int main(void) {
    n = strtoul(getenv("VT_N"), NULL, 10);
    samples = calloc(n, sizeof(*samples));
    request = keel_vthread_chan_create(1);
    reply = keel_vthread_chan_create(1);
    if (!request || !reply || !samples) return 1;
    pthread_t owners[2];
    for (size_t i = 0; i < 2; ++i)
        if (pthread_create(&owners[i], NULL, drive, (void *)i)) return 2;
    while (atomic_load(&ready) < 2) sched_yield();
    bool available = shards[0] && shards[1];
    if (available) {
        for (size_t i = 0; i < 2; ++i)
            if (!kova_sched_shard_submit(shards[i], exchange, (void *)i)) return 3;
        struct timespec pause = {.tv_nsec = 1000000};
        while (!atomic_load(&done[0]) || !atomic_load(&done[1])) nanosleep(&pause, NULL);
    }
    atomic_store(&stop, true);
    for (size_t i = 0; i < 2; ++i)
        if (pthread_join(owners[i], NULL)) return 4;
    keel_vthread_chan_destroy(request);
    keel_vthread_chan_destroy(reply);
    if (!available) { free(samples); return 77; }
    printf("result %" PRIu64 " %zu %" PRIu64 "\n", elapsed, n, checksum);
    for (size_t i = 0; i < n; ++i) printf("%" PRIu64 "\n", samples[i]);
    free(samples);
    return 0;
}
