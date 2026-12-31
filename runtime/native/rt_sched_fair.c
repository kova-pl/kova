#include "rt_sched_mail.h"
#include "rt_sched_credit.h"
#include <stdlib.h>
#include <string.h>

enum { NICE_0_WEIGHT = 1024, SLEEPER_BONUS_VNS = 50000 };

typedef struct group group_t;
typedef struct {
    ready_task_t *head, *tail;
    size_t count;
} queue_t;

typedef struct {
    group_t* group;
    size_t worker;
    queue_t queue[2]; /* separate physical pins from movable work */
    uint64_t version, key;
} local_t;

struct group {
    group_t *parent, *next;
    kova_resource_group_t *owner;
    uint64_t generation;
    uint32_t weight, depth;
    uint64_t committed_vruntime, reserved_vruntime, minimum_vruntime, version;
    uint64_t blocked_turn, next_refill;
    size_t runnable, running;
    bool started;
    uint64_t *eligible, *pinned_only;
    /* Registry groups have an S3 ledger in shared. Never reinterpret that
     * object as S4 storage. A scheduler owns one parallel credit tree. */
    kova_resource_group_t policy;
    kova_group_shared_t credit;
    local_t local[];
};

typedef struct {
    group_t* group;
    ready_task_t* item;
    kova_run_lease_t lease;
    bool native_dispatch;
} claim_t;

typedef struct {
    local_t** heap;
    size_t count, capacity;
    claim_t claim;
} worker_t;

struct fair_pool {
    keel_lightlock_t gate;
    size_t workers, words;
    group_t *groups;
    group_t* root;
    uint64_t turn;
    _Atomic size_t pending;
    worker_t worker[];
};

kova_task_sched_sidecar_t* kova_sched_sidecar(keel_sl_task_layout_t* sl) {
    if (!(sl->sched_flags & KOVA_SCHED_SIDECAR)) return NULL;
    _Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "platform offset");
    void* slot;
    memcpy(&slot, (char*)sl + 256 + 736, sizeof(slot));
    return slot;
}

void kova_queue_transition(kova_task_sched_sidecar_t* hot, unsigned from, unsigned to) {
    if (!hot) return;
    if ((hot->flags & KOVA_QUEUE_OWNER_MASK) != from)
        keel_rt_fatal_trap("simultaneous scheduler queue membership");
    hot->flags = (hot->flags & ~KOVA_QUEUE_OWNER_MASK) | to;
}

static keel_sl_task_layout_t* stackless(ready_task_t* item) {
    return ((uintptr_t)item & SL_TAG) ? (void*)((uintptr_t)item & ~SL_TAG) : NULL;
}

static ready_task_t* successor(ready_task_t* item) {
    keel_sl_task_layout_t* sl = stackless(item);
    return sl ? (void*)(uintptr_t)sl->run.next_ready : item->next;
}

static void link_item(ready_task_t* item, ready_task_t* next) {
    keel_sl_task_layout_t* sl = stackless(item);
    if (sl) sl->run.next_ready = (uintptr_t)next;
    else item->next = next;
}

static fair_pool_t* pool(ws_worker_t* w) {
    return atomic_load_explicit(kova_fair_cell(w), memory_order_acquire);
}

void kova_fair_destroy(fair_pool_t* p) {
    if (!p) return;
    for (size_t i = 0; i < p->workers; ++i) free(p->worker[i].heap);
    while (p->groups) {
        group_t* g = p->groups;
        p->groups = g->next;
        if (g->policy.shared) kova_credit_destroy(&g->policy);
        keel_task_aligned_free(g);
    }
    keel_task_aligned_free(p->root);
    keel_lightlock_destroy(&p->gate);
    free(p);
}

static fair_pool_t* ensure_pool(ws_worker_t* w) {
    fair_pool_t* p = pool(w);
    if (p) return p;
    size_t n = w->sched->num_workers;
    if (!n || n > UINT16_MAX) return NULL;
    p = calloc(1, sizeof(*p) + n * sizeof(worker_t));
    if (!p) return NULL;
    p->workers = n;
    p->words = (n + 63) / 64;
    p->root = keel_task_aligned_alloc(sizeof(group_t));
    if (!p->root || !keel_lightlock_init(&p->gate)) {
        keel_task_aligned_free(p->root);
        free(p);
        return NULL;
    }
    memset(p->root, 0, sizeof(group_t));
    fair_pool_t* empty = NULL;
    if (atomic_compare_exchange_strong(kova_fair_cell(w), &empty, p)) return p;
    kova_fair_destroy(p);
    return empty;
}

