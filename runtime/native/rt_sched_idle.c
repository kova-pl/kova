// verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-vtn1 -j 2 --target test_vtn_abi test_vtn_mail_lifetime test_vtn_mail_race test_vtn_mail_overflow test_vtn_idle_target test_vtn_idle_spin test_vtn_idle_timer && ctest --test-dir build-vtn1 -j 2 --output-on-failure --no-tests=error -R '^test_vtn_(abi|mail_.*|idle_.*)$' && python3 -B tests/verify/vt_runtime/run.py build-vtn1 --c-only && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
#include "rt_sched_idle.h"

#if !defined(_WIN32)
#include <unistd.h>
#endif

static bool can_spin(size_t workers) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    long cpus = (long)info.dwNumberOfProcessors;
#else
    long cpus = sysconf(_SC_NPROCESSORS_ONLN);
#endif
    return cpus > 1 && workers <= (size_t)cpus;
}

bool kova_sched_idle_init(ws_worker_t* worker) {
    keel_sched_idle_t* idle = keel_task_aligned_alloc(sizeof(*idle));
    if (!idle) return false;
    atomic_init(&worker->sched->next_timer_ns, UINT64_MAX);
    atomic_init(&idle->word, KOVA_IDLE_ACTIVE);
    atomic_init(&idle->wake_calls, 0);
    atomic_init(&idle->parks, 0);
    atomic_init(&idle->successful_spins, 0);
    atomic_init(&idle->empty_spins, 0);
    atomic_init(&idle->empty_wakeups, 0);
    idle->spin_enabled = can_spin(worker->sched->num_workers);
    idle->misses = 0;
    idle->woke = false;
    idle->dispatches = 0;
    idle->generation = 0;
    idle->redirect_pending = false;
    worker->idle = idle;
    return true;
}

void kova_sched_idle_destroy(ws_worker_t* worker) {
    keel_task_aligned_free(worker->idle);
    worker->idle = NULL;
}

uint32_t kova_sched_idle_prepare(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    idle->generation += 4;
    idle->waited = false;
    uint32_t epoch = idle->generation | KOVA_IDLE_PROBING;
    kova_sched_worker_register(&idle->word, epoch);
    return epoch;
}

/* Only the publisher retiring a PARKED registration makes a wake call.
 * Changing a PROBING word also prevents its transition to PARKED. */
static bool notify(keel_sched_idle_t* idle, uint32_t signal) {
    uint32_t word = atomic_load_explicit(&idle->word, memory_order_acquire);
    while ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PROBING ||
           (word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
        if (atomic_compare_exchange_strong_explicit(&idle->word, &word, signal,
                                                     memory_order_acq_rel, memory_order_acquire)) {
            if ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
                atomic_fetch_add_explicit(&idle->wake_calls, 1, memory_order_relaxed);
                kova_sched_os_wake(&idle->word, 1);
            }
            return true;
        }
    }
    return false;
}

void kova_sched_idle_publish(ready_sched_t* sched, ws_worker_t* target, bool broadcast) {
    /* Local schedulers and the pool startup rendezvous still wait on
     * the shared park. A targeted 'broadcast' is Step-0's pinned route. */
    if (!sched->workers || (!target && broadcast)) {
        kova_sched_park_publish(&sched->park, broadcast ? SIZE_MAX : 1);
        if (!sched->workers) return;
    }

    /* Work is already published. Pair with worker_register's Store-Load
     * fence so either the probe sees work or we see its registration. */
    atomic_thread_fence(memory_order_seq_cst);
    if (broadcast) {
        if (target) {
            notify(target->idle, KOVA_IDLE_ACTIVE);
        } else {
            for (size_t i = 0; i < sched->num_workers; ++i)
                notify(sched->workers[i].idle, KOVA_IDLE_ACTIVE);
        }
        return;
    }

    /* Stealable or undirected work (including an earlier timer). A busy
     * owner must not hide work from a sleeping thief. */
    size_t index = target ? target->index : 0;
    for (size_t i = 0; i < sched->num_workers; ++i) {
        if (notify(sched->workers[index].idle, KOVA_IDLE_REDIRECT)) return;
        if (++index == sched->num_workers) index = 0;
    }
}

/* The frozen worker loop registers under admission.gate. Spin here, after
 * unlocking and the final probe, so producers can run during the spin.
 * Stop on the first notification, deadline or exhausted pause budget. */
static bool spin(keel_sched_idle_t* idle, uint32_t epoch, uint64_t deadline_ns) {
    if (!idle->spin_enabled) return false;
    uint64_t until = keel_monotonic_now_ns() + 2000;
    if (deadline_ns && deadline_ns < until) until = deadline_ns;
    unsigned budget = 128u >> idle->misses;
    for (unsigned i = 0; i < budget; ++i) {
        if (atomic_load_explicit(&idle->word, memory_order_acquire) != epoch) {
            atomic_fetch_add_explicit(&idle->successful_spins, 1, memory_order_relaxed);
            idle->misses = 0;
            return true;
        }
        if ((i & 7) == 7 && keel_monotonic_now_ns() >= until) break;
        keel_wait_spin_pause();
    }
    if (idle->misses < 6) ++idle->misses;
    atomic_fetch_add_explicit(&idle->empty_spins, 1, memory_order_relaxed);
    return false;
}

void kova_sched_idle_wait(ws_worker_t* worker, uint32_t epoch, uint64_t deadline_ns) {
    keel_sched_idle_t* idle = worker->idle;
    idle->waited = true;
    uint64_t dispatches = atomic_load_explicit(&worker->dispatch_count, memory_order_relaxed);
    if (dispatches != idle->dispatches) idle->misses = 0;
    else if (idle->woke)
        atomic_fetch_add_explicit(&idle->empty_wakeups, 1, memory_order_relaxed);
    idle->dispatches = dispatches;
    idle->woke = false;
    if (spin(idle, epoch, deadline_ns)) return;
    if (deadline_ns && keel_monotonic_now_ns() >= deadline_ns) return;
    uint32_t parked = idle->generation | KOVA_IDLE_PARKED;
    if (atomic_compare_exchange_strong_explicit(&idle->word, &epoch, parked,
                                                 memory_order_acq_rel, memory_order_acquire) &&
        kova_sched_worker_wait(&idle->word, parked, deadline_ns)) {
        atomic_fetch_add_explicit(&idle->parks, 1, memory_order_relaxed);
        idle->woke = atomic_load_explicit(&idle->word, memory_order_acquire) != parked;
    }
}

void kova_sched_idle_cancel(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    uint32_t word = atomic_exchange_explicit(&idle->word, KOVA_IDLE_ACTIVE, memory_order_acq_rel);
    if (idle->waited) {
        /* Selection happens after cancel. Keep the wake until we know
         * whether pinned mail displaces the undirected work. */
        idle->redirect_pending = word == KOVA_IDLE_REDIRECT;
        return;
    }
    /* The final probe found a task before we could wait. Pass a racing
     * undirected signal on before entering potentially blocking user code. */
    if (word == KOVA_IDLE_REDIRECT)
        kova_sched_idle_publish(worker->sched, NULL, false);
}
