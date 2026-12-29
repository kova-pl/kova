#include "rt_sched_tpc.h"
#include <stdlib.h>

extern int64_t kova_tpc_pump(int64_t manager);

struct keel_sched_tpc {
    int64_t manager;
    keel_reactor_t* reactor;
    bool driving;
    kova_tpc_group_t* group;
    keel_os_thread_t thread;
    uint32_t id;
    int32_t cpu;
    kova_tpc_affinity_t affinity;
};

struct kova_tpc_group {
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    uint32_t count, started, capacity;
    bool strict, failed, joined;
    atomic_bool stopping;
    keel_sched_tpc_t shards[];
};

static KEEL_THREAD_LOCAL keel_sched_tpc_t* current;

int64_t kova_tpc_current_id(void) {
    return current ? (int64_t)current->id : -1;
}

int32_t kova_tpc_cpu(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? g->shards[id].cpu : -1;
}

int32_t kova_tpc_affinity(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? (int32_t)g->shards[id].affinity : -1;
}

int64_t kova_tpc_local_manager(void) {
    return current ? current->manager : 0;
}

keel_reactor_t* kova_tpc_local_reactor(void) {
    return current ? current->reactor : NULL;
}

keel_sched_tpc_t* kova_tpc_endpoint(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? &g->shards[id] : NULL;
}

int32_t kova_sched_shard_drive(keel_sched_tpc_t* s, uint64_t deadline_ns) {
    if (!s || current != s || s->driving) return -1;
    s->driving = true;
    int64_t delay = kova_tpc_pump(s->manager);
    bool done = delay == -1 && atomic_load(&s->group->stopping);
    if (!done) {
        uint64_t ns = delay < 0 ? UINT64_MAX : (uint64_t)delay;
        if (deadline_ns) {
            uint64_t now = keel_monotonic_now_ns();
            uint64_t left = deadline_ns > now ? deadline_ns - now : 0;
            if (ns > left) ns = left;
        }
        if (delay == -2 || !kova_reactor_local_turn(s->reactor, ns)) {
            s->driving = false;
            return -1;
        }
    }
    s->driving = false;
    return done ? 0 : 1;
}

static void carrier(void* arg) {
    keel_sched_tpc_t* s = current = arg;
    kova_tpc_group_t* g = s->group;
    s->affinity = kova_tpc_bind(s->id, &s->cpu);
    if (!g->strict || s->affinity == KOVA_TPC_PINNED) {
        s->reactor = kova_reactor_local_create();
        if (s->reactor) s->manager = keel_vthread_local_create(0);
    }
    keel_os_mutex_lock(&g->gate);
    if (!s->manager) g->failed = true;
    ++g->started;
    keel_os_cond_broadcast(&g->changed);
    keel_os_mutex_unlock(&g->gate);

    if (s->manager) {
        while (kova_sched_shard_drive(s, 0) > 0) {}
        keel_vthread_destroy(s->manager);
    }
    // Serialize teardown with the shutdown broadcast, never with submission.
    keel_os_mutex_lock(&g->gate);
    keel_reactor_t* reactor = s->reactor;
    s->reactor = NULL;
    keel_os_mutex_unlock(&g->gate);
    if (reactor) keel_reactor_destroy(reactor);
    current = NULL;
}

void kova_tpc_shutdown(kova_tpc_group_t* g) {
    if (!g) return;
    keel_os_mutex_lock(&g->gate);
    if (!atomic_exchange(&g->stopping, true)) {
        for (uint32_t i = 0; i < g->started; ++i) {
            keel_reactor_t* r = g->shards[i].reactor;
            if (r) kova_reactor_local_signal(r);
        }
    }
    keel_os_mutex_unlock(&g->gate);
}

bool kova_tpc_join(kova_tpc_group_t* g) {
    if (!g || (current && current->group == g)) return false;
    if (!g->joined) {
        kova_tpc_shutdown(g);
        for (uint32_t i = 0; i < g->started; ++i) keel_os_thread_join(g->shards[i].thread);
        g->joined = true;
    }
    return true;
}

void kova_tpc_destroy(kova_tpc_group_t* g) {
    if (!kova_tpc_join(g)) return;
    keel_os_cond_destroy(&g->changed);
    keel_os_mutex_destroy(&g->gate);
    free(g);
}

kova_tpc_group_t* kova_tpc_start(uint32_t count, uint32_t capacity, bool strict) {
    if (!count || !capacity || count > (SIZE_MAX - sizeof(kova_tpc_group_t)) / sizeof(keel_sched_tpc_t))
        return NULL;
    kova_tpc_group_t* g = calloc(1, sizeof(*g) + count * sizeof(*g->shards));
    if (!g) return NULL;
    if (!keel_os_mutex_init(&g->gate)) { free(g); return NULL; }
    if (!keel_os_cond_init(&g->changed)) {
        keel_os_mutex_destroy(&g->gate);
        free(g);
        return NULL;
    }
    atomic_init(&g->stopping, false);
    g->count = count;
    g->capacity = capacity;
    g->strict = strict;
    uint32_t launched = 0;
    for (; launched < count; ++launched) {
        keel_sched_tpc_t* s = &g->shards[launched];
        s->group = g;
        s->id = launched;
        if (!keel_os_thread_start(&s->thread, carrier, s)) break;
    }
    keel_os_mutex_lock(&g->gate);
    while (g->started != launched) keel_os_cond_wait(&g->changed, &g->gate, 0);
    keel_os_mutex_unlock(&g->gate);
    if (launched != count || g->failed) {
        kova_tpc_destroy(g);
        return NULL;
    }
    return g;
}