static group_t* lookup(fair_pool_t* p, kova_resource_group_t* owner) {
    for (group_t* g = p->groups; g; g = g->next)
        if (g->owner == owner && g->generation == owner->generation) return g;
    return NULL;
}

/* Groups only disappear at pool teardown. Allocate outside arbitration,
 * then recheck since concurrent first publications can share an ancestor. */
static group_t* ensure_group(fair_pool_t* p, kova_resource_group_t* owner, uint64_t now) {
    if (!owner) return p->root;
    keel_lightlock_lock(&p->gate);
    group_t* g = lookup(p, owner);
    keel_lightlock_unlock(&p->gate);
    if (g) return g;
    group_t* parent = ensure_group(p, owner->parent, now);
    if (!parent) return NULL;
    size_t bytes = sizeof(group_t) + p->workers * sizeof(local_t) + 16 * p->words;
    bytes = (bytes + 63) & ~(size_t)63;
    group_t* fresh = keel_task_aligned_alloc(bytes);
    if (!fresh) return NULL;
    memset(fresh, 0, bytes);
    fresh->parent = parent;
    fresh->owner = owner;
    fresh->generation = owner->generation;
    fresh->weight = owner->weight;
    fresh->depth = owner->depth;
    fresh->eligible = (void*)(fresh->local + p->workers);
    fresh->pinned_only = fresh->eligible + p->words;
    for (size_t i = 0; i < p->workers; ++i)
        fresh->local[i] = (local_t){.worker = i, .group = fresh};
    if (owner->ledger) {
        fresh->policy = (kova_resource_group_t){
            .parent = parent == p->root ? NULL : &parent->policy,
            .generation = owner->generation, .weight = owner->weight,
            .max_parallelism = owner->max_parallelism, .cpu_rate_ns = owner->cpu_rate_ns,
            .cpu_burst_ns = owner->cpu_burst_ns, .deadline_rate_ns = owner->deadline_rate_ns,
            .cleanup_bps = owner->cleanup_bps, .refs = 1
        };
        if (!kova_credit_init(&fresh->policy, &fresh->credit, now)) {
            keel_task_aligned_free(fresh);
            return NULL;
        }
    }
    keel_lightlock_lock(&p->gate);
    g = lookup(p, owner);
    if (!g) {
        fresh->next = p->groups;
        p->groups = fresh;
    }
    keel_lightlock_unlock(&p->gate);
    if (!g) return fresh;
    if (fresh->policy.shared) kova_credit_destroy(&fresh->policy);
    keel_task_aligned_free(fresh);
    return g;
}

static uint64_t effective(group_t* g) {
    return g->committed_vruntime + g->reserved_vruntime;
}

static uint64_t virtual_ns(uint64_t ns, uint32_t weight) {
    if (!ns) ns = 1;
    if (ns >= (UINT64_C(1) << 62) / NICE_0_WEIGHT * (weight < 1024 ? weight : 1024))
        return UINT64_C(1) << 62;
    return ns / weight * NICE_0_WEIGHT + (ns % weight * NICE_0_WEIGHT + weight - 1) / weight;
}

static void update_min(fair_pool_t* p, group_t* parent, group_t* last) {
    uint64_t min = UINT64_MAX;
    for (group_t* g = p->groups; g; g = g->next)
        if (g->parent == parent && (g->runnable || g->running) && effective(g) < min)
            min = effective(g);
    if (min == UINT64_MAX) min = effective(last);
    if (min > parent->minimum_vruntime) parent->minimum_vruntime = min;
    if (effective(last) < (UINT64_C(1) << 62)) return;
    uint64_t baseline = parent->minimum_vruntime;
    for (group_t* g = p->groups; g; g = g->next)
        if (g->parent == parent && (g->running || g->runnable) && g->committed_vruntime < baseline)
            baseline = g->committed_vruntime;
    for (group_t* g = p->groups; g; g = g->next) {
        if (g->parent != parent) continue;
        g->committed_vruntime -= g->committed_vruntime < baseline ? g->committed_vruntime : baseline;
        ++g->version;
    }
    parent->minimum_vruntime -= baseline;
}

