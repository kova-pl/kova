#include "rt_sched_precise.h"
#include "rt_sched_mail.h"
#include <stdlib.h>

uint64_t kova_precise_delay(uint64_t now, uint64_t next, bool more_due) {
    if (more_due) return 0;
    if (next == UINT64_MAX) return UINT64_MAX;
    return next <= now ? 0 : next - now;
}

enum { PROMOTION_RELEASED = 1, CANCEL_QUEUED = 2 };
enum { FREE_SLOT, REMOTE_PENDING, FAR_WHEEL, FAR_RADIX, PRECISE, FIRING, CANCELED, RETIRED };

typedef struct timer_slot {
    kova_tw_entry_t link;
    kova_tw_entry_t* target;
    ws_worker_t* owner;
    uint64_t promotion_generation;
    kova_precise_meta_t meta;
    struct timer_slot* next;
} timer_slot_t;

/* Stable identities: the heap moves pointers to the side table, never the
 * caller's entry or an intrusive link. The gate covers admission and remote
 * requests. Only the physical owner ever edits heap or wheel linkage. */
typedef struct {
    keel_os_mutex_t gate;
    timer_slot_t *slots, *free_head, *head, *tail;
    uint32_t reserved, next_unused;
    bool prefer_pending, closed;
    uint64_t (*clock)(void);
    kova_precise_item_t items[];
} timer_pool_t;

static timer_pool_t* pool_of(kova_precise_queue_t* q) {
    return (timer_pool_t*)((char*)q->items - offsetof(timer_pool_t, items));
}

static timer_slot_t* slot_of(kova_precise_item_t item) {
    return (timer_slot_t*)item.entry;
}

static bool earlier(kova_precise_item_t a, kova_precise_item_t b) {
    return a.deadline_ns < b.deadline_ns ||
           (a.deadline_ns == b.deadline_ns && a.sequence < b.sequence);
}

static void place(kova_precise_queue_t* q, uint32_t index, kova_precise_item_t item) {
    q->items[index] = item;
    slot_of(item)->meta.heap_index = index;
}

static void sift(kova_precise_queue_t* q, uint32_t i, kova_precise_item_t item) {
    while (i && earlier(item, q->items[(i - 1) / 4])) {
        place(q, i, q->items[(i - 1) / 4]);
        i = (i - 1) / 4;
    }
    for (uint64_t child = 4ull * i + 1; child < q->count; child = 4ull * i + 1) {
        uint32_t best = (uint32_t)child;
        for (uint64_t j = child + 1; j < child + 4 && j < q->count; ++j)
            if (earlier(q->items[j], q->items[best])) best = (uint32_t)j;
        if (!earlier(q->items[best], item)) break;
        place(q, i, q->items[best]);
        i = best;
    }
    place(q, i, item);
}

static void insert_near(kova_precise_queue_t* q, timer_slot_t* slot) {
    slot->meta.location = PRECISE;
    uint32_t index = q->count++;
    sift(q, index, (kova_precise_item_t){slot->meta.raw_deadline_ns,
                                        slot->meta.timer_generation, &slot->link});
}

static void remove_slot(kova_precise_queue_t* q, timer_slot_t* slot) {
    uint32_t i = slot->meta.heap_index;
    if (i != --q->count) sift(q, i, q->items[q->count]);
}

static void publish_min(kova_precise_queue_t* q) {
    uint64_t next = q->count ? q->items[0].deadline_ns : UINT64_MAX;
    // A pending owner operation must survive idle recheck (zero means absent).
    if (pool_of(q)->head || !next) next = 1;
    atomic_store_explicit(&q->next_ns, next, memory_order_release);
}

static void enqueue(timer_pool_t* p, timer_slot_t* s) {
    s->next = NULL;
    if (p->tail) p->tail->next = s;
    else p->head = s;
    p->tail = s;
}

/* A separate wheel registration keeps the raw deadline and terminal
 * CAS on the target intact. Wheel dispatch owns only the promotion. */
static void promotion_reclaim(kova_tw_entry_t*, void*);

