#include "rt_sched_mail.h"
#include "rt_sched_credit.h"
#include <stdlib.h>
#include <string.h>

enum {
    NICE_0_WEIGHT = 1024,
    SLEEPER_BONUS_VNS = 50000,
    IDLE_NATIVE_GROUPS = 64,
    COLLECT_REGISTERED_BUDGET = 8,
    PRUNE_DEBT_BUDGET = 8
};

typedef struct group group_t;
typedef struct debt debt_t;

struct debt {
    debt_t *parent_next, *parent_prev;
    debt_t *bucket_next;
    debt_t *parent_bucket_next;
    group_t* parent; /* NULL when parent is a detached evicted native group */
    uintptr_t parent_address;
    uint64_t parent_id;
    uint64_t parent_generation;
    uintptr_t address;
    uint64_t id;
    uint64_t generation;
    uint64_t committed;
    uint64_t parent_rebase;
};

typedef struct {
    debt_t *first, *last;
} debt_list_t;

/* One intrusive node per index. A zero slot means absent. Reserve space
 * at publication so that settlement and native rollback cannot fail. */
typedef struct {
    void* owner;
    uint64_t key, tie;
    size_t slot;
} node_t;

typedef struct {
    node_t** items;
    size_t count, capacity;
} heap_t;

static bool reserve_heap(heap_t* h, size_t needed) {
    if (needed <= h->capacity) return true;
    size_t capacity = h->capacity ? 2 * h->capacity : 4;
    node_t** items = realloc(h->items, (capacity + 1) * sizeof(*items));
    if (!items) return false;
    h->items = items;
    h->capacity = capacity;
    return true;
}

static bool less(node_t* a, node_t* b) {
    return a->key < b->key || (a->key == b->key && a->tie < b->tie);
}

static void place(heap_t* h, size_t i, node_t* n) {
    h->items[i] = n;
    n->slot = i;
}

static void index_node(heap_t* h, node_t* n, void* owner, uint64_t key, uint64_t tie) {
    size_t i = n->slot;
    if (!owner) {
        if (!i) return;
        n->slot = 0;
        if (i == h->count--) return;
        n = h->items[h->count + 1];
    } else {
        if (i && n->key == key && n->tie == tie) return;
        n->owner = owner;
        n->key = key;
        n->tie = tie;
        if (!i) i = ++h->count;
    }
    while (i > 1 && less(n, h->items[i/2])) {
        place(h, i, h->items[i/2]);
        i /= 2;
    }
    while (2*i <= h->count) {
        size_t j = 2*i;
        if (j < h->count && less(h->items[j+1], h->items[j])) ++j;
        if (!less(h->items[j], n)) break;
        place(h, i, h->items[j]);
        i = j;
    }
    place(h, i, n);
}

typedef struct {
    ready_task_t* item;
    uint64_t ns, sequence, generation;
} deadline_t;

enum { NORMAL, HIGH, BG, CLEAN, EDF, NONE, PAGE_SIZE = 64 };
typedef struct {
    ready_task_t *head[EDF], *tail[EDF];
    ready_task_t *lifo, *previous;
    unsigned lifo_lane;
    uint64_t lifo_start;
    deadline_t** pages;
    size_t page_count, deadlines;
    size_t count;
} queue_t;

typedef struct local {
    struct local* next;
    group_t* group;
    size_t worker, native_claims;
    node_t head[NONE - BG];
    queue_t queue[2]; /* separate physical pins from movable work */
} local_t;

typedef struct {
    uint64_t committed, reserved;
    size_t runnable, running;
    bool started;
} entity_t;

/* Each parent schedules eligible subtrees, never individual descendants.
 * A movable path is shared by all workers. A pin path exists only where
 * that worker has published a physical pin in the subtree. */
typedef struct route {
    heap_t children;
    node_t link;
    struct route *parent, *next, **prev, *allocated_next;
    size_t slots;
} route_t;

struct group {
    group_t *parent, *next, **prev;
    group_t *idle_next, *idle_prev;
    uint64_t id;
    uintptr_t address;
    uint64_t generation;
    uint32_t weight;
    /* Direct work competes with children here. The aggregate competes
     * with sibling groups one level up and includes all descendants. */
    entity_t self, aggregate;
    uint64_t minimum_vruntime, rebased, parent_rebase;
    heap_t children;
    debt_list_t debts;
    size_t child_count;
    node_t active_child, refill;
    route_t movable;
    route_t **pins, *active_pins, *allocated_pins;
    local_t* allocated_locals;
    group_t* skipped;
    bool blocked;
    uint64_t order, next_refill, native_retry;
    unsigned cursor, cleanup_bps;
    size_t backlog[NONE];
    uint64_t sequence;
    int64_t deficit[3], cleanup, deadline_credit;
    /* Movable normal/high sources plus worker eligibility by pin class.
     * Each bitmap has a summary of nonempty words and one top word. */
    uint64_t* bits;
    size_t words, stride, locals;
    heap_t heads[NONE - BG];
    /* Registry groups have an S3 ledger in shared. Never reinterpret that
     * object as S4 storage. A scheduler owns one parallel credit tree. */
    kova_resource_group_t policy;
    kova_group_shared_t credit;
    size_t publishers;
    local_t* local[];
};

typedef struct {
    group_t* group;
    ready_task_t* item;
    kova_run_lease_t lease;
    local_t* source;
    bool native_dispatch, pinned, lifo;
    unsigned lane;
    uint64_t chain_start;
} claim_t;

typedef struct {
    _Atomic size_t published_groups;
    claim_t claim;
    unsigned streak;
} worker_t;

typedef struct {
    group_t *first, *last;
    size_t count;
} idle_list_t;

