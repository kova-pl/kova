#include "rt_sched_mail.h"
#include "rt_sched_idle.h"
#include "rt_latency.h"

/* Physical worker TLS. kova_sched_active_worker may also identify a
 * compensation carrier, which cannot consume pinned work. */
extern uintptr_t kova_ws_owner(void);

enum { FREE, CLAIMED, CONTENDED };

struct keel_sched_mail {
    _Alignas(64) kova_mail_queue_t queue;
    atomic_uint claim;
    _Atomic size_t depth;
    _Atomic uintptr_t completion_stub;
    kova_timer_hooks_t timers;
    kova_worker_diag_t* latency;
    _Atomic uintptr_t trim_handle;
    _Atomic(fair_pool_t*) fair;
};

bool kova_sched_mail_init(ws_worker_t* worker) {
    worker->mail = keel_task_aligned_alloc(2 * sizeof(*worker->mail));
    if (!worker->mail) return false;
    worker->mail->latency = kova_latency_create((uint16_t)worker->index);
    if (!worker->mail->latency) {
        keel_task_aligned_free(worker->mail);
        worker->mail = NULL;
        return false;
    }
    kova_completion_inbox_t* inbox = &worker->completion_inbox;
    *inbox = (kova_completion_inbox_t){0};
    atomic_init(&worker->mail->completion_stub, 0);
    atomic_init(&worker->mail->trim_handle, 0);
    inbox->consumer_head = inbox->consumer_tail = (uintptr_t)&worker->mail->completion_stub;
    atomic_init(&inbox->incoming, inbox->consumer_head);
    worker->mail->timers = (kova_timer_hooks_t){0};
    for (unsigned i = 0; i < 2; ++i) {
        keel_sched_mail_t* mail = &worker->mail[i];
        kova_mail_queue_init(&mail->queue);
        atomic_init(&mail->claim, FREE);
        atomic_init(&mail->depth, 0);
        atomic_init(&mail->fair, NULL);
        atomic_init(&worker->has_mail[i], false);
        if (!atomic_is_lock_free(&mail->queue.head) || !atomic_is_lock_free(&mail->claim)) {
            kova_sched_mail_destroy(worker);
            return false;
        }
    }
    return true;
}

_Atomic(fair_pool_t*)* kova_fair_cell(ws_worker_t* worker) {
    return &worker->sched->workers[0].mail->fair;
}

void kova_sched_mail_destroy(ws_worker_t* worker) {
    if (worker->mail) {
        kova_fair_destroy(atomic_load(&worker->mail->fair));
        kova_latency_release(worker->mail->latency);
    }
    keel_task_aligned_free(worker->mail);
    worker->mail = NULL;
}

void kova_sched_mail_push(ws_worker_t* worker, unsigned lane, keel_sl_task_layout_t* task) {
    kova_queue_transition(kova_sched_sidecar(task), KOVA_QUEUE_NONE,
                          lane == KEEL_MAIL_PINNED ? KOVA_QUEUE_MAIL_PINNED : KOVA_QUEUE_MAIL_STEALABLE);
    atomic_fetch_add_explicit(&worker->mail[lane].depth, 1, memory_order_relaxed);
    kova_mail_enqueue(&worker->mail[lane].queue, task);
    /* No task access after the release link. Under C11/RC11, fence the
     * enqueue before the hint update and use an acq_rel RMW so delayed older
     * producers cannot break P_new -> C synchronization. */
    atomic_thread_fence(memory_order_seq_cst);
    (void)atomic_exchange_explicit(&worker->has_mail[lane], true, memory_order_acq_rel);
}

static bool try_claim(ws_worker_t* worker, keel_sched_mail_t* mail) {
    unsigned state = FREE;
    if (atomic_compare_exchange_strong_explicit(&mail->claim, &state, CLAIMED,
                                                 memory_order_acquire, memory_order_relaxed))
        return true;
    /* A worker doing its final probe can lose to a consumer about to
     * dispatch a blocking task. Ask that consumer to wake a replacement.
     * If it already released the cursor, send the notification ourselves. */
    if (state == CLAIMED &&
        !atomic_compare_exchange_strong_explicit(&mail->claim, &state, CONTENDED,
                                                  memory_order_release, memory_order_relaxed) &&
        state == FREE)
        kova_sched_idle_publish(worker->sched, worker, false);
    return false;
}

