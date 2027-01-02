#include "rt_sched_fair.h"
#include "task_envelope.h"
#include <string.h>

struct kova_group_shared {
  void *scheduler;
  void *pages, *parking;
  kova_frame_counters_t frames;
};

extern void *kova_parking_new(void);
extern void kova_rg_task_depths_locked(kova_resource_group_t *,
                                kova_resource_group_snapshot_t *, uint64_t *,
                                uint64_t *);
bool kova_rg_matches_scheduler(kova_resource_group_t *g, void *scheduler) {
  return g->shared->scheduler == scheduler;
}
void *kova_rg_parking(kova_resource_group_t *g) {
  return g->shared->parking;
}
extern void kova_ledger_retire(kova_resource_ledger_t *);
extern kova_resource_ledger_t *kova_ledger_new(uint32_t, bool);
extern void kova_ledger_snapshot_locked(kova_resource_group_t *,
                                        kova_resource_group_snapshot_t *);
extern void kova_slots_destroy(void *);
typedef struct {
  kova_resource_group_t *group;
  uint64_t generation;
  uint64_t handles;
} entry_t;
static entry_t *registry;
static size_t capacity;
static _Atomic size_t roots;
static _Atomic uint64_t retire_epoch;
static keel_lightlock_t guard = KEEL_LIGHTLOCK_INIT;

void kova_rg_lock(void) { keel_lightlock_lock(&guard); }
void kova_rg_unlock(void) { keel_lightlock_unlock(&guard); }
uint64_t kova_rg_retire_epoch(void) {
  return atomic_load_explicit(&retire_epoch, memory_order_acquire);
}

static kova_resource_group_t *lookup(uint64_t id, uint64_t gen) {
  if (!id || id > capacity || registry[id - 1].generation != gen)
    return NULL;
  return registry[id - 1].group;
}

kova_resource_group_t *kova_rg_get(uint64_t id, uint64_t gen) {
  kova_rg_lock();
  kova_resource_group_t *g = lookup(id, gen);
  if (g)
    atomic_fetch_add_explicit(&g->refs, 1, memory_order_relaxed);
  kova_rg_unlock();
  return g;
}
bool kova_rg_retain(uint64_t id, uint64_t gen) {
  // Only create/retain issue public references. Each permits one release.
  kova_rg_lock();
  kova_resource_group_t *g = lookup(id, gen);
  if (g) {
    registry[id - 1].handles++;
    atomic_fetch_add(&g->refs, 1);
  }
  kova_rg_unlock();
  return g != NULL;
}

static void dispose(kova_resource_group_t *g) {
  if (g->workers) {
    for (uint32_t i = 0; i < g->worker_count; i++)
      keel_task_aligned_free(atomic_load(&g->workers[i]));
    free(g->workers);
  }
  if (g->shared)
    keel_task_aligned_free(g->shared->parking);
  if (g->shared)
    kova_slots_destroy(g->shared->pages);
  kova_ledger_retire(g->ledger);
  keel_task_aligned_free(g->shared);
  keel_task_aligned_free(g);
}

static void release_ref(uint64_t id, uint64_t gen, bool handle) {
  kova_rg_lock();
  kova_resource_group_t *g = lookup(id, gen);
  if (g && handle) {
    if (!registry[id - 1].handles) {
      kova_rg_unlock();
      return;
    }
    registry[id - 1].handles--;
  }
  while (g &&
         atomic_fetch_sub_explicit(&g->refs, 1, memory_order_acq_rel) == 1) {
    registry[g->id - 1].group = NULL;
    if (!g->parent)
      atomic_fetch_sub(&roots, 1);
    atomic_store(&g->lifecycle, KOVA_GROUP_RETIRED);
    atomic_fetch_add_explicit(&retire_epoch, 1, memory_order_release);
    kova_resource_group_t *parent = g->parent;
    kova_rg_unlock();
    dispose(g);
    kova_rg_lock();
    g = parent;
  }
  kova_rg_unlock();
}