static void mark(local_t* l) {
    size_t word = l->worker / 64;
    uint64_t bit = UINT64_C(1) << (l->worker % 64);
    group_t* g = l->group;
    g->eligible[word] &= ~bit;
    g->pinned_only[word] &= ~bit;
    if (l->queue[0].count || l->queue[1].count) g->eligible[word] |= bit;
    if (!l->queue[0].count && l->queue[1].count) g->pinned_only[word] |= bit;
}

bool kova_fair_ingest(ws_worker_t* w, ready_task_t* item, uint64_t now) {
    keel_sl_task_layout_t* sl = stackless(item);
    kova_task_sched_sidecar_t* hot = sl ? kova_sched_sidecar(sl) : NULL;
    if (sl && (!hot || (sl->run.pin && sl->run.pin != (uintptr_t)w))) return false;
    kova_resource_group_t* owner = hot ? hot->group : item->group;
    if (!owner || !owner->weight || !owner->shared || !owner->depth ||
        owner->depth > KOVA_GROUP_MAX_DEPTH || owner->lifecycle == KOVA_GROUP_RETIRED) return false;
    fair_pool_t* p = ensure_pool(w);
    if (!p || w->index >= p->workers) return false;
    group_t* g = ensure_group(p, owner, now);
    if (!g) return false;
    worker_t* worker = &p->worker[w->index];
    local_t* l = g->local + w->index;
    keel_lightlock_lock(&p->gate);
    while (worker->count == worker->capacity) {
        size_t cap = worker->capacity ? worker->capacity * 2 : 8;
        keel_lightlock_unlock(&p->gate);
        local_t** heap = calloc(cap, sizeof(*heap));
        if (!heap) return false;
        keel_lightlock_lock(&p->gate);
        if (worker->capacity < cap) {
            if (worker->count) memcpy(heap, worker->heap, worker->count * sizeof(*heap));
            local_t** old = worker->heap;
            worker->heap = heap;
            worker->capacity = cap;
            heap = old;
        }
        keel_lightlock_unlock(&p->gate);
        free(heap);
        keel_lightlock_lock(&p->gate);
    }
    if (!l->queue[0].count && !l->queue[1].count) worker->heap[worker->count++] = l;
    for (group_t* a = g; a != p->root; a = a->parent) {
        if (!a->runnable++ && !a->running) {
            uint64_t min = a->parent->minimum_vruntime;
            uint64_t floor = min > SLEEPER_BONUS_VNS ? min - SLEEPER_BONUS_VNS : 0;
            if (!a->started) a->committed_vruntime = min;
            else if (a->committed_vruntime < floor) a->committed_vruntime = floor;
            a->started = true;
            ++a->version;
        }
    }
    kova_queue_transition(hot, KOVA_QUEUE_NONE, KOVA_QUEUE_GROUP);
    if (hot && !hot->ready_since_ns) hot->ready_since_ns = now;
    queue_t* q = &l->queue[sl ? !!sl->run.pin : item->owner_only];
    link_item(item, NULL);
    if (q->tail) link_item(q->tail, item);
    else q->head = item;
    q->tail = item;
    ++q->count;
    mark(l);
    atomic_fetch_add_explicit(&p->pending, 1, memory_order_release);
    keel_lightlock_unlock(&p->gate);
    return true;
}

/* Compare siblings immediately below the common ancestor. */
static bool earlier(local_t* x, local_t* y) {
    group_t *a = x->group, *b = y->group;
    if (a == b) return false;
    unsigned da = a->depth, db = b->depth;
    while (da > db) { a = a->parent; --da; }
    while (db > da) { b = b->parent; --db; }
    if (a == b) return x->key < y->key;
    while (a->parent != b->parent) { a = a->parent; b = b->parent; }
    return effective(a) < effective(b);
}

static unsigned rank_local(local_t* l, size_t dest, uint64_t turn) {
    group_t* g = l->group;
    if (g->blocked_turn == turn) return 3;
    if (l->worker == dest && l->queue[1].count) return 0;
    size_t word = l->worker / 64;
    uint64_t mask = g->eligible[word] & ~g->pinned_only[word];
    return (mask >> (l->worker % 64)) & 1 ? 1 : 3;
}

