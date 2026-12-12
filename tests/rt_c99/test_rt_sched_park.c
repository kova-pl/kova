#include "keel/runtime/rt_internal.h"
#include "../../runtime/native/rt_sched_park.h"

#include <stdlib.h>

enum { ROUNDS = 40000 };

typedef struct {
    kova_sched_park_t park;
    atomic_uint about_to_wait;
    atomic_uint ready;
} exchange_t;

static void sleeper(void* arg) {
    exchange_t* exchange = arg;
    for (unsigned round = 1; round <= ROUNDS; ++round) {
        if (round & 1) atomic_store_explicit(&exchange->about_to_wait, round, memory_order_release);
        uint32_t epoch = kova_sched_park_begin(&exchange->park);
        if (!(round & 1)) atomic_store_explicit(&exchange->about_to_wait, round, memory_order_release);
        while (atomic_load_explicit(&exchange->ready, memory_order_relaxed) < round) {
            kova_sched_park_wait(&exchange->park, epoch, 0);
            kova_sched_park_end(&exchange->park);
            epoch = kova_sched_park_begin(&exchange->park);
        }
        kova_sched_park_end(&exchange->park);
    }
}

int main(void) {
    exchange_t exchange = {0};
    keel_os_thread_t thread;
    if (!keel_os_thread_start(&thread, sleeper, &exchange)) abort();
    for (unsigned round = 1; round <= ROUNDS; ++round) {
        while (atomic_load_explicit(&exchange.about_to_wait, memory_order_acquire) < round) { }
        atomic_store_explicit(&exchange.ready, round, memory_order_relaxed);
        kova_sched_park_publish(&exchange.park, 1);
    }
    keel_os_thread_join(thread);
    if (atomic_load(&exchange.park.sleepers) != 0) abort();
}
