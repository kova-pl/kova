#include "rt_sched_tpc.h"
#include <stdlib.h>

static atomic_uint attempts, delivered;

static bool lose_signal(keel_reactor_t* reactor) {
    if (!reactor) abort();
    atomic_fetch_add(&attempts, 1);
    return false;
}

static void run(void* unused) {
    (void)unused;
    atomic_fetch_add(&delivered, 1);
}

int main(void) {
    kova_tpc_group_t* g = kova_tpc_start_with_signal(1, 4, false, lose_signal);
    if (!g) return 1;
    keel_sched_tpc_t* s = kova_tpc_endpoint(g, 0);
    uint64_t end = keel_monotonic_now_ns() + 3000000000ULL;
    while (!kova_tpc_waiting(s)) if (keel_monotonic_now_ns() >= end) return 2;
    // Both the initial publication and a retry can lose their wake.
    if (!kova_sched_shard_submit(s, run, NULL) || !kova_sched_shard_submit(s, run, NULL)) return 3;
    while (atomic_load(&delivered) != 2 || !kova_tpc_waiting(s))
        if (keel_monotonic_now_ns() >= end) return 4;
    unsigned before = atomic_load(&attempts);
    if (!before || !kova_tpc_join(g) || atomic_load(&attempts) != before + 1) return 5;
    kova_tpc_destroy(g);
    return keel_monotonic_now_ns() >= end ? 6 : 0;
}