static void insert(ws_worker_t* w, timer_slot_t* s, uint64_t now) {
    uint64_t d = s->meta.raw_deadline_ns;
    uint64_t key = d > KOVA_PRECISE_HORIZON_NS ? d - KOVA_PRECISE_HORIZON_NS : 0;
    key -= key % KOVA_TW_TICK_NS;
    if (key <= now || !w->timer_wheel || !w->timer_wheel->initialized) {
        insert_near(&w->precise, s);
        return;
    }
    s->owner = w;
    s->promotion_generation = s->meta.timer_generation;
    s->link = (kova_tw_entry_t){.on_reclaim = promotion_reclaim, .arg = s};
    kova_timer_wheel_insert_owner(w->timer_wheel, &s->link, key, now);
    s->meta.location = s->link.in_overflow ? FAR_RADIX : FAR_WHEEL;
}

static bool promote(ws_worker_t* w, kova_tw_entry_t* link) {
    if (link->on_reclaim != promotion_reclaim) return false;
    timer_slot_t* s = link->arg;
    kova_precise_queue_t* q = &w->precise;
    timer_pool_t* p = pool_of(q);
    uint64_t now = p->clock();
    bool late = false;
    keel_os_mutex_lock(&p->gate);
    s->meta.flags |= PROMOTION_RELEASED;
    if (s->promotion_generation == s->meta.timer_generation &&
        atomic_load(&s->target->state) == KOVA_TW_STATE_ARMED) {
        insert_near(q, s);
        ++q->promoted;
        late = now >= s->meta.raw_deadline_ns;
        if (late) ++q->late_promotions;
        publish_min(q);
    }
    // A canceled target already has an owner removal request.
    keel_os_mutex_unlock(&p->gate);
    if (late) (void)kova_precise_service(w, now);
    return true;
}

static void promotion_reclaim(kova_tw_entry_t* link, void* arg) {
    timer_slot_t* s = arg;
    ws_worker_t* w = s->owner;
    if (atomic_load(&link->state) == KOVA_TW_STATE_FIRED) {
        // Standalone wheel without physical worker TLS.
        (void)promote(w, link);
    } else {
        // Shutdown drain owns the detached link.
        timer_pool_t* p = pool_of(&w->precise);
        s->meta.flags |= PROMOTION_RELEASED;
        kova_precise_cancel(w, (kova_precise_ticket_t){(uint32_t)(s - p->slots),
                                                      s->promotion_generation});
        (void)kova_precise_service(w, p->clock());
    }
}

/* Owner-only counterpart of tw_slot_push. Invalidate the lazy wheel
 * minimum and request a refresh on the next tick. Never raise its hint
 * across a concurrent legacy remote insertion. */
static void unlink_far(kova_timer_wheel_t* tw, kova_tw_entry_t* e) {
    if (e->in_overflow) {
        if (kova_timer_remove(&tw->overflow, &e->overflow_node)) --tw->overflow_count;
        e->in_overflow = 0;
    } else if (e->in_wheel) {
        unsigned i = e->slot, word = i / 64;
        uint64_t bit = UINT64_C(1) << (i % 64);
        kova_tw_slot_t* slot = &tw->slots[i];
        if (e->prev) e->prev->next = e->next;
        else slot->head = e->next;
        if (e->next) e->next->prev = e->prev;
        else slot->tail = e->prev;
        e->in_wheel = 0;
        --tw->count;
        if (slot->head) tw->slot_dirty[word] |= bit;
        else {
            slot->min_ns = UINT64_MAX;
            tw->occupied[word] &= ~bit;
            tw->slot_dirty[word] &= ~bit;
        }
        tw->wheel_min_dirty = true;
    } else return; // Already detached by wheel dispatch or shutdown.
    atomic_store(&tw->next_deadline_ns, 0);
}

#ifdef KOVA_RT_TEST_HOOKS
uint32_t kova_precise_next_unused(ws_worker_t* w) {
    return pool_of(&w->precise)->next_unused;
}

void kova_precise_set_clock(ws_worker_t* w, uint64_t (*clock)(void)) {
    pool_of(&w->precise)->clock = clock;
}
#endif