static inline size_t drain(ws_worker_t* worker, unsigned lane, keel_sl_task_layout_t** out,
                           size_t limit, void (*on_empty)(ws_worker_t*, bool)) {
    atomic_bool* hint = &worker->has_mail[lane];
    if (!limit || !atomic_load_explicit(hint, memory_order_acquire)) return 0;
    keel_sched_mail_t* mail = &worker->mail[lane];
    if (lane == KEEL_MAIL_PINNED) {
        if (kova_ws_owner() != (uintptr_t)worker) return 0;
    } else if (!try_claim(worker, mail)) {
        return 0;
    }

    bool restored = false;
    size_t count = 0;
    while (count < limit) {
        uintptr_t link = kova_mail_poll(&mail->queue);
        if (link == KOVA_MAIL_EMPTY) {
            /* Acquire any publication racing the clear, then recheck.
             * A later publisher will set the hint and notify normally. */
            if (on_empty) on_empty(worker, false);
            atomic_exchange_explicit(hint, false, memory_order_acq_rel);
            atomic_thread_fence(memory_order_seq_cst);
            if (on_empty) on_empty(worker, true);
            link = kova_mail_poll(&mail->queue);
            if (link == KOVA_MAIL_EMPTY) break;
            /* A thief may have spent its wake while the hint was clear,
             * bypassing try_claim entirely. Replace it after releasing. */
            restored = true;
            (void)atomic_exchange_explicit(hint, true, memory_order_acq_rel);
        }
        /* A suspended producer can delay this lane. Leave the hint set
         * and let its post-link notification drive the retry. */
        if (link == KOVA_MAIL_GAP) break;
        keel_sl_task_layout_t* task = kova_mail_task(link);
        kova_queue_transition(kova_sched_sidecar(task),
                              lane == KEEL_MAIL_PINNED ? KOVA_QUEUE_MAIL_PINNED : KOVA_QUEUE_MAIL_STEALABLE,
                              KOVA_QUEUE_NONE);
        out[count++] = task;
    }
    if (count) atomic_fetch_sub_explicit(&mail->depth, count, memory_order_relaxed);
    if (lane == KEEL_MAIL_STEALABLE) {
        unsigned state = atomic_exchange_explicit(&mail->claim, FREE, memory_order_acq_rel);
        if ((restored || state == CONTENDED) && atomic_load_explicit(hint, memory_order_acquire))
            kova_sched_idle_publish(worker->sched, worker, false);
    } else if (count) {
        kova_sched_idle_took_pinned(worker);
    }
    return count;
}

size_t kova_sched_mail_drain(ws_worker_t* worker, unsigned lane,
                             keel_sl_task_layout_t** out, size_t limit) {
    return drain(worker, lane, out, limit, NULL);
}

keel_sl_task_layout_t* kova_sched_mail_pop_for_test(ws_worker_t* worker,
                                                   void (*on_empty)(ws_worker_t*, bool)) {
    keel_sl_task_layout_t* task;
    return drain(worker, KEEL_MAIL_STEALABLE, &task, 1, on_empty) ? task : NULL;
}

keel_sl_task_layout_t* kova_sched_mail_try_pop(ws_worker_t* worker, unsigned lane) {
    keel_sl_task_layout_t* task;
    return kova_sched_mail_drain(worker, lane, &task, 1) ? task : NULL;
}

size_t kova_mail_depth(ws_worker_t* worker, unsigned lane) {
    return atomic_load_explicit(&worker->mail[lane].depth, memory_order_relaxed);
}

kova_timer_hooks_t* kova_worker_timer_hooks(ws_worker_t* worker) {
    return &worker->mail->timers;
}

kova_worker_diag_t* kova_worker_latency(ws_worker_t* w) {
    return w && w->mail ? w->mail->latency : NULL;
}

// The attachment pointer can also name a foreign timer provider. Only a
// published stackless handle can pin a slab pool across concurrent detach.
void kova_sl_publish_trim_handle(keel_ws_sched_t* pool, uintptr_t handle) {
    for (size_t i = 0; i < pool->ready.num_workers; ++i)
        atomic_store(&pool->ready.workers[i].mail->trim_handle, handle);
}

extern void* kova_sl_sched_reg_acquire(uintptr_t handle, void** sched);
extern void kova_sl_sched_reg_release(void* slot);

uint64_t kova_sl_worker_idle(ws_worker_t* worker, uint64_t deadline) {
    if (!worker->mail || !atomic_load_explicit(&worker->sched->sl_attached, memory_order_acquire))
        return deadline;
    uintptr_t handle = atomic_load(&worker->mail->trim_handle);
    void* sched;
    void* pin = handle ? kova_sl_sched_reg_acquire(handle, &sched) : NULL;
    if (!pin) return deadline;
    uint64_t retry = kova_sl_slab_idle(sched, keel_monotonic_now_ns());
    kova_sl_sched_reg_release(pin);
    return retry && (!deadline || retry < deadline) ? retry : deadline;
}
