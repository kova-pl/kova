#include "rt_sched_tpc.h"
#include <stdlib.h>

typedef struct {
    kova_tpc_group_t* group;
    atomic_bool entered, release;
    int run, drop;
} probe_t;

static void block(void* arg) {
    probe_t* p = arg;
    if (kova_tpc_current_id() != 0 || !kova_tpc_local_manager() ||
        !kova_tpc_local_reactor() || kova_tpc_local_reactor() == keel_default_reactor() || kova_tpc_join(p->group) ||
        kova_sched_shard_drive(kova_tpc_endpoint(p->group, 0), 0) != -1) abort();
    atomic_store(&p->entered, true);
    while (!atomic_load(&p->release)) {}
}

static void run(void* arg) {
    if (kova_tpc_current_id() != 0) abort();
    ++((probe_t*)arg)->run;
}

static void discard(void* arg) {
    if (kova_tpc_current_id() != 0) abort();
    ++((probe_t*)arg)->drop;
}

static int exercise(bool cancel) {
    kova_tpc_group_t* g = kova_tpc_start(1, 1, false);
    if (!g) return 1;
    probe_t p = {.group = g}, rejected = {0};
    keel_sched_tpc_t* s = kova_tpc_endpoint(g, 0);
    uint64_t end = keel_monotonic_now_ns() + 3000000000ULL;
    while (!kova_tpc_waiting(s)) if (keel_monotonic_now_ns() >= end) return 2;
    if (!kova_sched_shard_submit(s, block, &p)) return 3;
    while (!atomic_load(&p.entered)) if (keel_monotonic_now_ns() >= end) return 4;
    if (kova_tpc_send(g, 0, run, discard, &p) != KOVA_TPC_ACCEPTED ||
        kova_tpc_send(g, 0, run, discard, &rejected) != KOVA_TPC_FULL) return 5;
    if (cancel) kova_tpc_cancel_pending(g);
    else kova_tpc_shutdown(g);
    if (kova_tpc_send(g, 0, run, discard, &rejected) != KOVA_TPC_CLOSED) return 6;
    atomic_store(&p.release, true);
    if (!kova_tpc_join(g) || p.run != !cancel || p.drop != cancel) return 7;
    if (kova_sched_shard_submit(s, run, &rejected) || rejected.run || rejected.drop) return 8;
    kova_tpc_destroy(g);
    return 0;
}

int main(void) {
    int status = exercise(false);
    if (status) return status;
    status = exercise(true);
    if (status) return 10 + status;
    keel_local_sched_t* owner = keel_local_sched_create(4);
    keel_sched_tpc_t* s = kova_sched_shard_create(owner, 0);
    probe_t p = {0};
    if (!s || !kova_sched_shard_submit(s, run, &p)) return 21;
    kova_sched_shard_close(s);
    if (p.run != 1 || kova_sched_shard_submit(s, run, &p)) return 22;
    kova_tpc_release_endpoint(s);
    keel_local_sched_destroy(owner);
    return 0;
}
