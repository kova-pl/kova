#include "rt_sched_mail.h"
#include "rt_sched_sysmon.h"
#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
#endif

static inline void kova_inbox_inc_u64(uint64_t* p) {
#if defined(_MSC_VER) && !defined(__clang__)
    _InterlockedIncrement64((volatile long long*)p);
#else
    __atomic_fetch_add(p, 1, __ATOMIC_RELAXED);
#endif
}

/* Publishers only set READY. CLAIMED protects the single consumer cursor,
 * including when a thief assists a worker blocked inside user code. */
enum { READY = 1, CLAIMED = 2 };

static size_t load(ws_worker_t* w) {
    return atomic_load_explicit(&w->completion_inbox.depth, memory_order_relaxed) +
           kova_fair_load(w) + kova_sched_deque_depth((uintptr_t)&w->deque) +
           kova_mail_depth(w, KEEL_MAIL_PINNED) + kova_mail_depth(w, KEEL_MAIL_STEALABLE);
}

static bool eligible(ready_sched_t* s, size_t i, size_t n) {
    return i < n && s->workers[i].sched == s && s->workers[i].index == i &&
           s->workers[i].mail && s->workers[i].idle;
}

static ws_worker_t* target(ready_sched_t* s, keel_sl_task_layout_t* task,
                           kova_task_sched_sidecar_t* hot) {
    size_t n = s->num_workers;
    if (hot && hot->group->worker_count && n > hot->group->worker_count)
        n = hot->group->worker_count;
    if (!n) return NULL;
    if (task->run.pin) {
        /* Spares are separate physical owners. The caller routes their
         * pins to the existing physical mailbox. */
        for (size_t i = 0; i < n; ++i)
            if ((uintptr_t)&s->workers[i] == task->run.pin && eligible(s, i, n))
                return &s->workers[i];
        return NULL;
    }
    size_t first = atomic_fetch_add_explicit(&s->inject_cursor, 1, memory_order_relaxed) % n;
    size_t second = (first+1) % n;
    size_t preferred = hot ? hot->last_worker : n;
    if (!eligible(s, preferred, n) && hot) preferred = hot->home_worker;
    if (first == preferred) first = n > 2 ? (second + 1) % n : second;
    if (second == preferred) second = n > 2 ? (first + 2) % n : first;
    size_t alt = first;
    if (!eligible(s, first, n) || (eligible(s, second, n) &&
        load(&s->workers[second]) < load(&s->workers[first]))) alt = second;
    if (!eligible(s, preferred, n)) preferred = alt;
    if (!eligible(s, preferred, n)) return NULL;
    bool spill = false;
    if (alt != preferred && eligible(s, alt, n)) {
        size_t depth = load(&s->workers[preferred]);
        if (depth >= 64 && load(&s->workers[alt]) + 16 < depth) {
            preferred = alt;
            spill = true;
        }
    }
    if (s->policy) {
        keel_sched_submit_view_t view = {
            .worker_count = (uint32_t)s->num_workers, .default_target = (uint32_t)preferred,
            .sched_deadline_ns = task->sched_deadline_ns, .sched_priority = task->sched_priority,
            .sched_flags = task->sched_flags
        };
        size_t directed = kova_sched_policy_choose_target(s, &view);
        if (eligible(s, directed, n)) preferred = directed;
    }
    ws_worker_t* w = &s->workers[preferred];
    if (spill && preferred == alt)
        kova_inbox_inc_u64(&w->completion_inbox.spill_count);
    return w;
}

/* Caller transfers an existing SCHEDULED reference. After the release
 * link the consumer can dispatch and retire the task immediately. */