static void dispatch_due(ws_worker_t* w, uint64_t now) {
    if (atomic_load_explicit(&w->precise.next_ns, memory_order_acquire) <= now)
        (void)kova_precise_service(w, now);
}

bool kova_precise_init(ws_worker_t* w, uint32_t capacity) {
    if (!w || w->index > UINT16_MAX || w->precise.items) return false;
    if (!capacity) capacity = KOVA_PRECISE_DEFAULT_CAPACITY;
    timer_pool_t* p = calloc(1, sizeof(*p) + capacity * sizeof(*p->items));
    if (!p) return false;
    p->slots = calloc(capacity, sizeof(*p->slots));
    if (!p->slots || !keel_os_mutex_init(&p->gate)) {
        free(p->slots);
        free(p);
        return false;
    }
    p->clock = keel_monotonic_now_ns;
    w->precise = (kova_precise_queue_t){.items=p->items, .capacity=capacity};
    atomic_init(&w->precise.next_ns, UINT64_MAX);
    if (w->mail) *kova_worker_timer_hooks(w) = (kova_timer_hooks_t){promote, dispatch_due};
    return true;
}

bool kova_precise_destroy(ws_worker_t* w) {
    if (!w || !w->precise.items) return false;
    timer_pool_t* p = pool_of(&w->precise);
    if (p->reserved) return false;
    if (w->mail) *kova_worker_timer_hooks(w) = (kova_timer_hooks_t){0};
    keel_os_mutex_destroy(&p->gate);
    free(p->slots);
    free(p);
    w->precise.items = NULL;
    return true;
}

keel_io_err_t kova_precise_arm(ws_worker_t* w, kova_tw_entry_t* e, uint64_t deadline,
                               uint64_t now, bool remote, kova_precise_ticket_t* ticket) {
    if (!w || !w->precise.items || !e || !ticket || deadline == UINT64_MAX ||
        kova_pal_timer_capability() != KOVA_NANOSECOND_WAIT) return KEEL_IO_OTHER;
    kova_precise_queue_t* q = &w->precise;
    timer_pool_t* p = pool_of(q);
    keel_os_mutex_lock(&p->gate);
    timer_slot_t* s = p->free_head;
    if (p->closed || (!s && p->next_unused == q->capacity) || q->sequence == UINT64_MAX) {
        ++q->rejected;
        keel_os_mutex_unlock(&p->gate);
        return KEEL_IO_LIMIT_EXCEEDED;
    }
    // Touch fresh backing only after admission, preferring recycled slots.
    if (s) p->free_head = s->next;
    else s = &p->slots[p->next_unused++];
    ++p->reserved;
    s->target = e;
    s->meta = (kova_precise_meta_t){UINT32_MAX, (uint16_t)w->index, REMOTE_PENDING,
                                    0, deadline, ++q->sequence};
    *ticket = (kova_precise_ticket_t){(uint32_t)(s - p->slots), q->sequence};
    e->deadline_ns = deadline;
    atomic_store_explicit(&e->state, KOVA_TW_STATE_ARMED, memory_order_release);
    if (remote) enqueue(p, s);
    else insert(w, s, now);
    publish_min(q);
    keel_os_mutex_unlock(&p->gate);
    if (remote && w->sched) kova_sched_idle_publish(w->sched, w, true);
    return KEEL_IO_OK;
}

bool kova_precise_cancel(ws_worker_t* w, kova_precise_ticket_t ticket) {
    if (!w || !w->precise.items || ticket.slot >= w->precise.capacity) return false;
    timer_pool_t* p = pool_of(&w->precise);
    keel_os_mutex_lock(&p->gate);
    timer_slot_t* s = &p->slots[ticket.slot];
    bool won = ticket.slot < p->next_unused &&
               s->meta.timer_generation == ticket.generation && s->meta.location &&
               s->meta.location < FIRING && kova_timer_wheel_cancel(s->target);
    if (won) {
        if (s->meta.location != REMOTE_PENDING) {
            s->meta.flags |= CANCEL_QUEUED;
            enqueue(p, s);
        }
        publish_min(&w->precise);
    }
    keel_os_mutex_unlock(&p->gate);
    if (won && w->sched) kova_sched_idle_publish(w->sched, w, true);
    return won;
}