struct fair_pool {
    keel_lightlock_t gate;
    size_t workers, words;
    group_t *groups;
    group_t** table;
    size_t group_count, capacity, local_count;
    group_t* root;
    idle_list_t native, registered;
    uint64_t collected_epoch;
    size_t registered_scan_remaining;
    debt_t** debt_buckets;
    debt_t** detached_parent_buckets;
    debt_list_t detached_debts;
    size_t debt_capacity, debt_count;
    heap_t refills;
    uint64_t order;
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

static void free_routes(group_t* g) {
    free(g->movable.children.items);
    while (g->allocated_pins) {
        route_t* r = g->allocated_pins;
        g->allocated_pins = r->allocated_next;
        if (r->parent) --r->parent->slots;
        free(r->children.items);
        free(r);
    }
    free(g->pins);
}

static void free_group(group_t* g) {
    free_routes(g);
    while (g->allocated_locals) {
        local_t* l = g->allocated_locals;
        g->allocated_locals = l->next;
        for (unsigned j = 0; j < 2; ++j) {
            queue_t* q = &l->queue[j];
            for (size_t k = 0; k < q->page_count; ++k) free(q->pages[k]);
            free(q->pages);
        }
        free(l);
    }
    for (unsigned i = BG; i < NONE; ++i) free(g->heads[i-BG].items);
    free(g->children.items);
    if (g->policy.shared) kova_credit_destroy(&g->policy);
    keel_task_aligned_free(g);
}

static void remove_debt(fair_pool_t* p, debt_t* d);
static void free_debts(fair_pool_t* p, group_t* parent);

void kova_fair_destroy(fair_pool_t* p) {
    if (!p) return;
    while (p->groups) {
        group_t* g = p->groups;
        p->groups = g->next;
        free_debts(p, g);
        free_group(g);
    }
    free_debts(p, p->root);
    while (p->detached_debts.first)
        remove_debt(p, p->detached_debts.first);
    free(p->debt_buckets);
    free(p->detached_parent_buckets);
    free(p->table);
    free(p->refills.items);
    free_routes(p->root);
    free(p->root->children.items);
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

/* Keep the linear-probe table at most half full. Addresses alone are
 * insufficient because the resource registry reuses storage. */
static size_t slot(fair_pool_t* p, uintptr_t owner, uint64_t id, uint64_t generation) {
    uint64_t key = (owner >> 6) ^ (generation * UINT64_C(0x9e3779b97f4a7c15));
    key = (key ^ (key >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    size_t i = (key ^ (key >> 27)) & (p->capacity - 1);
    while (p->table[i] && (p->table[i]->address != owner || p->table[i]->id != id ||
                           p->table[i]->generation != generation))
        i = (i + 1) & (p->capacity - 1);
    return i;
}

static group_t* lookup(fair_pool_t* p, kova_resource_group_t* owner) {
    return p->capacity ? p->table[slot(p, (uintptr_t)owner, owner->id, owner->generation)] : NULL;
}

static bool grow_table(fair_pool_t* p) {
    if (p->group_count < p->capacity / 2) return true;
    size_t capacity = p->capacity ? 2 * p->capacity : 16;
    group_t** table = calloc(capacity, sizeof(*table));
    if (!table) return false;
    free(p->table);
    p->table = table;
    p->capacity = capacity;
    for (group_t* g = p->groups; g; g = g->next)
        table[slot(p, g->address, g->id, g->generation)] = g;
    return true;
}

extern kova_resource_group_t* kova_rg_get(uint64_t id, uint64_t generation);
extern void kova_rg_put(uint64_t id, uint64_t generation);
extern uint64_t kova_rg_retire_epoch(void);

static size_t debt_hash(uintptr_t address, size_t capacity) {
    uint64_t key = address >> 6;
    key = (key ^ (key >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    return (key ^ (key >> 27)) & (capacity - 1);
}

static uint64_t debt_adjusted(group_t* parent, const debt_t* d) {
    uint64_t delta = parent->rebased - d->parent_rebase;
    return d->committed > delta ? d->committed - delta : 0;
}

static void unlink_debt_list(debt_list_t* list, debt_t* d) {
    if (d->parent_prev) d->parent_prev->parent_next = d->parent_next;
    else list->first = d->parent_next;
    if (d->parent_next) d->parent_next->parent_prev = d->parent_prev;
    else list->last = d->parent_prev;
}

static void append_debt_list(debt_list_t* list, debt_t* d) {
    d->parent_next = NULL;
    d->parent_prev = list->last;
    if (list->last) list->last->parent_next = d;
    else list->first = d;
    list->last = d;
}

static void remove_debt(fair_pool_t* p, debt_t* d) {
    if (d->parent) {
        unlink_debt_list(&d->parent->debts, d);
    } else {
        unlink_debt_list(&p->detached_debts, d);
        size_t pb = debt_hash(d->parent_address, p->debt_capacity);
        debt_t** pcur = &p->detached_parent_buckets[pb];
        while (*pcur) {
            if (*pcur == d) {
                *pcur = d->parent_bucket_next;
                break;
            }
            pcur = &(*pcur)->parent_bucket_next;
        }
    }
    size_t b = debt_hash(d->address, p->debt_capacity);
    debt_t** cur = &p->debt_buckets[b];
    while (*cur) {
        if (*cur == d) {
            *cur = d->bucket_next;
            break;
        }
        cur = &(*cur)->bucket_next;
    }
    --p->debt_count;
    free(d);
}

static void free_debts(fair_pool_t* p, group_t* parent) {
    while (parent->debts.first)
        remove_debt(p, parent->debts.first);
}

static void grow_debt_buckets(fair_pool_t* p) {
    if (p->debt_count < p->debt_capacity / 2) return;
    size_t capacity = p->debt_capacity ? 2 * p->debt_capacity : 32;
    debt_t** buckets = calloc(capacity, sizeof(*buckets));
    debt_t** pbuckets = calloc(capacity, sizeof(*pbuckets));
    if (!buckets || !pbuckets) {
        free(buckets);
        free(pbuckets);
        return;
    }
    for (size_t i = 0; i < p->debt_capacity; ++i) {
        debt_t* d = p->debt_buckets[i];
        while (d) {
            debt_t* next = d->bucket_next;
            size_t b = debt_hash(d->address, capacity);
            d->bucket_next = buckets[b];
            buckets[b] = d;
            d = next;
        }
        d = p->detached_parent_buckets[i];
        while (d) {
            debt_t* next = d->parent_bucket_next;
            size_t pb = debt_hash(d->parent_address, capacity);
            d->parent_bucket_next = pbuckets[pb];
            pbuckets[pb] = d;
            d = next;
        }
    }
    free(p->debt_buckets);
    free(p->detached_parent_buckets);
    p->debt_buckets = buckets;
    p->detached_parent_buckets = pbuckets;
    p->debt_capacity = capacity;
}

static void detach_debts(fair_pool_t* p, group_t* parent) {
    while (parent->debts.first) {
        debt_t* d = parent->debts.first;
        uint64_t adj = debt_adjusted(parent, d);
        if (adj <= parent->minimum_vruntime) {
            remove_debt(p, d);
            continue;
        }
        unlink_debt_list(&parent->debts, d);
        d->parent = NULL;
        d->committed = adj - parent->minimum_vruntime;
        d->parent_rebase = 0;
        append_debt_list(&p->detached_debts, d);
        size_t pb = debt_hash(d->parent_address, p->debt_capacity);
        d->parent_bucket_next = p->detached_parent_buckets[pb];
        p->detached_parent_buckets[pb] = d;
    }
}

static void reattach_child_debts(fair_pool_t* p, group_t* parent) {
    if (!p->debt_capacity) return;
    size_t pb = debt_hash(parent->address, p->debt_capacity);
    debt_t** cur = &p->detached_parent_buckets[pb];
    while (*cur) {
        debt_t* d = *cur;
        if (d->parent_address != parent->address) {
            cur = &d->parent_bucket_next;
            continue;
        }
        if (!parent->policy.shared &&
            d->parent_id == parent->id &&
            d->parent_generation == parent->generation) {
            *cur = d->parent_bucket_next;
            d->parent_bucket_next = NULL;
            unlink_debt_list(&p->detached_debts, d);
            d->parent = parent;
            d->parent_rebase = parent->rebased;
            append_debt_list(&parent->debts, d);
        } else {
            remove_debt(p, d);
        }
    }
}

static bool save_debt(fair_pool_t* p, group_t* g, uint64_t adj) {
    grow_debt_buckets(p);
    if (!p->debt_capacity) return false;
    size_t b = debt_hash(g->address, p->debt_capacity);
    debt_t* d = p->debt_buckets[b];
    while (d) {
        debt_t* next = d->bucket_next;
        if (d->address == g->address) {
            if (d->parent == g->parent && d->id == g->id && d->generation == g->generation) {
                d->committed = adj;
                d->parent_rebase = g->parent->rebased;
                return true;
            }
            remove_debt(p, d);
        }
        d = next;
    }
    d = calloc(1, sizeof(*d));
    if (!d) return false;
    d->parent = g->parent;
    d->parent_address = g->parent->address;
    d->parent_id = g->parent->id;
    d->parent_generation = g->parent->generation;
    d->address = g->address;
    d->id = g->id;
    d->generation = g->generation;
    d->committed = adj;
    d->parent_rebase = g->parent->rebased;
    append_debt_list(&g->parent->debts, d);
    b = debt_hash(g->address, p->debt_capacity);
    d->bucket_next = p->debt_buckets[b];
    p->debt_buckets[b] = d;
    ++p->debt_count;
    return true;
}

static void take_debt(fair_pool_t* p, group_t* g) {
    if (!p->debt_capacity) return;
    size_t b = debt_hash(g->address, p->debt_capacity);
    debt_t* d = p->debt_buckets[b];
    while (d) {
        debt_t* next = d->bucket_next;
        if (d->address == g->address) {
            if (!g->policy.shared && d->parent == g->parent &&
                d->id == g->id && d->generation == g->generation) {
                uint64_t adj = debt_adjusted(g->parent, d);
                if (adj > g->parent->minimum_vruntime) {
                    g->aggregate.committed = adj;
                    g->aggregate.started = true;
                    g->parent_rebase = g->parent->rebased;
                }
            }
            remove_debt(p, d);
        }
        d = next;
    }
}

static void prune_debts(fair_pool_t* p, group_t* parent, size_t budget) {
    for (size_t i = 0; i < budget && parent->debts.first; ++i) {
        debt_t* d = parent->debts.first;
        if (debt_adjusted(parent, d) <= parent->minimum_vruntime) {
            remove_debt(p, d);
        } else if (d->parent_next) {
            parent->debts.first = d->parent_next;
            d->parent_next->parent_prev = NULL;
            d->parent_prev = parent->debts.last;
            d->parent_next = NULL;
            parent->debts.last->parent_next = d;
            parent->debts.last = d;
        } else {
            break;
        }
    }
}

static void leave_idle(fair_pool_t* p, group_t* g) {
    idle_list_t* list = g->policy.shared ? &p->registered : &p->native;
    if (!g->idle_prev && list->first != g) return;
    if (g->idle_prev) g->idle_prev->idle_next = g->idle_next;
    else list->first = g->idle_next;
    if (g->idle_next) g->idle_next->idle_prev = g->idle_prev;
    else list->last = g->idle_prev;
    g->idle_prev = g->idle_next = NULL;
    --list->count;
}

/* A native claim holds an aggregate running slot until rollback or
 * completion. The aggregate also covers all descendant reservations. */
static void note_idle_internal(fair_pool_t* p, group_t* g, bool mark_scan) {
    if (!g->parent || g->publishers || g->child_count || g->aggregate.runnable ||
        g->aggregate.running || g->aggregate.reserved || g->refill.slot ||
        (g->policy.shared && atomic_load(&g->policy.refs) != 1)) return;
    idle_list_t* list = g->policy.shared ? &p->registered : &p->native;
    if (g->idle_prev || list->first == g) return;
    g->idle_prev = list->last;
    if (list->last) list->last->idle_next = g;
    else list->first = g;
    list->last = g;
    ++list->count;
    if (mark_scan && g->policy.shared)
        p->registered_scan_remaining = list->count;
}

static void note_idle(fair_pool_t* p, group_t* g) {
    note_idle_internal(p, g, true);
}

static bool retire_idle(fair_pool_t* p, group_t* g) {
    group_t* parent = g->parent;
    /* Preserve weighted scheduling debt for live native generations across
     * sparse storage eviction until the parent catches up or the owner dies. */
    if (!g->policy.shared && g->aggregate.started) {
        uint64_t delta = parent->rebased - g->parent_rebase;
        uint64_t adj = g->aggregate.committed > delta ? g->aggregate.committed - delta : 0;
        if (adj > parent->minimum_vruntime && !save_debt(p, g, adj))
            return false;
    }
    leave_idle(p, g);
    size_t i = slot(p, g->address, g->id, g->generation);
    p->table[i] = NULL;
    /* Close the probe cluster so misses can still stop at an empty slot. */
    while (p->table[i = (i+1) & (p->capacity-1)]) {
        group_t* next = p->table[i];
        p->table[i] = NULL;
        p->table[slot(p, next->address, next->id, next->generation)] = next;
    }
    *g->prev = g->next;
    if (g->next) g->next->prev = g->prev;
    --p->group_count;
    p->local_count -= g->locals;
    --parent->child_count;
    if (!g->policy.shared) detach_debts(p, g);
    else free_debts(p, g);
    free_group(g);
    note_idle(p, parent);
    return true;
}

/* Native credit lives in the caller. Keep recently sleeping entities for
 * vruntime continuity, but never dereference a dormant caller address.
 * Registry credit lives here and must survive as long as its generation.
 * Probe dormant handles outside the arbiter in bounded O(1) batches whenever
 * a generation is newly parked or the global retirement epoch advances. */
static void collect_idle(fair_pool_t* p, unsigned budget) {
    if (!p->registered.first) {
        p->registered_scan_remaining = 0;
        return;
    }
    uint64_t epoch = kova_rg_retire_epoch();
    if (epoch != p->collected_epoch) {
        p->collected_epoch = epoch;
        p->registered_scan_remaining = p->registered.count;
    }
    size_t n = p->registered_scan_remaining;
    if (!n) return;
    if (n > budget) n = budget;
    for (size_t i = 0; i < n && p->registered.first; ++i) {
        group_t* g = p->registered.first;
        if (p->registered_scan_remaining) --p->registered_scan_remaining;
        leave_idle(p, g);
        ++g->publishers;
        keel_lightlock_unlock(&p->gate);
        bool live = kova_rg_get(g->id, g->generation) != NULL;
        if (live) kova_rg_put(g->id, g->generation);
        keel_lightlock_lock(&p->gate);
        --g->publishers;
        note_idle_internal(p, g, false);
        if (!live && (g->idle_prev || p->registered.first == g)) retire_idle(p, g);
    }
}

/* Enter and return locked. A publisher pins the path while the gate
 * is dropped for queue storage or construction of a child policy. */
static group_t* ensure_group(fair_pool_t* p, kova_resource_group_t* owner, uint64_t now) {
    group_t* g = owner ? lookup(p, owner) : p->root;
    if (g) {
        leave_idle(p, g);
        ++g->publishers;
        return g;
    }
    group_t* parent = ensure_group(p, owner->parent, now);
    if (!parent) return NULL;
    keel_lightlock_unlock(&p->gate);
    size_t stride = p->words + (p->words + 63) / 64 + 1;
    size_t bytes = sizeof(group_t) + p->workers * sizeof(local_t*) + 4 * sizeof(uint64_t) * stride;
    bytes = (bytes + 63) & ~(size_t)63;
    group_t* fresh = keel_task_aligned_alloc(bytes);
    if (!fresh) {
        keel_lightlock_lock(&p->gate);
        --parent->publishers;
        note_idle(p, parent);
        return NULL;
    }
    memset(fresh, 0, bytes);
    fresh->parent = parent;
    fresh->address = (uintptr_t)owner;
    fresh->generation = owner->generation;
    fresh->weight = owner->weight;
    fresh->id = owner->id;
    fresh->cleanup_bps = owner->cleanup_bps ? owner->cleanup_bps : 625;
    fresh->deadline_credit = KOVA_CPU_BASE_NS;
    fresh->cursor = HIGH;
    fresh->bits = (void*)(fresh->local + p->workers);
    fresh->words = p->words;
    fresh->stride = stride;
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
            keel_lightlock_lock(&p->gate);
            --parent->publishers;
            note_idle(p, parent);
            return NULL;
        }
    }
    keel_lightlock_lock(&p->gate);
    --parent->publishers;
    g = lookup(p, owner);
    if (!g && grow_table(p) && reserve_heap(&p->refills, p->group_count + 1) &&
        reserve_heap(&parent->children, parent->child_count + 1) &&
        reserve_heap(&parent->movable.children, parent->child_count + 1)) {
        fresh->order = ++p->order;
        fresh->movable.parent = &parent->movable;
        reattach_child_debts(p, fresh);
        take_debt(p, fresh);
        ++parent->child_count;
        p->table[slot(p, fresh->address, fresh->id, fresh->generation)] = fresh;
        ++p->group_count;
        fresh->prev = &p->groups;
        fresh->next = p->groups;
        if (p->groups) p->groups->prev = &fresh->next;
        p->groups = fresh;
        g = fresh;
    } else {
        if (fresh->policy.shared) kova_credit_destroy(&fresh->policy);
        keel_task_aligned_free(fresh);
    }
    if (g) {
        leave_idle(p, g);
        ++g->publishers;
    } else note_idle(p, parent);
    return g;
}

static local_t* ensure_local(fair_pool_t* p, group_t* g, size_t worker) {
    if (!g->local[worker]) {
        keel_lightlock_unlock(&p->gate);
        local_t* l = calloc(1, sizeof(*l));
        keel_lightlock_lock(&p->gate);
        if (!g->local[worker] && l) {
            for (unsigned i = BG; i < NONE; ++i) {
                if (!reserve_heap(&g->heads[i-BG], g->locals + 1)) {
                    free(l);
                    return NULL;
                }
            }
            ++g->locals;
            l->group = g;
            l->worker = worker;
            l->next = g->allocated_locals;
            g->allocated_locals = l;
            g->local[worker] = l;
            ++p->local_count;
        } else free(l);
    }
    return g->local[worker];
}

static uint64_t effective(entity_t* e) {
    return e->committed + e->reserved;
}

static bool active(entity_t* e) {
    return e->runnable || e->running;
}

static void activate(entity_t* e, uint64_t min) {
    if (!active(e)) {
        uint64_t floor = min > SLEEPER_BONUS_VNS ? min - SLEEPER_BONUS_VNS : 0;
        if (!e->started) e->committed = min;
        else if (e->committed < floor) e->committed = floor;
        e->started = true;
    }
    ++e->runnable;
}

static uint64_t virtual_ns(uint64_t ns, uint32_t weight) {
    if (!ns) ns = 1;
    if (ns >= (UINT64_C(1) << 62) / NICE_0_WEIGHT * (weight < 1024 ? weight : 1024))
        return UINT64_C(1) << 62;
    return ns / weight * NICE_0_WEIGHT + (ns % weight * NICE_0_WEIGHT + weight - 1) / weight;
}

static void rebase(entity_t* e, uint64_t baseline) {
    e->committed -= e->committed < baseline ? e->committed : baseline;
}

static void index_child(group_t* g) {
    index_node(&g->parent->children, &g->active_child, active(&g->aggregate) ? g : NULL,
               effective(&g->aggregate), 0);
}

static void index_refill(fair_pool_t* p, group_t* g) {
    if (!g->self.runnable) g->next_refill = UINT64_MAX;
    bool queued = g->next_refill && g->next_refill != UINT64_MAX;
    index_node(&p->refills, &g->refill, queued ? g : NULL, g->next_refill, 0);
}

static void update_min(group_t* parent, entity_t* last) {
    entity_t* self = &parent->self;
    uint64_t min = active(self) ? effective(self) : UINT64_MAX;
    heap_t* children = &parent->children;
    if (children->count && children->items[1]->key < min) min = children->items[1]->key;
    if (min == UINT64_MAX) min = effective(last);
    if (min > parent->minimum_vruntime) parent->minimum_vruntime = min;
    if (effective(last) < (UINT64_C(1) << 62)) return;
    uint64_t baseline = parent->minimum_vruntime;
    if (active(self) && self->committed < baseline) baseline = self->committed;
    for (size_t i = 1; i <= children->count; ++i) {
        group_t* g = children->items[i]->owner;
        if (g->aggregate.committed < baseline) baseline = g->aggregate.committed;
    }
    for (size_t i = 1; i <= children->count; ++i) children->items[i]->key -= baseline;
    rebase(self, baseline);
    /* Sleeping children catch up on activation without a history scan. */
    parent->rebased += baseline;
    for (size_t i = 1; i <= children->count; ++i) {
        group_t* g = children->items[i]->owner;
        if (g->movable.link.slot) g->movable.link.key -= baseline;
        for (route_t* r = g->active_pins; r; r = r->next) r->link.key -= baseline;
        rebase(&g->aggregate, baseline);
        g->parent_rebase = parent->rebased;
    }
    parent->minimum_vruntime -= baseline;
}

static void reserve_entity(entity_t* e, uint64_t ns, uint32_t weight) {
    --e->runnable;
    ++e->running;
    e->reserved += virtual_ns(ns, weight);
}

static void settle_entity(group_t* g, bool aggregate, uint64_t reserved, uint64_t actual) {
    entity_t* e = aggregate ? &g->aggregate : &g->self;
    uint32_t weight = g->weight;
    --e->running;
    e->reserved -= virtual_ns(reserved, weight);
    if (actual != UINT64_MAX) e->committed += virtual_ns(actual, weight);
    if (aggregate) index_child(g);
    update_min(aggregate ? g->parent : g, e);
}

enum { MOVABLE = 2, PINNED = 3 };

static unsigned first_bit(uint64_t bits) {
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctzll(bits);
#else
    unsigned n = 0;
    while (!(bits & 1)) { bits >>= 1; ++n; }
    return n;
#endif
}

static void set_worker(group_t* g, unsigned map, size_t worker, bool present) {
    uint64_t* bits = g->bits + map*g->stride;
    uint64_t* summary = bits + g->words;
    uint64_t* top = bits + g->stride - 1;
    size_t word = worker / 64, block = word / 64;
    uint64_t bit = UINT64_C(1) << (worker % 64);
    uint64_t mask = UINT64_C(1) << (word % 64);
    if (present) {
        bits[word] |= bit;
        summary[block] |= mask;
        *top |= UINT64_C(1) << block;
    } else if (!(bits[word] &= ~bit) && !(summary[block] &= ~mask)) {
        *top &= ~(UINT64_C(1) << block);
    }
}

static bool has_worker(group_t* g, unsigned map, size_t worker) {
    return (g->bits[map*g->stride + worker/64] >> (worker%64)) & 1;
}

/* Find the first source in cyclic order from dest. At most 65535
 * workers, so even the largest pool has only 16 summary words. */
static local_t* first_worker(group_t* g, unsigned map, size_t dest) {
    uint64_t* bits = g->bits + map*g->stride;
    uint64_t* summary = bits + g->words;
    uint64_t top = bits[g->stride - 1];
    if (!top) return NULL;
    size_t word = dest / 64, block = word / 64;
    uint64_t candidates = bits[word] & (UINT64_MAX << (dest%64));
    if (!candidates) {
        uint64_t words = summary[block] & ((UINT64_MAX - 1) << (word%64));
        if (!words) {
            uint64_t blocks = top & ((UINT64_MAX - 1) << block);
            block = first_bit(blocks ? blocks : top);
            words = summary[block];
        }
        word = block*64 + first_bit(words);
        candidates = bits[word];
    }
    return g->local[word*64 + first_bit(candidates)];
}

static deadline_t* entry(queue_t* q, size_t i) {
    return &q->pages[i / PAGE_SIZE][i % PAGE_SIZE];
}

static bool sooner(deadline_t a, deadline_t b) {
    if (a.ns != b.ns) return a.ns < b.ns;
    if (a.sequence != b.sequence) return a.sequence < b.sequence;
    return a.generation < b.generation;
}

/* Called and returned locked. Page storage never moves. Only a directory
 * of pointers is copied when a competing publisher has not grown it. */
static bool reserve_page(fair_pool_t* p, queue_t* q) {
    size_t n = q->page_count;
    keel_lightlock_unlock(&p->gate);
    deadline_t* page = calloc(PAGE_SIZE, sizeof(*page));
    deadline_t** pages = calloc(n+1, sizeof(*pages));
    keel_lightlock_lock(&p->gate);
    if (n == q->page_count && page && pages) {
        if (n) memcpy(pages, q->pages, n * sizeof(*pages));
        pages[n] = page;
        page = NULL;
        deadline_t** old = q->pages;
        q->pages = pages;
        pages = old;
        ++q->page_count;
    }
    keel_lightlock_unlock(&p->gate);
    free(pages);
    free(page);
    keel_lightlock_lock(&p->gate);
    return n != q->page_count;
}

static void deadline_push(queue_t* q, deadline_t d) {
    size_t i = q->deadlines++;
    while (i && sooner(d, *entry(q, (i-1)/2))) {
        *entry(q, i) = *entry(q, (i-1)/2);
        i = (i-1)/2;
    }
    *entry(q, i) = d;
}

static void deadline_pop(queue_t* q) {
    deadline_t last = *entry(q, --q->deadlines);
    size_t i = 0;
    while (2*i + 1 < q->deadlines) {
        size_t j = 2*i + 1;
        if (j+1 < q->deadlines && sooner(*entry(q,j+1), *entry(q,j))) ++j;
        if (!sooner(*entry(q,j), last)) break;
        *entry(q,i) = *entry(q,j);
        i = j;
    }
    *entry(q,i) = last;
}

static uint64_t waiting_since(ready_task_t* item) {
    keel_sl_task_layout_t* sl = stackless(item);
    return sl ? kova_sched_sidecar(sl)->ready_since_ns : 0;
}

/* The three ordered lanes need more than a nonempty bit. Index only
 * the changed source head. Pinned queues are local to their claimant. */
static void mark(local_t* l, unsigned lane) {
    group_t* g = l->group;
    queue_t* q = &l->queue[0];
    set_worker(g, MOVABLE, l->worker, q->count != 0);
    set_worker(g, PINNED, l->worker, l->queue[1].count != 0);
    if (lane < BG) {
        set_worker(g, lane, l->worker, q->head[lane] != NULL);
        return;
    }
    deadline_t* d = lane == EDF && q->deadlines ? entry(q, 0) : NULL;
    ready_task_t* head = lane == EDF ? (d ? d->item : NULL) : q->head[lane];
    uint64_t key = d ? d->ns : head ? waiting_since(head) : 0;
    index_node(&g->heads[lane-BG], &l->head[lane-BG], head ? l : NULL,
               key, d ? d->sequence : l->worker);
}

static bool overdue(ready_task_t* item, uint64_t now, uint64_t threshold) {
    uint64_t since = waiting_since(item);
    return now >= since && now - since >= threshold;
}

static void append(queue_t* q, ready_task_t* item, unsigned lane) {
    link_item(item, NULL);
    if (q->tail[lane]) link_item(q->tail[lane], item);
    else q->head[lane] = item;
    q->tail[lane] = item;
}

static const int64_t unit[] = {37500, 50000, 12500};
#define LIMIT (INT64_MAX / 8)
static int64_t charge(int64_t balance, uint64_t amount, int scale, int64_t cap) {
    int64_t factor = scale < 0 ? -scale : scale;
    if (amount > (uint64_t)(2*cap / factor)) return scale < 0 ? -cap : cap;
    int64_t value = balance + (int64_t)amount * scale;
    return value > cap ? cap : value < -cap ? -cap : value;
}

static unsigned ordinary(group_t* g, unsigned mask) {
    int64_t rounds = INT64_MAX;
    for (unsigned i = 0; i < 3; ++i) {
        if (!(mask & (1u << i))) continue;
        /* S4 requires a minimum grant. Carry a smaller residual into
         * the next round instead of dropping it or requesting too little. */
        int64_t need = KOVA_CPU_MIN_NS - g->deficit[i];
        int64_t n = need <= 0 ? 0 : (need + unit[i] - 1) / unit[i];
        if (n < rounds) rounds = n;
    }
    for (unsigned i = 0; i < 3; ++i)
        if (g->backlog[i]) g->deficit[i] = charge(g->deficit[i], rounds, unit[i], LIMIT);
    for (unsigned k = 0; k < 3; ++k) {
        unsigned i = (g->cursor + k) % 3;
        if ((mask & (1u << i)) && g->deficit[i] >= KOVA_CPU_MIN_NS) return i;
    }
    return NONE;
}

static uint64_t refill_time(kova_cpu_authority_t* a, uint64_t rate, uint64_t now) {
    if (rate == UINT64_MAX || (!a->debt_ns && a->available_ns >= KOVA_CPU_MIN_NS)) return now;
    if (!rate || a->debt_ns > UINT64_MAX / KOVA_CPU_PERIOD_NS - KOVA_CPU_MIN_NS) return UINT64_MAX;
    uint64_t missing = a->debt_ns + KOVA_CPU_MIN_NS;
    if (a->available_ns >= missing) return now;
    uint64_t amount = (missing - a->available_ns) * KOVA_CPU_PERIOD_NS - a->refill_remainder;
    uint64_t dt = 1 + (amount - 1) / rate;
    return dt > UINT64_MAX - now ? UINT64_MAX : now + dt;
}

static uint64_t next_grant(kova_resource_group_t* g, unsigned lane, uint64_t now) {
    uint64_t next = now;
    for (; g; g = g->parent) {
        kova_group_shared_t* s = g->shared;
        keel_lightlock_lock(&s->cpu.gate);
        uint64_t t = lane == CLEAN ? refill_time(&s->cleanup, s->cleanup_rate_ns, now)
                                   : refill_time(&s->cpu, g->cpu_rate_ns, now);
        if (lane == EDF) {
            uint64_t d = refill_time(&s->deadline, g->deadline_rate_ns, now);
            if (d > t) t = d;
        }
        keel_lightlock_unlock(&s->cpu.gate);
        if (t > next) next = t;
    }
    return next == now ? UINT64_MAX : next;
}

/* Pick a class across the whole group. Within it prefer the destination
 * worker unless an earlier deadline or an overdue head takes precedence. */
static bool select_lane(fair_pool_t* p, ws_worker_t* w, local_t** src, uint64_t now,
                        bool direct, claim_t* c) {
    group_t* g = c->group;
    local_t* source[NONE] = {0};
    queue_t* selected[NONE] = {0};
    unsigned mask = 0;
    local_t* home = g->local[w->index];
    queue_t* pin = has_worker(g, PINNED, w->index) ? &home->queue[1] : NULL;
    for (unsigned i = 0; i < NONE; ++i) {
        local_t* l;
        if (i < BG) l = first_worker(g, i, w->index);
        else {
            heap_t* h = &g->heads[i-BG];
            l = h->count ? h->items[1]->owner : NULL;
            if (l && i != EDF && home && home->queue[0].head[i] &&
                waiting_since(home->queue[0].head[i]) == h->items[1]->key) l = home;
        }
        queue_t* q = l ? &l->queue[0] : NULL;
        if (pin && (i == EDF
                ? pin->deadlines && (!q || sooner(*entry(pin,0), *entry(q,0)))
                : pin->head[i] && (!q || i < BG ||
                    waiting_since(pin->head[i]) <= waiting_since(q->head[i])))) {
            l = home;
            q = pin;
        }
        source[i] = l;
        selected[i] = q;
        if (l && i <= BG) mask |= 1u << i;
    }
    bool contested = g->backlog[0] || g->backlog[1] || g->backlog[2] || g->backlog[CLEAN];
    bool due = source[CLEAN] && (g->cleanup >= 0 || atomic_load(&w->sched->stopped) ||
        overdue(selected[CLEAN]->head[CLEAN], now, 250000));
    kova_resource_group_t* policy = g->policy.shared ? &g->policy : (kova_resource_group_t*)g->address;
    g->next_refill = UINT64_MAX;
    for (unsigned pass = 0; pass < 4; ++pass) {
        unsigned lane;
        uint64_t quantum = KOVA_CPU_BASE_NS;
        bool promoted = false;
        if (!pass || pass == 3) {
            if (!source[CLEAN] || due != !pass) continue;
            lane = CLEAN;
            quantum = KOVA_CPU_CLEANUP_NS;
        } else if (pass == 1) {
            if (!source[EDF] || (contested && g->deadline_credit < KOVA_CPU_MIN_NS)) continue;
            lane = EDF;
            if (contested && g->deadline_credit < (int64_t)quantum) quantum = g->deadline_credit;
        } else {
            if (!mask) continue;
            promoted = source[BG] && overdue(selected[BG]->head[BG], now, 500000);
            lane = promoted ? BG : ordinary(g, mask);
            if (lane == NONE) continue;
            if (!promoted && g->deficit[lane] < (int64_t)quantum) quantum = g->deficit[lane];
        }
        local_t* l = source[lane];
        queue_t* q = selected[lane];
        bool pinned = q == &l->queue[1];
        ready_task_t* item = lane == EDF ? entry(q,0)->item : q->head[lane];
        uint64_t left = kova_lifo_budget(p->worker[w->index].streak, q->lifo_start, now);
        bool lifo = !promoted && lane < CLEAN && !pinned && l->worker == w->index &&
                    q->lifo && q->lifo_lane == lane && left >= KOVA_CPU_MIN_NS;
        if (lifo) {
            if (left < quantum) quantum = left;
            item = q->lifo;
        }
        c->native_dispatch = direct && !stackless(item);
        kova_cpu_lane_t kind = lane == CLEAN ? KOVA_CPU_CLEANUP :
                               lane == EDF ? KOVA_CPU_DEADLINE : KOVA_CPU_ORDINARY;
        if (c->native_dispatch && g->native_retry > now) {
            if (g->native_retry < g->next_refill) g->next_refill = g->native_retry;
            continue;
        }
        if (c->native_dispatch) c->lease.reserved_cpu_ns = quantum;
        else if (!kova_credit_reserve(policy, kind, quantum, now, &c->lease)) {
            uint64_t t = next_grant(policy, lane, now);
            if (t < g->next_refill) g->next_refill = t;
            continue;
        }
        *src = l;
        c->item = item;
        c->lane = lane;
        c->pinned = pinned;
        c->lifo = lifo;
        if (lane == EDF) g->deadline_credit = charge(g->deadline_credit, c->lease.reserved_cpu_ns, -1, LIMIT);
        if (lane < CLEAN) {
            g->cursor = (lane+1) % 3;
            g->deficit[lane] = charge(g->deficit[lane], c->lease.reserved_cpu_ns, -1, LIMIT);
        }
        return true;
    }
    return false;
}

static route_t* ensure_pin(fair_pool_t* p, group_t* g, size_t dest) {
    if (!g->pins) {
        g->pins = calloc(p->workers, sizeof(*g->pins));
        if (!g->pins) return NULL;
    }
    if (g->pins[dest]) return g->pins[dest];
    route_t* parent = NULL;
    if (g->parent) {
        parent = ensure_pin(p, g->parent, dest);
        if (!parent || !reserve_heap(&parent->children, parent->slots + 1)) return NULL;
    }
    route_t* r = calloc(1, sizeof(*r));
    if (!r) return NULL;
    if (parent) ++parent->slots;
    r->parent = parent;
    r->allocated_next = g->allocated_pins;
    g->allocated_pins = r;
    return g->pins[dest] = r;
}

static void route_link(group_t* g, route_t* r, bool visible) {
    index_node(&r->parent->children, &r->link, visible ? g : NULL,
               effective(&g->aggregate), g->order);
}

/* Update just the path whose queue visibility changed. A reservation
 * changes the shared sibling key in every active pin index on that path. */
static void refresh(group_t* g, size_t dest, bool keys_changed) {
    for (; g->parent; g = g->parent) {
        bool movable = g->bits[(MOVABLE+1)*g->stride-1] && !g->blocked;
        route_link(g, &g->movable, movable || g->movable.children.count);
        route_t* pin = g->pins ? g->pins[dest] : NULL;
        if (pin) {
            bool visible = pin->children.count || (!g->blocked && has_worker(g, PINNED, dest));
            if (visible && !pin->prev) {
                pin->next = g->active_pins;
                if (pin->next) pin->next->prev = &pin->next;
                pin->prev = &g->active_pins;
                g->active_pins = pin;
            } else if (!visible && pin->prev) {
                *pin->prev = pin->next;
                if (pin->next) pin->next->prev = pin->prev;
                pin->prev = NULL;
            }
            route_link(g, pin, visible);
        }
        if (keys_changed)
            for (route_t* r = g->active_pins; r; r = r->next)
                if (r != pin) route_link(g, r, true);
    }
}

static KEEL_THREAD_LOCAL claim_t* executing;

bool kova_fair_ingest(ws_worker_t* w, ready_task_t* item, uint64_t now) {
    keel_sl_task_layout_t* sl = stackless(item);
    kova_task_sched_sidecar_t* hot = sl ? kova_sched_sidecar(sl) : NULL;
    if (sl && (!hot || (sl->run.pin && sl->run.pin != (uintptr_t)w))) return false;
    kova_resource_group_t* owner = hot ? hot->group : item->group;
    if (!owner || !owner->weight || !owner->shared || !owner->depth ||
        owner->depth > KOVA_GROUP_MAX_DEPTH || owner->lifecycle == KOVA_GROUP_RETIRED) return false;
    fair_pool_t* p = ensure_pool(w);
    if (!p || w->index >= p->workers) return false;
    keel_lightlock_lock(&p->gate);
    if (p->registered.first) {
        unsigned budget = owner->depth > COLLECT_REGISTERED_BUDGET
                              ? owner->depth
                              : COLLECT_REGISTERED_BUDGET;
        collect_idle(p, budget);
    }
    group_t* g = ensure_group(p, owner, now);
    if (!g) {
        keel_lightlock_unlock(&p->gate);
        return false;
    }
    worker_t* worker = &p->worker[w->index];
    local_t* l = ensure_local(p, g, w->index);
    if (!l) goto failed;
    bool pinned = sl ? !!sl->run.pin : item->owner_only;
    if (pinned && !ensure_pin(p, g, w->index)) goto failed;
    queue_t* q = &l->queue[pinned];
    bool cleanup = sl ? atomic_load(&sl->run.destroying) != 0 : item->admission_lane != 0;
    unsigned lane = cleanup ? CLEAN : sl && sl->sched_deadline_ns ? EDF :
                    sl && sl->sched_priority <= BG ? sl->sched_priority : NORMAL;
    while (lane == EDF && q->deadlines == q->page_count * PAGE_SIZE)
        if (!reserve_page(p, q)) goto failed;
    --g->publishers;
    if (!l->native_claims && !l->queue[0].count && !l->queue[1].count)
        atomic_fetch_add_explicit(&worker->published_groups, 1, memory_order_relaxed);
    activate(&g->self, g->minimum_vruntime);
    for (group_t* a = g; a != p->root; a = a->parent) {
        rebase(&a->aggregate, a->parent->rebased - a->parent_rebase);
        a->parent_rebase = a->parent->rebased;
        activate(&a->aggregate, a->parent->minimum_vruntime);
        index_child(a);
    }
    kova_queue_transition(hot, KOVA_QUEUE_NONE, KOVA_QUEUE_GROUP);
    if (hot && !hot->ready_since_ns) hot->ready_since_ns = now;
    if (!g->backlog[lane]++) {
        if (lane == CLEAN) g->cleanup = 0;
        if (lane < CLEAN && g->deficit[lane] > 0) g->deficit[lane] = 0;
    }
    if (lane == EDF) {
        deadline_push(q, (deadline_t){item, sl->sched_deadline_ns, ++g->sequence, hot->slot_generation});
    } else {
        /* Keep the candidate linked at the FIFO tail. Invalidating the
         * preference always restores FIFO order without a second enqueue. */
        if (lane == q->lifo_lane) q->lifo = NULL;
        if (sl && !sl->run.pin && lane < CLEAN && executing && executing->group == g &&
            executing->lane == lane && kova_sched_active_worker() == w) {
            q->lifo = item;
            q->lifo_lane = lane;
            q->previous = q->tail[lane];
            q->lifo_start = executing->chain_start;
        }
        append(q, item, lane);
    }
    ++q->count;
    mark(l, lane);
    refresh(g, w->index, false);
    atomic_fetch_add_explicit(&p->pending, 1, memory_order_release);
    keel_lightlock_unlock(&p->gate);
    return true;
failed:
    --g->publishers;
    note_idle(p, g);
    keel_lightlock_unlock(&p->gate);
    return false;
}

/* Compare only siblings at each level. Direct work is the parent's
 * own entity. A child present in both indexes has the same key. */
static group_t* candidate(fair_pool_t* p, size_t dest) {
    group_t* g = p->root;
    for (;;) {
        heap_t* movable = &g->movable.children;
        route_t* pin = g->pins ? g->pins[dest] : NULL;
        node_t* best = movable->count ? movable->items[1] : NULL;
        if (pin && pin->children.count && (!best || less(pin->children.items[1], best)))
            best = pin->children.items[1];
        if (g->parent && !g->blocked && (!best || effective(&g->self) <= best->key) &&
            (g->bits[(MOVABLE+1)*g->stride-1] || has_worker(g, PINNED, dest))) return g;
        if (!best) return NULL;
        g = best->owner;
    }
}

static void restore_skipped(group_t* g, size_t dest) {
    while (g) {
        g->blocked = false;
        refresh(g, dest, false);
        g = g->skipped;
    }
}

static void unpublish_empty(fair_pool_t* p, local_t* l) {
    if (l->native_claims || l->queue[0].count || l->queue[1].count) return;
    atomic_fetch_sub_explicit(&p->worker[l->worker].published_groups, 1, memory_order_relaxed);
}

static ready_task_t* take(ws_worker_t* w, uint64_t now, kova_run_lease_t* out, bool* stolen, bool sample_now) {
    fair_pool_t* p = pool(w);
    if (!p || !atomic_load_explicit(&p->pending, memory_order_acquire)) return NULL;
    if (p->worker[w->index].claim.item) return NULL;
    if (sample_now) now = kova_sched_sample_wall();
    keel_lightlock_lock(&p->gate);
    group_t *skipped = NULL, *g;
    while ((g = candidate(p, w->index))) {
        local_t* l;
        claim_t c = {.group = g};
        if (!select_lane(p, w, &l, now, !out, &c)) {
            index_refill(p, g);
            g->blocked = true;
            g->skipped = skipped;
            skipped = g;
            refresh(g, w->index, false);
            continue;
        }
        queue_t* q = &l->queue[c.pinned];
        ready_task_t* item = c.item;
        keel_sl_task_layout_t* sl = stackless(item);
        kova_task_sched_sidecar_t* hot = sl ? kova_sched_sidecar(sl) : NULL;
        kova_resource_group_t* owner = hot ? hot->group : item->group;
        if ((uintptr_t)owner != g->address || owner->id != g->id || owner->generation != g->generation ||
            (sl && sl->run.pin && sl->run.pin != (uintptr_t)w))
            keel_rt_fatal_trap("invalid fair queue owner");
        worker_t* dest = &p->worker[w->index];
        dest->streak = c.lifo ? dest->streak + 1 : 0;
        c.chain_start = c.lifo ? q->lifo_start : now;
        reserve_entity(&g->self, c.lease.reserved_cpu_ns, g->weight);
        index_refill(p, g);
        for (group_t* a = g; a != p->root; a = a->parent) {
            reserve_entity(&a->aggregate, c.lease.reserved_cpu_ns, a->weight);
            index_child(a);
        }
        /* Transfer the sole queue reference directly to the destination
         * claim. No second publication, credit, or ready timestamp. */
        unsigned lane = c.lane;
        if (lane == EDF) deadline_pop(q);
        else if (c.lifo && q->previous) {
            q->tail[lane] = q->previous;
            link_item(q->previous, NULL);
        } else {
            q->head[lane] = successor(item);
            if (!q->head[lane]) q->tail[lane] = NULL;
        }
        q->lifo = NULL;
        --g->backlog[lane];
        --q->count;
        link_item(item, NULL);
        mark(l, c.lane);
        refresh(g, w->index, true);
        /* Keep the source published through native admission. */
        if (c.native_dispatch) {
            c.source = l;
            ++l->native_claims;
        }
        unpublish_empty(p, l);
        kova_queue_transition(hot, KOVA_QUEUE_GROUP, KOVA_QUEUE_DISPATCH_LEASED);
        if (hot) hot->last_worker = (uint16_t)w->index;
        if (stolen) *stolen = w->index != l->worker;
        atomic_fetch_sub_explicit(&p->pending, 1, memory_order_release);
        p->worker[w->index].claim = c;
        if (out) *out = c.lease;
        restore_skipped(skipped, w->index);
        if (p->registered.first) collect_idle(p, COLLECT_REGISTERED_BUDGET);
        keel_lightlock_unlock(&p->gate);
        return item;
    }
    restore_skipped(skipped, w->index);
    keel_lightlock_unlock(&p->gate);
    return NULL;
}

ready_task_t* kova_fair_take(ws_worker_t* w, uint64_t now, kova_run_lease_t* out) {
    return out ? take(w, now, out, NULL, false) : NULL;
}

ready_task_t* kova_fair_pick(ws_worker_t* w, uint64_t now, bool* stolen) {
    return take(w, now, NULL, stolen, false);
}

ready_task_t* kova_fair_pick_now(ws_worker_t* w, bool* stolen) {
    return take(w, 0, NULL, stolen, true);
}

static void account(fair_pool_t* p, claim_t c, uint64_t actual) {
    keel_lightlock_lock(&p->gate);
    group_t* g = c.group;
    if (c.native_dispatch) {
        local_t* l = c.source;
        --l->native_claims;
        if (actual == UINT64_MAX && c.item) {
            queue_t* q = &l->queue[c.pinned];
            link_item(c.item, q->head[c.lane]);
            if (!q->head[c.lane]) q->tail[c.lane] = c.item;
            q->head[c.lane] = c.item;
            ++q->count;
            ++g->backlog[c.lane];
            ++g->self.runnable;
            for (group_t* a = g; a != p->root; a = a->parent) ++a->aggregate.runnable;
            mark(l, c.lane);
            uint64_t now = kova_sched_sample_wall();
            uint64_t retry = next_grant((kova_resource_group_t*)g->address, c.lane, now);
            /* A parallelism denial has no token refill time. */
            g->native_retry = retry == UINT64_MAX ? now + KOVA_CPU_BASE_NS : retry;
            if (g->native_retry < g->next_refill) g->next_refill = g->native_retry;
            index_refill(p, g);
            atomic_fetch_add_explicit(&p->pending, 1, memory_order_release);
        }
        unpublish_empty(p, l);
    }
    uint64_t cpu = actual == UINT64_MAX ? 0 : actual;
    if (g->backlog[CLEAN] || c.lane == CLEAN) {
        int scale = (int)g->cleanup_bps - (c.lane == CLEAN ? 10000 : 0);
        g->cleanup = charge(g->cleanup, cpu, scale, 4LL * KOVA_CPU_CLEANUP_NS * 10000);
    }
    if (c.lane == EDF)
        g->deadline_credit = charge(g->deadline_credit, c.lease.reserved_cpu_ns, 1, LIMIT);
    g->deadline_credit = charge(g->deadline_credit, cpu, c.lane == EDF ? -1 : 1, LIMIT);
    if (g->deadline_credit > KOVA_CPU_BASE_NS) g->deadline_credit = KOVA_CPU_BASE_NS;
    if (c.lane < CLEAN) {
        int64_t d = charge(g->deficit[c.lane], c.lease.reserved_cpu_ns, 1, LIMIT);
        g->deficit[c.lane] = charge(d, cpu, -1, LIMIT);
    }
    settle_entity(g, false, c.lease.reserved_cpu_ns, actual);
    for (group_t* a = g; a != p->root; a = a->parent)
        settle_entity(a, true, c.lease.reserved_cpu_ns, actual);
    refresh(g, c.source ? c.source->worker : 0, true);
    prune_debts(p, g->parent, PRUNE_DEBT_BUDGET);
    note_idle(p, g);
    while (p->native.count > IDLE_NATIVE_GROUPS) {
        if (!retire_idle(p, p->native.first)) break;
    }
    if (p->registered.first) collect_idle(p, COLLECT_REGISTERED_BUDGET);
    keel_lightlock_unlock(&p->gate);
}

static void release_claim(claim_t* c) {
    keel_sl_task_layout_t* sl = stackless(c->item);
    if (sl) {
        kova_task_sched_sidecar_t* hot = kova_sched_sidecar(sl);
        kova_queue_transition(hot, KOVA_QUEUE_DISPATCH_LEASED, KOVA_QUEUE_NONE);
    }
    c->item = NULL;
}

static void finish(fair_pool_t* p, claim_t c, kova_run_lease_t* lease, uint64_t wall, uint64_t cpu) {
    uint64_t actual = cpu != UINT64_MAX && cpu > lease->start_cpu_ns ? cpu - lease->start_cpu_ns :
                      wall > lease->start_wall_ns ? wall - lease->start_wall_ns : 0;
    if (!c.native_dispatch) kova_fair_settle(NULL, lease, wall, cpu);
    account(p, c, actual);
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
    if (stackless(item)) kova_sched_sidecar(stackless(item))->ready_since_ns = 0;
    release_claim(&p->worker[w->index].claim);
    claim_t* previous = executing;
    executing = &c;
    /* Stackless dispatch meters its own suspend/resume segments. */
    if (c.native_dispatch) {
        c.lease.start_wall_ns = kova_sched_sample_wall();
        c.lease.start_cpu_ns = kova_sched_sample_cpu();
    }
    uint64_t service = 0, reserved = c.lease.reserved_cpu_ns;
    bool ran = kova_sched_dispatch_fair(w->sched, running, item,
                                        c.native_dispatch ? NULL : &c.lease, &service);
    uint64_t cpu = c.native_dispatch && ran ? kova_sched_sample_cpu() : UINT64_MAX;
    executing = previous;
    if (!ran) account(p, c, UINT64_MAX);
    else if (c.native_dispatch) finish(p, c, &c.lease, kova_sched_sample_wall(), cpu);
    else {
        /* Credit was settled by dispatch. Release the original virtual
         * reservation even if a nested operation obtained a smaller grant. */
        c.lease.reserved_cpu_ns = reserved;
        account(p, c, service);
    }
    if (atomic_load(&p->pending)) kova_sched_idle_publish(w->sched, NULL, false);
}

size_t kova_fair_load(ws_worker_t* w) {
    fair_pool_t* p = pool(w);
    return p ? atomic_load_explicit(&p->worker[w->index].published_groups, memory_order_relaxed) : 0;
}

uint64_t kova_fair_next_refill(ws_worker_t* w, uint64_t now) {
    fair_pool_t* p = pool(w);
    uint64_t when = UINT64_MAX;
    if (!p || !atomic_load(&p->pending)) return when;
    keel_lightlock_lock(&p->gate);
    if (p->refills.count) when = p->refills.items[1]->key;
    keel_lightlock_unlock(&p->gate);
    return when < now ? now : when;
}

#ifdef KOVA_RT_TEST_HOOKS
size_t kova_fair_storage(ws_worker_t* w, size_t* locals) {
    fair_pool_t* p = pool(w);
    keel_lightlock_lock(&p->gate);
    *locals = p->local_count;
    size_t groups = p->group_count;
    keel_lightlock_unlock(&p->gate);
    return groups;
}
#endif
