#include "rt_sched_precise.h"

uint64_t kova_precise_delay(uint64_t now, uint64_t next, bool more_due) {
    if (more_due) return 0;
    if (next == UINT64_MAX) return UINT64_MAX;
    return next <= now ? 0 : next - now;
}

#include "rt_sched_mail.h"
#include <stdlib.h>

enum { FREE_SLOT, REMOTE_PENDING, FAR_WHEEL, FAR_RADIX, PRECISE, FIRING, CANCELED, RETIRED };

typedef struct timer_slot {
    kova_tw_entry_t link;
    kova_tw_entry_t* target;
    kova_precise_meta_t meta;
    struct timer_slot* next;
} timer_slot_t;

/* Stable identities: the heap moves pointers to the side table, never the
 * caller's entry or an intrusive link. The gate covers admission and remote
 * requests. Only the physical owner ever edits heap or wheel linkage. */
typedef struct {
    keel_os_mutex_t gate;
    timer_slot_t *slots, *free, *head, *tail;
    uint32_t reserved;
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

static void insert(kova_precise_queue_t* q, timer_slot_t* slot, uint64_t now) {
    (void)now;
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
    for (uint32_t i = 0; i < capacity; ++i) {
        p->slots[i].next = p->free;
        p->free = &p->slots[i];
    }
    w->precise = (kova_precise_queue_t){.items=p->items, .capacity=capacity};
    atomic_init(&w->precise.next_ns, UINT64_MAX);
    if (w->mail) kova_worker_timer_hooks(w)->dispatch_due = dispatch_due;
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
    timer_slot_t* s = p->free;
    if (!s || q->sequence == UINT64_MAX) {
        ++q->rejected;
        keel_os_mutex_unlock(&p->gate);
        return KEEL_IO_LIMIT_EXCEEDED;
    }
    p->free = s->next;
    ++p->reserved;
    s->target = e;
    s->meta = (kova_precise_meta_t){UINT32_MAX, (uint16_t)w->index, REMOTE_PENDING,
                                    0, deadline, ++q->sequence};
    *ticket = (kova_precise_ticket_t){(uint32_t)(s - p->slots), q->sequence};
    e->deadline_ns = deadline;
    atomic_store_explicit(&e->state, KOVA_TW_STATE_ARMED, memory_order_release);
    if (remote) enqueue(p, s);
    else insert(q, s, now);
    publish_min(q);
    keel_os_mutex_unlock(&p->gate);
    if (remote && w->sched) kova_sched_idle_publish(w->sched, w, false);
    return KEEL_IO_OK;
}

bool kova_precise_cancel(ws_worker_t* w, kova_precise_ticket_t ticket) {
    if (!w || !w->precise.items || ticket.slot >= w->precise.capacity) return false;
    timer_pool_t* p = pool_of(&w->precise);
    keel_os_mutex_lock(&p->gate);
    timer_slot_t* s = &p->slots[ticket.slot];
    bool won = s->meta.timer_generation == ticket.generation && s->meta.location &&
               s->meta.location < FIRING && kova_timer_wheel_cancel(s->target);
    if (won) {
        if (s->meta.location != REMOTE_PENDING) enqueue(p, s);
        publish_min(&w->precise);
    }
    keel_os_mutex_unlock(&p->gate);
    if (won && w->sched) kova_sched_idle_publish(w->sched, w, false);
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
        if (s) {
            p->head = s->next;
            if (!p->head) p->tail = NULL;
            if (atomic_load(&s->target->state) == KOVA_TW_STATE_ARMED) {
                insert(q, s, now);
                continue;
            }
        } else {
            if (!q->count || q->items[0].deadline_ns > now) break;
            s = slot_of(q->items[0]);
        }
        if (s->meta.location == PRECISE) remove_slot(q, s);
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
        s->next = p->free;
        p->free = s;
        --p->reserved;
    }
    bool more = p->head || (q->count && q->items[0].deadline_ns <= now);
    keel_os_mutex_unlock(&p->gate);
    return more;
}