static bool before(local_t* a, local_t* b, size_t dest, uint64_t turn) {
    unsigned x = rank_local(a, dest, turn), y = rank_local(b, dest, turn);
    return x < y || (x == y && earlier(a, b));
}

static local_t* candidate(fair_pool_t* p, size_t dest) {
    local_t* best = NULL;
    for (size_t k = 0; k < p->workers; ++k) {
        worker_t* w = &p->worker[(dest + k) % p->workers];
        if (!w->count) continue;
        local_t** h = w->heap;
        /* Eligibility depends on the physical claimant. Repair bottom-up
         * so an improved stale non-root key is also visible. */
        for (size_t i = w->count; i--;) {
            local_t* l = h[i];
            if (l->version != l->group->version) {
                l->version = l->group->version;
                l->key = effective(l->group);
            }
            size_t n = i;
            while (2*n + 1 < w->count) {
                size_t child = 2*n + 1;
                if (child + 1 < w->count && before(h[child+1], h[child], dest, p->turn)) ++child;
                if (!before(h[child], l, dest, p->turn)) break;
                h[n] = h[child];
                n = child;
            }
            h[n] = l;
        }
        if (rank_local(h[0], dest, p->turn) < 3 &&
            (!best || before(h[0], best, dest, p->turn))) best = h[0];
    }
    return best;
}

static ready_task_t* take(ws_worker_t* w, uint64_t now, kova_run_lease_t* out, bool* stolen) {
    fair_pool_t* p = pool(w);
    if (!p || !atomic_load_explicit(&p->pending, memory_order_acquire)) return NULL;
    if (p->worker[w->index].claim.item) return NULL;
    keel_lightlock_lock(&p->gate);
    ++p->turn;
    local_t* l;
    while ((l = candidate(p, w->index))) {
        group_t* g = l->group;
        queue_t* q = &l->queue[l->worker == w->index && l->queue[1].count];
        ready_task_t* item = q->head;
        keel_sl_task_layout_t* sl = stackless(item);
        kova_task_sched_sidecar_t* hot = sl ? kova_sched_sidecar(sl) : NULL;
        kova_resource_group_t* owner = hot ? hot->group : item->group;
        if (owner != g->owner || owner->generation != g->generation ||
            (sl && sl->run.pin && sl->run.pin != (uintptr_t)w))
            keel_rt_fatal_trap("invalid fair queue owner");
        claim_t c = {.group = g, .item = item, .native_dispatch = !out && !sl};
        kova_resource_group_t* policy = g->policy.shared ? &g->policy : owner;
        bool cleanup = sl ? atomic_load(&sl->run.destroying) != 0 : item->admission_lane != 0;
        uint64_t quantum = cleanup ? KOVA_CPU_CLEANUP_NS : KOVA_CPU_BASE_NS;
        /* Native dispatch_claim owns S4's final debit, suspension and
         * renewal. Only reserve virtual service here for that entry. */
        if (c.native_dispatch) {
            c.lease.reserved_cpu_ns = quantum;
        } else if (!kova_credit_reserve(policy, cleanup ? KOVA_CPU_CLEANUP : KOVA_CPU_ORDINARY,
                                        quantum, now, &c.lease)) {
            g->blocked_turn = p->turn;
            g->next_refill = now + KOVA_CPU_MIN_NS;
            continue;
        }
        g->next_refill = 0;
        for (group_t* a = g; a != p->root; a = a->parent) {
            --a->runnable;
            ++a->running;
            a->reserved_vruntime += virtual_ns(c.lease.reserved_cpu_ns, a->weight);
            ++a->version;
        }
        /* Transfer the sole queue reference directly to the destination
         * claim. No second publication, credit, or ready timestamp. */
        q->head = successor(item);
        if (!--q->count) q->tail = NULL;
        link_item(item, NULL);
        mark(l);
        if (!l->queue[0].count && !l->queue[1].count) {
            worker_t* src = &p->worker[l->worker];
            src->heap[0] = src->heap[--src->count];
        }
        kova_queue_transition(hot, KOVA_QUEUE_GROUP, KOVA_QUEUE_DISPATCH_LEASED);
        if (hot) hot->last_worker = (uint16_t)w->index;
        if (stolen) *stolen = w->index != l->worker;
        atomic_fetch_sub_explicit(&p->pending, 1, memory_order_release);
        p->worker[w->index].claim = c;
        if (out) *out = c.lease;
        keel_lightlock_unlock(&p->gate);
        return item;
    }
    keel_lightlock_unlock(&p->gate);
    return NULL;
}

