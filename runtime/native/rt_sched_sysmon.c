#include "rt_sched_sysmon.h"
#include "rt_sched_credit.h"

#include <stdlib.h>

/* A syscall and a long CPU dispatch look alike without an explicit marker.
 * Never classify an idle worker or act on a partially published transition. */
static uint64_t sample(kova_carrier_progress_t* p, uint64_t now, bool* marked) {
    uint64_t gen = atomic_load_explicit(&p->generation, memory_order_acquire);
    uint64_t previous = p->previous;
    p->previous = gen;
    if (!gen || (gen & 1)) return 0;
    uint32_t state = atomic_load_explicit(&p->execution_state, memory_order_relaxed);
    uint32_t depth = atomic_load_explicit(&p->blocking_depth, memory_order_relaxed);
    uint64_t start = atomic_load_explicit(&p->dispatch_started_ns, memory_order_relaxed);
    uint64_t last = atomic_load_explicit(&p->last_progress_ns, memory_order_relaxed);
    atomic_thread_fence(memory_order_acquire);
    if (gen != atomic_load_explicit(&p->generation, memory_order_relaxed)) return 0;
    *marked = state == KOVA_CARRIER_BLOCKED && depth;
    if (*marked) return gen;
    if (state != KOVA_CARRIER_RUNNING || previous != gen || now < start || now < last ||
        now - last < KOVA_STALL_NS) return 0;
    return gen;
}

static bool pending(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    return kova_credit_pending(worker) ||
           atomic_load(&sched->injection.has_tasks) || atomic_load(&sched->cleanup.has_tasks) ||
           atomic_load(&worker->run_next) || atomic_load(&worker->has_mail[KEEL_MAIL_STEALABLE]) ||
           kova_sched_deque_depth((uintptr_t)&worker->deque) || kova_sched_edf_pending(worker);
}

/* Only the monitor owns thread handles. A permit cannot be recycled until
 * the previous physical carrier has exited and been joined. */
static void reap(keel_sched_sysmon_t* m, bool all) {
    for (unsigned i = 0; i < m->limit; ++i) {
        kova_spare_t* spare = &m->spares[i];
        if (!spare->started || (!all && !atomic_load(&spare->finished))) continue;
        keel_os_thread_join(spare->thread);
        spare->started = false;
        atomic_fetch_sub(&m->active, 1);
    }
}

static void activate(keel_sched_sysmon_t* m, size_t index, uint64_t generation, bool marked) {
    for (unsigned i = 0; i < m->limit; ++i) {
        kova_spare_t* spare = &m->spares[i];
        if (spare->started) continue;
        spare->monitor = m;
        spare->cursor = index;
        spare->pin_count = 0;
        atomic_store(&spare->finished, false);
        if (atomic_load(&m->stopping) || atomic_load(&m->carriers[index].generation) != generation)
            return;
        if (!keel_os_worker_start(&spare->thread, kova_sched_compensate, spare)) return;
        spare->started = true;
        unsigned active = atomic_fetch_add(&m->active, 1) + 1;
        if (active > atomic_load(&m->peak)) atomic_store(&m->peak, active);
        atomic_fetch_add(marked ? &m->marked : &m->suspected, 1);
        return;
    }
}

static void monitor_main(void* arg) {
    keel_sched_sysmon_t* m = arg;
    ready_sched_t* sched = m->sched;
    while (!atomic_load(&m->stopping)) {
        reap(m, false);
        uint64_t now = keel_monotonic_now_ns();
        /* A spare can itself block. Count it against the hard limit,
         * but do not rely on it for newly queued work. */
        unsigned unavailable = 0;
        for (unsigned i = 0; i < m->limit; ++i) {
            kova_spare_t* spare = &m->spares[i];
            bool marked;
            if (spare->started && sample(&spare->progress, now, &marked)) ++unavailable;
        }
        unsigned demand = unavailable;
        bool ticked = false;
        for (size_t i = 0; i < sched->num_workers; ++i) {
            bool marked = false;
            uint64_t gen = sample(&m->carriers[i], now, &marked);
            atomic_store_explicit(&m->carriers[i].eligible, gen, memory_order_release);
            if (!gen) continue;
            /* The only timer driver may be stuck. Use the same attachment
             * lifetime barrier as worker_wait_for_work. */
            if (!ticked && keel_os_mutex_trylock(&sched->admission.gate)) {
                if (sched->stackless) sched->tick(sched->stackless, now);
                keel_os_mutex_unlock(&sched->admission.gate);
                ticked = true;
            }
            if (demand < m->limit && pending(&sched->workers[i]) && ++demand > atomic_load(&m->active))
                activate(m, i, gen, marked);
        }
        uint32_t epoch = kova_sched_park_begin(&m->park);
        if (!atomic_load(&m->stopping))
            kova_sched_park_wait(&m->park, epoch, keel_monotonic_now_ns() + KOVA_SAMPLE_NS);
        kova_sched_park_end(&m->park);
    }
    reap(m, true);
}

bool kova_sched_sysmon_register(ready_sched_t* sched, uint32_t limit) {
    if (!limit) return true;
    if (sched->local_obs || sched->tpc || sched->sysmon || !sched->num_workers) return false;
    if (limit > KOVA_SPARE_CAP) limit = KOVA_SPARE_CAP;
    if (limit > sched->num_workers) limit = (uint32_t)sched->num_workers;
    keel_sched_sysmon_t* monitor = calloc(1, sizeof(*monitor) +
                                         sched->num_workers * sizeof(*monitor->carriers));
    if (!monitor) return false;
    monitor->sched = sched;
    monitor->limit = limit;
    if (!keel_os_thread_start(&monitor->thread, monitor_main, monitor)) {
        free(monitor);
        return false;
    }
    sched->sysmon = monitor;
    return true;
}

void kova_sched_sysmon_stop(ready_sched_t* sched) {
    keel_sched_sysmon_t* m = sched->sysmon;
    if (!m) return;
    atomic_store(&m->stopping, true);
    kova_sched_park_publish(&m->park, SIZE_MAX);
    keel_os_thread_join(m->thread);
    sched->sysmon = NULL;
    free(m);
}
