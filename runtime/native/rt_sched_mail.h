#pragma once

#include "rt_sched_internal.h"

#ifdef KOVA_TSAN_GENERATED_MAIL
#include <sanitizer/tsan_interface.h>
#endif

/* Links are addresses of mail_next, so the permanent stub needs only a
 * single word. A queue cannot move after initialization. */
typedef struct {
    _Atomic uintptr_t head;
    uintptr_t tail;
    _Atomic uintptr_t stub;
} kova_mail_queue_t;

static inline void kova_mail_queue_init(kova_mail_queue_t* queue) {
    atomic_init(&queue->stub, 0);
    queue->tail = (uintptr_t)&queue->stub;
    atomic_init(&queue->head, queue->tail);
}

static inline uintptr_t kova_mail_exchange(kova_mail_queue_t* queue, uintptr_t link) {
    atomic_store_explicit((_Atomic uintptr_t*)link, 0, memory_order_relaxed);
    return atomic_exchange_explicit(&queue->head, link, memory_order_acq_rel);
}

static inline void kova_mail_link(uintptr_t prev, uintptr_t link) {
    // The matching acquire of *prev is inside generated rt.sched.mail.
    // Identify that handoff by its unique in-flight node, not the lane.
#ifdef KOVA_TSAN_GENERATED_MAIL
    __tsan_release((void*)link);
#endif
    atomic_store_explicit((_Atomic uintptr_t*)prev, link, memory_order_release);
}

static inline void kova_mail_enqueue(kova_mail_queue_t* queue, keel_sl_task_layout_t* task) {
    uintptr_t link = (uintptr_t)&task->mail_next;
    uintptr_t prev = kova_mail_exchange(queue, link);
    kova_mail_link(prev, link);
}

/* rt.sched.mail returns an aligned link or one of these two sentinels. */
enum { KOVA_MAIL_EMPTY = 0, KOVA_MAIL_GAP = 1 };
uintptr_t kova_mail_consume(_Atomic uintptr_t* head, uintptr_t* tail, _Atomic uintptr_t* stub);

static inline uintptr_t kova_mail_poll(kova_mail_queue_t* queue) {
    return kova_mail_consume(&queue->head, &queue->tail, &queue->stub);
}

static inline keel_sl_task_layout_t* kova_mail_task(uintptr_t link) {
#ifdef KOVA_TSAN_GENERATED_MAIL
    __tsan_acquire((void*)link);
#endif
    return (keel_sl_task_layout_t*)(link - offsetof(keel_sl_task_layout_t, mail_next));
}

/* At most limit detached tasks. No consumer claim survives the call. */
size_t kova_sched_mail_drain(ws_worker_t* worker, unsigned lane,
                             keel_sl_task_layout_t** out, size_t limit);

/* Pause a single stealable pop immediately before and after clearing its hint. */
keel_sl_task_layout_t* kova_sched_mail_pop_for_test(ws_worker_t* worker,
                                                   void (*on_empty)(ws_worker_t*, bool cleared));

/* Physical owner only. Bits 0..2 denote injection, stealable and pinned.
 * Retry a missed claim with its bit removed, without aging twice. */
unsigned kova_ingress_select(ws_worker_t*, unsigned mask, bool native, bool age,
                             bool due, uint64_t now);
void kova_ingress_served(ws_worker_t*, unsigned source, uint64_t now);

/* Mail storage and the arbiter have the same lifetime as the worker pool.
 * A physical spare never owns the logical worker's arbiter. */
typedef struct fair_pool fair_pool_t;
_Atomic(fair_pool_t*)* kova_fair_cell(ws_worker_t*);
void kova_fair_destroy(fair_pool_t*);
ready_task_t* kova_fair_pick(ws_worker_t*, uint64_t now, bool* stolen);
bool kova_sched_dispatch_fair(ready_sched_t*, keel_sched_obs_worker_t*, ready_task_t*,
                              kova_run_lease_t*, uint64_t* service);
const kova_run_lease_t* kova_sched_stackless_lease(void);
void kova_fair_dispatch(ws_worker_t*, keel_sched_obs_worker_t*, ready_task_t*);
void kova_fair_finish(ws_worker_t*, kova_run_lease_t*, uint64_t wall, uint64_t cpu);
size_t kova_fair_load(ws_worker_t*);

/* Set only after S3 binds the live platform slot. Short legacy layouts
 * never access the platform extension. */
enum { KOVA_SCHED_SIDECAR = 0x80 };
kova_task_sched_sidecar_t* kova_sched_sidecar(keel_sl_task_layout_t*);
void kova_queue_transition(kova_task_sched_sidecar_t*, unsigned from, unsigned to);
void kova_fair_handoff(ws_worker_t*, ready_task_t*);

static inline uint64_t kova_lifo_budget(unsigned streak, uint64_t start, uint64_t now) {
    return streak < 3 && now - start < 20000 ? 20000 - (now - start) : 0;
}

/* A reservation follows the sole owner of an unpublished continuation. */
bool kova_sched_edf_admit(ws_worker_t*, keel_sl_task_layout_t*);
bool kova_sched_edf_cancel(ready_sched_t*, keel_sl_task_layout_t*);

enum { COMPLETION_DRAIN_MAX = 32, COMPLETION_DRAIN_NS = 15000 };
size_t kova_mail_depth(ws_worker_t*, unsigned);
bool kova_completion_route(ready_sched_t*, keel_sl_task_layout_t*);
size_t kova_completion_drain(ws_worker_t*);

/* S7 installs these on the owner before inserting a far timer. Returning
 * true transfers both firing and reclamation to the precise timer owner. */
typedef struct {
    bool (*promote)(ws_worker_t*, kova_tw_entry_t*);
    void (*dispatch_due)(ws_worker_t*, uint64_t);
} kova_timer_hooks_t;
kova_timer_hooks_t* kova_worker_timer_hooks(ws_worker_t*);
uint64_t kova_worker_deadline(ws_worker_t*, uint64_t now, uint64_t deadline);