void kova_rg_release(uint64_t id, uint64_t gen) {
  release_ref(id, gen, true);
}

// Internal pins (get, root, child, slot and ticket) never consume handles.
void kova_rg_put(uint64_t id, uint64_t gen) {
  release_ref(id, gen, false);
}

bool kova_rg_open_locked(kova_resource_group_t *g) {
  for (; g; g = g->parent)
    if (atomic_load(&g->lifecycle) != KOVA_GROUP_OPEN)
      return false;
  return true;
}
int32_t kova_rg_create(void *scheduler, uint64_t id, uint64_t gen,
                       const void *config, void *out) {
  const kova_resource_group_config_t *c = config;
  if (!scheduler || !out || !c || !c->weight || c->weight > 65535 ||
      !c->max_parallelism || c->cleanup_bps > 10000 || (!id && gen))
    return -1;
  kova_resource_group_t *p = id ? kova_rg_get(id, gen) : NULL;
  if (id && !p)
    return -1;
  kova_resource_group_t *g = keel_task_aligned_alloc(sizeof(*g));
  if (!g)
    goto fail;
  memset(g, 0, sizeof(*g));
  g->worker_count = p ? p->worker_count : c->max_parallelism;
  if (g->worker_count > UINT16_MAX)
    goto fail;
  g->workers = calloc(g->worker_count, sizeof(*g->workers));
  g->shared = keel_task_aligned_alloc(sizeof(*g->shared));
  if (g->shared)
    memset(g->shared, 0, sizeof(*g->shared));
  g->ledger = kova_ledger_new(c->max_parallelism, !p);
  if (!g->workers || !g->shared || !g->ledger)
    goto fail;
  g->shared->scheduler = scheduler;
  if (!(g->shared->parking = kova_parking_new()))
    goto fail;
  g->parent = p;
  g->depth = p ? p->depth + 1 : 1;
  g->weight = c->weight;
  g->max_parallelism = c->max_parallelism;
  g->cpu_rate_ns = c->cpu_rate_ns;
  g->cpu_burst_ns = c->cpu_burst_ns;
  g->deadline_rate_ns = c->deadline_rate_ns;
  g->io_bytes_per_sec = c->io_bytes_per_sec;
  g->io_ops_per_sec = c->io_ops_per_sec;
  g->cleanup_bps = c->cleanup_bps;
  g->flags = c->flags;
  atomic_init(&g->refs, 1);
  atomic_init(&g->lifecycle, KOVA_GROUP_OPEN);
  kova_rg_lock();
  if (p && (p->shared->scheduler != scheduler ||
            g->depth > KOVA_GROUP_MAX_DEPTH || !kova_rg_open_locked(p)))
    goto reject;
  size_t i = 0;
  for (; i < capacity; i++) {
    if (!p && registry[i].group && !registry[i].group->parent &&
        registry[i].group->shared->scheduler == scheduler &&
        kova_rg_open_locked(registry[i].group))
      goto reject;
  }
  for (i = 0; i < capacity; i++)
    if (!registry[i].group && registry[i].generation != UINT64_MAX)
      break;
  if (i == capacity) {
    if (capacity > SIZE_MAX / sizeof(entry_t) - 64)
      goto reject;
    entry_t *next = realloc(registry, (capacity + 64) * sizeof(*next));
    if (!next)
      goto reject;
    registry = next;
    memset(registry + i, 0, 64 * sizeof(*next));
    capacity += 64;
  }
  g->id = i + 1;
  g->generation = ++registry[i].generation;
  registry[i].group = g;
  registry[i].handles = 1;
  if (!p)
    atomic_fetch_add(&roots, 1);
  *(kova_resource_group_handle_t *)out =
      (kova_resource_group_handle_t){g->id, g->generation};
  kova_rg_unlock();
  return 0;
reject:
  kova_rg_unlock();
fail:
  if (g)
    dispose(g);
  if (p)
    kova_rg_put(id, gen);
  return -1;
}