ready_task_t* kova_fair_take(ws_worker_t* w, uint64_t now, kova_run_lease_t* out) {
    return out ? take(w, now, out, NULL) : NULL;
}

ready_task_t* kova_fair_pick(ws_worker_t* w, uint64_t now, bool* stolen) {
    return take(w, now, NULL, stolen);
}

static void account(fair_pool_t* p, claim_t c, uint64_t actual) {
    keel_lightlock_lock(&p->gate);
    for (group_t* a = c.group; a != p->root; a = a->parent) {
        --a->running;
        a->reserved_vruntime -= virtual_ns(c.lease.reserved_cpu_ns, a->weight);
        if (actual != UINT64_MAX) a->committed_vruntime += virtual_ns(actual, a->weight);
        ++a->version;
        update_min(p, a->parent, a);
    }
    keel_lightlock_unlock(&p->gate);
}

static void release_claim(claim_t* c) {
    keel_sl_task_layout_t* sl = stackless(c->item);
    if (sl) kova_queue_transition(kova_sched_sidecar(sl), KOVA_QUEUE_DISPATCH_LEASED, KOVA_QUEUE_NONE);
    c->item = NULL;
}

static void finish(fair_pool_t* p, claim_t c, kova_run_lease_t* lease, uint64_t wall, uint64_t cpu) {
    uint64_t actual = cpu != UINT64_MAX && cpu > lease->start_cpu_ns ? cpu - lease->start_cpu_ns :
                      wall > lease->start_wall_ns ? wall - lease->start_wall_ns : 0;
    account(p, c, actual);
    if (!c.native_dispatch) kova_fair_settle(NULL, lease, wall, cpu);
}

void kova_fair_finish(ws_worker_t* w, kova_run_lease_t* lease, uint64_t wall, uint64_t cpu) {
    fair_pool_t* p = pool(w);
    claim_t* c = &p->worker[w->index].claim;
    if (!lease->group || !c->item || lease->group != c->lease.group ||
        lease->lease_id != c->lease.lease_id) return;
    release_claim(c);
    finish(p, *c, lease, wall, cpu);
}

/* A borrowed native stack moves to an independent carrier. S4 obtains
 * that carrier's lease only after the handoff succeeds. */
void kova_fair_handoff(ws_worker_t* w, ready_task_t* item) {
    fair_pool_t* p = pool(w);
    if (!p) return;
    claim_t* c = &p->worker[w->index].claim;
    if (c->item == item) {
        release_claim(c);
        account(p, *c, UINT64_MAX);
    }
}

void kova_fair_dispatch(ws_worker_t* w, keel_sched_obs_worker_t* running, ready_task_t* item) {
    fair_pool_t* p = pool(w);
    if (!p || p->worker[w->index].claim.item != item) {
        kova_sched_dispatch_task(w->sched, running, item);
        return;
    }
    claim_t c = p->worker[w->index].claim;
    release_claim(&p->worker[w->index].claim);
    c.lease.start_wall_ns = keel_monotonic_now_ns();
    c.lease.start_cpu_ns = kova_credit_thread_cpu_ns();
    kova_sched_dispatch_task(w->sched, running, item);
    uint64_t cpu = kova_credit_thread_cpu_ns();
    finish(p, c, &c.lease, keel_monotonic_now_ns(), cpu);
    if (atomic_load(&p->pending)) kova_sched_idle_publish(w->sched, NULL, false);
}

size_t kova_fair_load(ws_worker_t* w) {
    fair_pool_t* p = pool(w);
    if (!p) return 0;
    keel_lightlock_lock(&p->gate);
    size_t n = p->worker[w->index].count;
    keel_lightlock_unlock(&p->gate);
    return n;
}

uint64_t kova_fair_next_refill(ws_worker_t* w, uint64_t now) {
    fair_pool_t* p = pool(w);
    uint64_t when = UINT64_MAX;
    if (!p || !atomic_load(&p->pending)) return when;
    keel_lightlock_lock(&p->gate);
    for (group_t* g = p->groups; g; g = g->next)
        if (g->runnable && g->next_refill && g->next_refill < when) when = g->next_refill;
    keel_lightlock_unlock(&p->gate);
    return when < now ? now : when;
}
