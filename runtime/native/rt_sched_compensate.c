#include "rt_sched_sysmon.h"
#include "rt_sched_credit.h"

#include <string.h>

KEEL_THREAD_LOCAL kova_spare_t* kova_running_spare;

/* Only the winner of a top CAS, mailbox claim or slot exchange may inspect
 * the payload. The blocked worker remains the sole owner of bottom. */
static ready_task_t* claim(ws_worker_t* victim) {
    ready_sched_t* sched = victim->sched;
    ready_task_t* task = kova_sched_ready_pop(&sched->cleanup, true);
    if (!task && sched->edf) {
        keel_sl_task_layout_t* sl = kova_sched_edf_try_take(victim);
        if (sl) task = sl_item(sl);
    }
    if (!task) task = (ready_task_t*)kova_sched_deque_steal(&victim->deque);
    if (!task) {
        keel_sl_task_layout_t* sl = kova_sched_mail_try_pop(victim, KEEL_MAIL_STEALABLE);
        if (sl) task = sl_item(sl);
    }
    if (!task) task = atomic_exchange_explicit(&victim->run_next, NULL, memory_order_acq_rel);
    if (!task) task = kova_sched_ready_pop(&sched->injection, true);
    if (!task) return NULL;
    if ((uintptr_t)task & SL_TAG) {
        keel_sl_task_layout_t* sl = (void*)((uintptr_t)task & ~SL_TAG);
        if (sl->run.pin) {
            ws_worker_t* owner = (void*)(uintptr_t)sl->run.pin;
            kova_sched_mail_push(owner, KEEL_MAIL_PINNED, sl);
            kova_sched_idle_publish(sched, owner, true);
            return NULL;
        }
        kova_record_sl_steal();
    } else if (task->owner_only) {
        kova_sched_ready_push(task->admission_lane ? &sched->cleanup : &sched->injection, task, false);
        kova_sched_publish_work_fast(sched, true);
        return NULL;
    }
    atomic_fetch_add_explicit(&sched->admission.steal_count, 1, memory_order_relaxed);
    return task;
}

/* A batch is a bounded preference for the same victim, never a reservation.
 * Revalidate eligibility before every claim. */
static ready_task_t* steal_eligible(kova_spare_t* spare, uint32_t* remaining) {
    keel_sched_sysmon_t* m = spare->monitor;
    ready_sched_t* sched = m->sched;
    for (size_t i = 0; i < sched->num_workers; ++i) {
        size_t index = spare->cursor;
        spare->cursor = (index + 1) % sched->num_workers;
        kova_carrier_progress_t* p = &m->carriers[index];
        uint64_t gen = atomic_load_explicit(&p->eligible, memory_order_acquire);
        if (!gen || gen != atomic_load_explicit(&p->generation, memory_order_acquire)) {
            *remaining = 0;
            continue;
        }
        ws_worker_t* victim = &sched->workers[index];
        if (!*remaining && sched->policy && sched->policy->batch_limit) {
            uint32_t depth = kova_sched_deque_depth((uintptr_t)&victim->deque);
            if (depth) {
                keel_sched_batch_view_t view = {
                    .worker_count = (uint32_t)sched->num_workers, .worker = (uint32_t)index,
                    .available = depth, .default_limit = 8,
                };
                *remaining = kova_sched_policy_batch(sched, &view);
            }
        }
        ready_task_t* task = claim(victim);
        if (task) {
            if (*remaining && --*remaining) spare->cursor = index;
            return task;
        }
        *remaining = 0;
    }
    return NULL;
}

static ready_task_t* evacuate(kova_spare_t* spare, uint32_t* remaining, unsigned* streak) {
    /* A self-yielding pin must periodically give the victim a turn. Leave
     * pinned mail on this carrier, even when the steal probe succeeds. */
    bool probe_first = *streak == 8;
    if (probe_first) {
        *streak = 0;
        ready_task_t* task = steal_eligible(spare, remaining);
        if (task) return task;
    }
    keel_sl_task_layout_t* pinned = kova_sched_mail_try_pop(spare->physical, KEEL_MAIL_PINNED);
    if (pinned) {
        ++*streak;
        return sl_item(pinned);
    }
    *streak = 0;
    return probe_first ? NULL : steal_eligible(spare, remaining);
}

void kova_sched_compensate(void* arg) {
    kova_spare_t* spare = arg;
    keel_sched_sysmon_t* m = spare->monitor;
    ws_worker_t physical;
    memset(&physical, 0, sizeof(physical));
    physical.sched = m->sched;
    physical.index = spare->cursor;
    if (!kova_sched_mail_init(&physical)) goto done;
    if (!kova_sched_idle_init(&physical)) goto destroy_mail;
    spare->physical = &physical;
    kova_running_spare = spare;
    keel_heartbeat_attach();
    uint64_t quiet = 0;
    uint32_t remaining = 0;
    unsigned streak = 0;
    while (!atomic_load(&m->stopping)) {
        ready_task_t* task = evacuate(spare, &remaining, &streak);
        if (task) {
            kova_sched_sysmon_progress(&physical, true);
            if ((uintptr_t)task & SL_TAG) {
                keel_sl_task_layout_t* sl = (void*)((uintptr_t)task & ~SL_TAG);
                /* A repeated pin request can overwrite run.pin with zero
                 * while polling. Remember the incoming reference. */
                spare->dispatch_pinned = sl->run.pin == (uintptr_t)&physical;
                spare->dispatch_envelope = (void*)(uintptr_t)sl->envelope;
            }
            /* A steal is only a queue claim. A denied lease is returned to
             * ingress and must not keep an otherwise idle spare spinning. */
            bool cleanup = !((uintptr_t)task & SL_TAG) && task->admission_lane;
            bool ran = kova_sched_dispatch_spare(&physical, task);
            spare->dispatch_envelope = NULL;
            spare->dispatch_pinned = false;
            kova_sched_sysmon_progress(&physical, false);
            if (ran) {
                quiet = 0;
                continue;
            }
            remaining = 0;
            /* A raced cleanup denial must not delay ordinary work. The
             * next queue probe skips all still-throttled callbacks. */
            if (cleanup) continue;
        }
        uint64_t now = keel_monotonic_now_ns();
        if (!quiet) quiet = now;
        if (now - quiet >= KOVA_STALL_NS && !spare->pin_count) break;
        uint32_t epoch = kova_sched_park_begin(&m->park);
        if (!atomic_load(&m->stopping) &&
            !atomic_load_explicit(&physical.has_mail[KEEL_MAIL_PINNED], memory_order_acquire))
            kova_sched_park_wait(&m->park, epoch, now + KOVA_SAMPLE_NS);
        kova_sched_park_end(&m->park);
    }
    keel_heartbeat_detach();
    kova_running_spare = NULL;
    spare->physical = NULL;
    kova_sched_idle_destroy(&physical);
destroy_mail:
    kova_sched_mail_destroy(&physical);
done:
    atomic_store_explicit(&spare->finished, true, memory_order_release);
}
