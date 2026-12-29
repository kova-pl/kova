#include "rt_sched_tpc.h"
#include <stdlib.h>

struct keel_sched_tpc {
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
    bool strict, failed, stopping, joined;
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

static void carrier(void* arg) {
    current = arg;
    kova_tpc_group_t* g = current->group;
    current->affinity = kova_tpc_bind(current->id, &current->cpu);
    keel_os_mutex_lock(&g->gate);
    if (g->strict && current->affinity != KOVA_TPC_PINNED) g->failed = true;
    ++g->started;
    keel_os_cond_broadcast(&g->changed);
    while (!g->stopping) keel_os_cond_wait(&g->changed, &g->gate, 0);
    keel_os_mutex_unlock(&g->gate);
    current = NULL;
}

void kova_tpc_shutdown(kova_tpc_group_t* g) {
    if (!g) return;
    keel_os_mutex_lock(&g->gate);
    g->stopping = true;
    keel_os_cond_broadcast(&g->changed);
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