bool kova_precise_service(ws_worker_t* w, uint64_t now) {
    kova_precise_queue_t* q = &w->precise;
    timer_pool_t* p = pool_of(q);
    timer_slot_t* batch[32];
    unsigned count = 0;
    uint64_t start = keel_monotonic_now_ns();
    keel_os_mutex_lock(&p->gate);
    for (unsigned n = 0; n < 32; ++n) {
        if (n && keel_monotonic_now_ns() - start >= 10000) break;
        timer_slot_t* s = p->head;
        // A detached proxy still belongs to the wheel, even on reentry.
        if (s && (s->meta.location == FAR_WHEEL || s->meta.location == FAR_RADIX) &&
            !s->link.in_wheel && !s->link.in_overflow &&
            !(s->meta.flags & PROMOTION_RELEASED)) s = NULL;

        // Carry the preference across turns even if the time budget only
        // admits a single operation. Neither source can displace the other.
        bool due = q->count && q->items[0].deadline_ns <= now;
        if (due && (!s || !p->prefer_pending)) {
            p->prefer_pending = true;
            s = slot_of(q->items[0]);
            if (s->meta.flags & CANCEL_QUEUED) {
                // Cancel already queued this slot under the same gate.
                // Drop only heap ownership; its queue node owns reclaim.
                remove_slot(q, s);
                s->meta.location = REMOTE_PENDING;
                continue;
            }
        } else {
            if (!s) break;
            p->prefer_pending = false;
            p->head = s->next;
            if (!p->head) p->tail = NULL;
            if (atomic_load(&s->target->state) == KOVA_TW_STATE_ARMED) {
                insert(w, s, now);
                continue;
            }
        }
        if (s->meta.location == PRECISE) remove_slot(q, s);
        else if (s->meta.location == FAR_WHEEL || s->meta.location == FAR_RADIX)
            unlink_far(w->timer_wheel, &s->link);
        uint32_t armed = KOVA_TW_STATE_ARMED;
        s->meta.location = atomic_compare_exchange_strong(&s->target->state, &armed,
                                  KOVA_TW_STATE_FIRED) ? FIRING : CANCELED;
        batch[count++] = s;
    }
    publish_min(q);
    keel_os_mutex_unlock(&p->gate);
    for (unsigned i = 0; i < count; ++i) {
        timer_slot_t* s = batch[i];
        kova_tw_entry_t* e = s->target;
        if (s->meta.location == FIRING && e->on_fire) e->on_fire(e, e->arg);
        if (e->on_reclaim) e->on_reclaim(e, e->arg);
    }
    keel_os_mutex_lock(&p->gate);
    for (unsigned i = 0; i < count; ++i) {
        timer_slot_t* s = batch[i];
        s->meta.location = RETIRED;
        s->next = p->free_head;
        p->free_head = s;
        --p->reserved;
    }
    bool more = p->head || (q->count && q->items[0].deadline_ns <= now);
    keel_os_mutex_unlock(&p->gate);
    return more;
}

// After worker join, cancel every live generation before running callbacks.
// Keep the wheel and idle notification storage alive until all links retire.
void kova_precise_shutdown(ws_worker_t* w) {
    timer_pool_t* p = pool_of(&w->precise);
    keel_os_mutex_lock(&p->gate);
    p->closed = true;
    for (uint32_t i = 0; i < p->next_unused && p->reserved; ++i) {
        timer_slot_t* s = &p->slots[i];
        if (s->meta.location < REMOTE_PENDING || s->meta.location >= FIRING) continue;
        kova_timer_wheel_cancel(s->target);
        if (s->meta.location != REMOTE_PENDING && !(s->meta.flags & CANCEL_QUEUED)) {
            s->meta.flags |= CANCEL_QUEUED;
            enqueue(p, s);
        }
    }
    keel_os_mutex_unlock(&p->gate);
    while (kova_precise_service(w, 0)) {}
}