bool kova_completion_route(ready_sched_t* s, keel_sl_task_layout_t* task) {
    if (!s || !task || !s->workers || atomic_load_explicit(&s->stopped, memory_order_acquire))
        return false;
    kova_task_sched_sidecar_t* hot = kova_sched_sidecar(task);
    if (hot && (!hot->group || hot->group->lifecycle == KOVA_GROUP_RETIRED)) return false;
    ws_worker_t* w = target(s, task, hot);
    if (!w || atomic_load_explicit(&s->stopped, memory_order_acquire)) return false;
    bool pinned = task->run.pin != 0;
    kova_queue_transition(hot, KOVA_QUEUE_NONE, KOVA_QUEUE_COMPLETION_INBOX);
    if (hot && !hot->ready_since_ns) hot->ready_since_ns = keel_monotonic_now_ns();
    kova_completion_inbox_t* q = &w->completion_inbox;
    atomic_fetch_add_explicit(&q->depth, 1, memory_order_relaxed);
    kova_inbox_inc_u64(&q->published);
    uintptr_t link = (uintptr_t)&task->mail_next;
    atomic_store_explicit(&task->mail_next, 0, memory_order_relaxed);
    uintptr_t prev = atomic_exchange_explicit(&q->incoming, link, memory_order_acq_rel);
    kova_mail_link(prev, link);
    atomic_fetch_or_explicit(&q->pending, READY, memory_order_release);
    kova_sched_idle_publish(s, w, pinned);
    return true;
}

size_t kova_completion_drain(ws_worker_t* w) {
    kova_completion_inbox_t* q = &w->completion_inbox;
    if (atomic_load_explicit(&q->pending, memory_order_acquire) != READY) return 0;
    uint32_t expected = READY;
    if (!atomic_compare_exchange_strong_explicit(&q->pending, &expected, CLAIMED,
                                                  memory_order_acq_rel, memory_order_relaxed))
        return 0;
    bool gap = false;
    uint64_t start = keel_monotonic_now_ns();
    size_t n = 0;
    bool notified = false;
    do {
        uintptr_t link = kova_mail_consume(&q->incoming, &q->consumer_head,
                                           (_Atomic uintptr_t*)q->consumer_tail);
        if (link == KOVA_MAIL_GAP || link == KOVA_MAIL_EMPTY) {
            /* A producer paused before its link will signal after resuming. */
            gap = true;
            break;
        }
        uint32_t depth = atomic_fetch_sub_explicit(&q->depth, 1, memory_order_relaxed);
        if (depth > q->max_depth) q->max_depth = depth;
        ++q->consumed;
        ++n;
        keel_sl_task_layout_t* task = kova_mail_task(link);
        kova_task_sched_sidecar_t* hot = kova_sched_sidecar(task);
        kova_queue_transition(hot, KOVA_QUEUE_COMPLETION_INBOX, KOVA_QUEUE_NONE);
        if (hot) {
            bool movable = !task->run.pin;
            if (!kova_fair_ingest(w, sl_item(task), start)) {
                /* Allocation pressure must not turn managed work into
                 * an unmetered callback. Retain the admitted reference. */
                if (!kova_completion_route(w->sched, task))
                    keel_rt_fatal_trap("no eligible worker for admitted completion");
                break; /* The reroute may have selected another inbox. */
            }
            if (!movable) kova_sched_idle_publish(w->sched, w, true);
            if (movable && !notified && w->sched->num_workers > 1) {
                kova_sched_idle_publish(w->sched, NULL, false);
                notified = true;
            }
        } else {
            unsigned lane = task->run.pin ? KEEL_MAIL_PINNED : KEEL_MAIL_STEALABLE;
            if (lane == KEEL_MAIL_PINNED || !kova_sched_edf_enqueue(w, task))
                kova_sched_mail_push(w, lane, task);
            kova_sched_idle_publish(w->sched, w, lane == KEEL_MAIL_PINNED);
        }
    } while (n < COMPLETION_DRAIN_MAX && keel_monotonic_now_ns() - start < COMPLETION_DRAIN_NS);
    if (!gap && atomic_load_explicit(&q->depth, memory_order_acquire))
        atomic_fetch_or_explicit(&q->pending, READY, memory_order_relaxed);
    /* Replace a notification spent by a peer while we held the cursor. */
    if (atomic_fetch_and_explicit(&q->pending, ~CLAIMED, memory_order_acq_rel) & READY)
        kova_sched_idle_publish(w->sched, NULL, false);
    return n;
}