int32_t kova_rg_close(uint64_t id, uint64_t gen) {
  kova_rg_lock();
  kova_resource_group_t *g = lookup(id, gen);
  if (g && atomic_load(&g->lifecycle) == KOVA_GROUP_OPEN) {
    atomic_store(&g->lifecycle, KOVA_GROUP_CLOSING);
    atomic_store(&g->lifecycle, KOVA_GROUP_DRAINING);
  }
  int result = g ? 0 : -1;
  kova_rg_unlock();
  return result;
}

static void snapshot_locked(kova_resource_group_t *g,
                            kova_resource_group_snapshot_t *out) {
  *out = (kova_resource_group_snapshot_t){.id = g->id, .generation = g->generation};
  kova_rg_task_depths_locked(g, out, NULL, NULL);
  kova_ledger_snapshot_locked(g, out);
  out->retained_cache = g->shared->frames.retained_cache;
  out->pending_reclaim = g->shared->frames.pending_reclaim;
}
bool kova_rg_snapshot(uint64_t id, uint64_t gen, void *out) {
  if (!out)
    return false;
  kova_rg_lock();
  kova_resource_group_t *g = lookup(id, gen);
  bool found = g != NULL;
  if (found)
    snapshot_locked(g, out);
  kova_rg_unlock();
  return found;
}

// Worker cells belong to the group. A caller pins the group for the entire
// borrow, including publication, so empty cells cannot create reference cycles.
kova_worker_group_state_t *kova_rg_worker(kova_resource_group_t *g,
                                          uint32_t i) {
  if (i >= g->worker_count)
    return NULL;
  kova_worker_group_state_t *s =
      atomic_load_explicit(&g->workers[i], memory_order_acquire);
  if (s)
    return s;
  kova_worker_group_state_t *candidate =
      keel_task_aligned_alloc(sizeof(*candidate));
  if (!candidate)
    return NULL;
  *candidate = (kova_worker_group_state_t){.group = g,
                                           .worker_index = i,
                                           .observed_generation = g->generation,
                                           .active_heap_index = UINT32_MAX};
  if (atomic_compare_exchange_strong_explicit(&g->workers[i], &s, candidate,
                                              memory_order_acq_rel,
                                              memory_order_acquire))
    return candidate;
  keel_task_aligned_free(candidate);
  return s;
}
void **kova_rg_pages(kova_resource_group_t *g) {
  while (g->parent)
    g = g->parent;
  return &g->shared->pages;
}

kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *g) {
  return &g->shared->frames;
}
struct kova_resource_owner *kova_rg_owner(kova_resource_group_t *g) {
  return (struct kova_resource_owner *)g;
}
static kova_resource_group_t *root_locked(void *scheduler) {
  kova_resource_group_t *root = NULL;
  for (size_t i = 0; i < capacity; i++) {
    kova_resource_group_t *g = registry[i].group;
    if (g && !g->parent && g->shared->scheduler == scheduler &&
        (!root || kova_rg_open_locked(g)))
      root = g;
  }
  return root;
}
kova_resource_group_t *kova_rg_root(void *scheduler) {
  if (!atomic_load(&roots))
    return NULL;
  kova_rg_lock();
  kova_resource_group_t *root = root_locked(scheduler);
  if (root)
    atomic_fetch_add(&root->refs, 1);
  kova_rg_unlock();
  return root;
}

// Call with the live scheduler pointer while its registry slot is pinned.
bool kova_scheduler_snapshot(void *scheduler, kova_resource_group_snapshot_t *out,
                             uint64_t *frame_peak) {
  if (!scheduler || !out)
    return false;
  kova_rg_lock();
  kova_resource_group_t *g = root_locked(scheduler);
  bool found = g != NULL;
  if (found) {
    snapshot_locked(g, out);
    if (frame_peak)
      *frame_peak = g->shared->frames.frame_peak;
  }
  kova_rg_unlock();
  return found;
}
