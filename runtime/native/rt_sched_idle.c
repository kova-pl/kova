// verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-vtn1 -j 2 --target test_vtn_abi test_vtn_mail_lifetime test_vtn_mail_race test_vtn_mail_overflow test_vtn_idle_target test_vtn_idle_spin test_vtn_idle_timer && ctest --test-dir build-vtn1 -j 2 --output-on-failure --no-tests=error -R '^test_vtn_(abi|mail_.*|idle_.*)$' && python3 -B tests/verify/vt_runtime/run.py build-vtn1 --c-only && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
#include "rt_sched_idle.h"
#include "rt_sched_sysmon.h"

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

static inline unsigned idle_ctz32(uint32_t v) {
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctz(v);
#else
    unsigned n = 0u;
    while ((v & 1u) == 0u) {
        v >>= 1;
        ++n;
    }
    return n;
#endif
}

static inline unsigned idle_ctz64(uint64_t v) {
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctzll(v);
#else
    unsigned n = 0u;
    while ((v & 1ULL) == 0ULL) {
        v >>= 1;
        ++n;
    }
    return n;
#endif
}

static inline bool idle_is_packed(const ready_sched_t* sched) {
    return sched->num_workers <= KOVA_IDLE_PACKED_MAX_WORKERS;
}

static inline bool idle_is_hier(const ready_sched_t* sched) {
    return sched->num_workers > KOVA_IDLE_PACKED_MAX_WORKERS &&
           sched->num_workers <= KOVA_IDLE_HIER_MAX_WORKERS;
}

static inline bool idle_is_pool_worker(const ready_sched_t* sched, const ws_worker_t* worker) {
    return worker && sched->workers &&
           sched->num_workers <= KOVA_IDLE_HIER_MAX_WORKERS &&
           worker->index < sched->num_workers &&
           worker == &sched->workers[worker->index];
}

static inline uint64_t idle_search_cap(size_t workers) {
    return workers <= 1u ? 1u : (uint64_t)(workers / 2u);
}

static inline bool idle_hier_set_sleep_bit_locked(ready_sched_t* sched, size_t index) {
    size_t w = index >> 6;
    uint64_t bit = 1ULL << (index & 63u);
    uint64_t cur = atomic_load_explicit(&sched->idle_hier_words[w], memory_order_relaxed);
    if (cur & bit) return false;
    uint64_t next = cur | bit;
    atomic_store_explicit(&sched->idle_hier_words[w], next, memory_order_release);
    if (cur == 0ULL) {
        uint64_t sum = atomic_load_explicit(&sched->idle_hier_summary, memory_order_relaxed);
        atomic_store_explicit(&sched->idle_hier_summary, sum | (1ULL << w), memory_order_release);
    }
    return true;
}

static inline bool idle_hier_clear_sleep_bit_locked(ready_sched_t* sched, size_t index) {
    size_t w = index >> 6;
    uint64_t bit = 1ULL << (index & 63u);
    uint64_t cur = atomic_load_explicit(&sched->idle_hier_words[w], memory_order_relaxed);
    if (!(cur & bit)) return false;
    uint64_t next = cur & ~bit;
    atomic_store_explicit(&sched->idle_hier_words[w], next, memory_order_release);
    if (next == 0ULL) {
        uint64_t sum = atomic_load_explicit(&sched->idle_hier_summary, memory_order_relaxed);
        atomic_store_explicit(&sched->idle_hier_summary, sum & ~(1ULL << w), memory_order_release);
    }
    return true;
}

static inline void idle_hier_clear_sleep_locked(ready_sched_t* sched, size_t index) {
    if (idle_hier_clear_sleep_bit_locked(sched, index)) {
        atomic_fetch_sub_explicit(&sched->idle_state, KOVA_IDLE_SLEEP_ONE, memory_order_acq_rel);
    }
}

static inline bool idle_hier_find_from(const ready_sched_t* sched, size_t start, size_t* out_idx) {
    uint64_t sum = atomic_load_explicit(&sched->idle_hier_summary, memory_order_acquire);
    if (!sum) return false;
    size_t w0 = start >> 6;
    unsigned b0 = (unsigned)(start & 63u);
    if (sum & (1ULL << w0)) {
        uint64_t word = atomic_load_explicit(&sched->idle_hier_words[w0], memory_order_acquire);
        uint64_t hi = word >> b0;
        if (hi) {
            size_t idx = (w0 << 6) + b0 + idle_ctz64(hi);
            if (idx < sched->num_workers) {
                *out_idx = idx;
                return true;
            }
        }
    }
    for (size_t step = 1u; step < KOVA_IDLE_HIER_WORDS; ++step) {
        size_t w = (w0 + step) & (KOVA_IDLE_HIER_WORDS - 1u);
        if (!(sum & (1ULL << w))) continue;
        uint64_t word = atomic_load_explicit(&sched->idle_hier_words[w], memory_order_acquire);
        if (!word) continue;
        size_t idx = (w << 6) + idle_ctz64(word);
        if (idx < sched->num_workers) {
            *out_idx = idx;
            return true;
        }
    }
    if (b0 != 0u && (sum & (1ULL << w0))) {
        uint64_t word = atomic_load_explicit(&sched->idle_hier_words[w0], memory_order_acquire);
        uint64_t lo = word & ((1ULL << b0) - 1ULL);
        if (lo) {
            size_t idx = (w0 << 6) + idle_ctz64(lo);
            if (idx < sched->num_workers) {
                *out_idx = idx;
                return true;
            }
        }
    }
    return false;
}

bool kova_sched_idle_hier_is_sleeping(const ready_sched_t* sched, size_t index) {
    if (!sched || index >= sched->num_workers) return false;
    if (idle_is_packed(sched)) {
        return (atomic_load_explicit(&sched->idle_state, memory_order_acquire) & (1ULL << index)) != 0ULL;
    }
    if (idle_is_hier(sched)) {
        size_t w = index >> 6;
        uint64_t word = atomic_load_explicit(&sched->idle_hier_words[w], memory_order_acquire);
        return (word & (1ULL << (index & 63u))) != 0ULL;
    }
    return false;
}

static inline void idle_clear_sleep_bit_locked(ready_sched_t* sched, size_t index) {
    if (idle_is_hier(sched)) {
        idle_hier_clear_sleep_locked(sched, index);
        return;
    }
    uint64_t bit = 1ULL << index;
    uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
    while (cur & bit) {
        uint64_t next = (cur & ~bit) - KOVA_IDLE_SLEEP_ONE;
        if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                  memory_order_acq_rel, memory_order_acquire)) {
            break;
        }
    }
}

bool kova_sched_idle_init(ws_worker_t* worker) {
    keel_sched_idle_t* idle = keel_task_aligned_alloc(sizeof(*idle));
    if (!idle) return false;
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
    idle->is_searching = false;
    idle->in_sleep_mask = false;
    idle->was_last_searcher = false;
    worker->idle = idle;
    return true;
}

void kova_sched_idle_destroy(ws_worker_t* worker) {
    keel_task_aligned_free(worker->idle);
    worker->idle = NULL;
}

uint64_t kova_sched_idle_state_load(const ready_sched_t* sched) {
    return atomic_load_explicit(&sched->idle_state, memory_order_acquire);
}

uint64_t kova_sched_idle_linear_scans(const ready_sched_t* sched) {
    return atomic_load_explicit(&sched->idle_linear_scans, memory_order_relaxed);
}

bool kova_sched_idle_try_search(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    if (idle->is_searching) return true;
    ready_sched_t* sched = worker->sched;
    if (sched->num_workers <= 1u) return false;
    if (!idle_is_pool_worker(sched, worker)) return true;
    uint64_t cap = idle_search_cap(sched->num_workers);
    uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_relaxed);
    for (;;) {
        if (KOVA_IDLE_SEARCHING(cur) >= cap) return false;
        uint64_t next = cur + KOVA_IDLE_SEARCH_ONE;
        if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                  memory_order_acq_rel, memory_order_relaxed)) {
            idle->is_searching = true;
            return true;
        }
    }
}

void kova_sched_idle_stop_searching(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    if (!idle->is_searching) return;
    idle->is_searching = false;
    if (!idle_is_pool_worker(worker->sched, worker)) return;
    atomic_fetch_sub_explicit(&worker->sched->idle_state, KOVA_IDLE_SEARCH_ONE,
                              memory_order_acq_rel);
}

static bool idle_any_pending_work(ready_sched_t* sched) {
    if (atomic_load_explicit(&sched->injection.has_tasks, memory_order_acquire) ||
        atomic_load_explicit(&sched->cleanup.has_tasks, memory_order_acquire) ||
        atomic_load_explicit(&sched->next_timer_ns, memory_order_acquire) != UINT64_MAX) {
        return true;
    }
    if (atomic_load_explicit(&sched->sl_attached, memory_order_acquire)) {
        uint64_t ep = atomic_load_explicit(&sched->sl_timer_epoch, memory_order_acquire);
        uint64_t synced = atomic_load_explicit(&sched->sl_timer_synced_epoch, memory_order_acquire);
        if (ep != synced ||
            atomic_load_explicit(&sched->sl_timer_next_ns, memory_order_acquire) != 0u) {
            return true;
        }
    }
    if (!sched->workers) return false;
    for (size_t i = 0; i < sched->num_workers; ++i) {
        ws_worker_t* w = &sched->workers[i];
        if (atomic_load_explicit(&w->has_mail[KEEL_MAIL_STEALABLE], memory_order_acquire) ||
            atomic_load_explicit(&w->has_mail[KEEL_MAIL_PINNED], memory_order_acquire) ||
            atomic_load_explicit(&w->run_next, memory_order_acquire) != NULL ||
            kova_sched_deque_depth((uintptr_t)&w->deque) != 0u) {
            return true;
        }
    }
    return false;
}

void kova_sched_idle_leave_search_for_work(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    if (!idle->is_searching) return;
    idle->is_searching = false;
    ready_sched_t* sched = worker->sched;
    if (!idle_is_pool_worker(sched, worker)) return;
    uint64_t prev = atomic_fetch_sub_explicit(&sched->idle_state, KOVA_IDLE_SEARCH_ONE,
                                              memory_order_acq_rel);
    /* Last-searching-worker handoff: if we were the sole searcher and at least
     * one worker is sleeping, pair a seq_cst barrier with producer publish()
     * and wake a replacement ONLY if pending work actually remains (or EDF is
     * active), avoiding spurious double-wakes on sparse 1-task submissions. */
    if (KOVA_IDLE_SEARCHING(prev) == 1u && KOVA_IDLE_SLEEPING(prev) > 0u) {
        atomic_thread_fence(memory_order_seq_cst);
        if (sched->edf || idle_any_pending_work(sched)) {
            kova_sched_idle_publish(sched, NULL, false);
        }
    }
}

bool kova_sched_idle_take_was_last_searcher(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    bool was = idle->was_last_searcher;
    idle->was_last_searcher = false;
    return was;
}

uint32_t kova_sched_idle_prepare(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    ready_sched_t* sched = worker->sched;
    idle->generation += 4;
    idle->waited = false;
    idle->was_last_searcher = false;
    uint32_t epoch = idle->generation | KOVA_IDLE_PROBING;
    if (idle_is_pool_worker(sched, worker)) {
        keel_lightlock_lock(&sched->idle_sleep_gate);
        atomic_store_explicit(&idle->word, epoch, memory_order_release);
        bool dec_search = idle->is_searching;
        bool dropped_last = false;
        idle->is_searching = false;
        idle->in_sleep_mask = true;
        if (idle_is_hier(sched)) {
            bool added_sleep = idle_hier_set_sleep_bit_locked(sched, worker->index);
            uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            for (;;) {
                uint64_t next = cur;
                if (added_sleep) next += KOVA_IDLE_SLEEP_ONE;
                dropped_last = dec_search && (KOVA_IDLE_SEARCHING(cur) == 1u);
                if (dec_search && KOVA_IDLE_SEARCHING(cur) > 0u) next -= KOVA_IDLE_SEARCH_ONE;
                if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                          memory_order_acq_rel, memory_order_acquire)) {
                    idle->was_last_searcher = dropped_last;
                    break;
                }
            }
        } else {
            uint64_t bit = 1ULL << worker->index;
            uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            for (;;) {
                uint64_t next = cur | bit;
                if (!(cur & bit)) next += KOVA_IDLE_SLEEP_ONE;
                dropped_last = dec_search && (KOVA_IDLE_SEARCHING(cur) == 1u);
                if (dec_search && KOVA_IDLE_SEARCHING(cur) > 0u) next -= KOVA_IDLE_SEARCH_ONE;
                if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                          memory_order_acq_rel, memory_order_acquire)) {
                    idle->was_last_searcher = dropped_last;
                    break;
                }
            }
        }
        keel_lightlock_unlock(&sched->idle_sleep_gate);
        /* Mandatory store-load barrier: pairs with producer publish() so either
         * the final re-check observes published work or publish sees our sleep bit. */
        atomic_thread_fence(memory_order_seq_cst);
        return epoch;
    }
    kova_sched_worker_register(&idle->word, epoch);
    return epoch;
}

/* Only the publisher retiring a PARKED registration makes a wake call.
 * Changing a PROBING word also prevents its transition to PARKED. */
static bool notify_reserve(keel_sched_idle_t* idle, uint32_t signal, bool* need_wake) {
    *need_wake = false;
    uint32_t word = atomic_load_explicit(&idle->word, memory_order_acquire);
    while ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PROBING ||
           (word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
        if (atomic_compare_exchange_strong_explicit(&idle->word, &word, signal,
                                                     memory_order_acq_rel, memory_order_acquire)) {
            if ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
                atomic_fetch_add_explicit(&idle->wake_calls, 1, memory_order_relaxed);
                *need_wake = true;
            }
            return true;
        }
    }
    return false;
}

static bool notify(keel_sched_idle_t* idle, uint32_t signal) {
    bool need_wake = false;
    bool ok = notify_reserve(idle, signal, &need_wake);
    if (need_wake) kova_sched_os_wake(&idle->word, 1);
    return ok;
}

void kova_sched_idle_publish(ready_sched_t* sched, ws_worker_t* target, bool broadcast) {
    /* Local schedulers and the pool startup rendezvous still wait on
     * the shared park. A targeted 'broadcast' is Step-0's pinned route. */
    if (!sched->workers || (!target && broadcast)) {
        if (!target && broadcast) {
            atomic_fetch_add_explicit(&sched->sl_timer_epoch, 1u, memory_order_release);
        }
        atomic_fetch_add_explicit(&sched->wakeup_gen, 1u, memory_order_release);
        kova_sched_park_publish(&sched->park, broadcast ? SIZE_MAX : 1);
        if (!sched->workers) return;
    }

    /* Work is already published. Pair with prepare's Store-Load fence so
     * either the post-registration probe sees work or we see the sleeper. */
    atomic_thread_fence(memory_order_seq_cst);

    if (broadcast) {
        if (target) {
            /* Guard against compensation spares reusing a logical victim's index. */
            if (idle_is_pool_worker(sched, target)) {
                if (!kova_sched_idle_hier_is_sleeping(sched, target->index)) return;
                keel_lightlock_lock(&sched->idle_sleep_gate);
                idle_clear_sleep_bit_locked(sched, target->index);
                bool need_wake = false;
                (void)notify_reserve(target->idle, KOVA_IDLE_ACTIVE, &need_wake);
                keel_lightlock_unlock(&sched->idle_sleep_gate);
                if (need_wake) kova_sched_os_wake(&target->idle->word, 1);
                return;
            }
            notify(target->idle, KOVA_IDLE_ACTIVE);
            if (sched->sysmon) kova_sched_park_publish(&sched->sysmon->park, SIZE_MAX);
        } else if (idle_is_packed(sched)) {
            uint32_t wake_mask = 0u;
            keel_lightlock_lock(&sched->idle_sleep_gate);
            uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            for (;;) {
                uint64_t next = cur & (KOVA_IDLE_COUNT_MASK << KOVA_IDLE_SEARCH_SHIFT);
                if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                          memory_order_acq_rel, memory_order_acquire)) {
                    break;
                }
            }
            for (size_t i = 0; i < sched->num_workers; ++i) {
                bool need_wake = false;
                (void)notify_reserve(sched->workers[i].idle, KOVA_IDLE_ACTIVE, &need_wake);
                if (need_wake) wake_mask |= (1u << i);
            }
            keel_lightlock_unlock(&sched->idle_sleep_gate);
            while (wake_mask) {
                unsigned idx = idle_ctz32(wake_mask);
                wake_mask &= wake_mask - 1u;
                kova_sched_os_wake(&sched->workers[idx].idle->word, 1);
            }
        } else if (idle_is_hier(sched)) {
            uint64_t wake_words[KOVA_IDLE_HIER_WORDS] = {0};
            keel_lightlock_lock(&sched->idle_sleep_gate);
            uint64_t sum = atomic_load_explicit(&sched->idle_hier_summary, memory_order_acquire);
            atomic_store_explicit(&sched->idle_hier_summary, 0ULL, memory_order_release);
            while (sum) {
                unsigned w = idle_ctz64(sum);
                sum &= sum - 1ULL;
                uint64_t bits = atomic_exchange_explicit(&sched->idle_hier_words[w], 0ULL,
                                                         memory_order_acq_rel);
                while (bits) {
                    unsigned b = idle_ctz64(bits);
                    bits &= bits - 1ULL;
                    size_t idx = ((size_t)w << 6) | b;
                    if (idx < sched->num_workers) {
                        bool need_wake = false;
                        (void)notify_reserve(sched->workers[idx].idle, KOVA_IDLE_ACTIVE, &need_wake);
                        if (need_wake) wake_words[w] |= (1ULL << b);
                    }
                }
            }
            uint64_t cur = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            for (;;) {
                uint64_t next = cur & (KOVA_IDLE_COUNT_MASK << KOVA_IDLE_SEARCH_SHIFT);
                if (atomic_compare_exchange_weak_explicit(&sched->idle_state, &cur, next,
                                                          memory_order_acq_rel, memory_order_acquire)) {
                    break;
                }
            }
            keel_lightlock_unlock(&sched->idle_sleep_gate);
            for (unsigned w = 0; w < KOVA_IDLE_HIER_WORDS; ++w) {
                uint64_t bits = wake_words[w];
                while (bits) {
                    unsigned b = idle_ctz64(bits);
                    bits &= bits - 1ULL;
                    size_t idx = ((size_t)w << 6) | b;
                    kova_sched_os_wake(&sched->workers[idx].idle->word, 1);
                }
            }
        } else {
            atomic_fetch_add_explicit(&sched->idle_linear_scans, 1u, memory_order_relaxed);
            for (size_t i = 0; i < sched->num_workers; ++i)
                notify(sched->workers[i].idle, KOVA_IDLE_ACTIVE);
        }
        return;
    }

    /* Fast path for undirected work (W <= 32): single acquire load after the
     * seq_cst fence. If a searcher is already active or no worker is sleeping,
     * return immediately with ZERO locks, ZERO writes, and ZERO syscalls. */
    if (idle_is_packed(sched)) {
        uint64_t s = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
        if (KOVA_IDLE_SEARCHING(s) > 0u || KOVA_IDLE_SLEEPING(s) == 0u) return;

        size_t start = idle_is_pool_worker(sched, target) ? target->index : 0u;
        ws_worker_t* wake_target = NULL;
        keel_lightlock_lock(&sched->idle_sleep_gate);
        for (;;) {
            s = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            if (KOVA_IDLE_SEARCHING(s) > 0u || KOVA_IDLE_SLEEPING(s) == 0u) break;
            uint32_t mask = KOVA_IDLE_SLEEP_MASK(s);
            if (!mask) break;
            uint32_t rot = start ? ((mask >> start) | (mask << (32u - start))) : mask;
            size_t idx = (start + idle_ctz32(rot)) & 31u;
            if (idx >= sched->num_workers) break;
            uint64_t bit = 1ULL << idx;
            uint64_t next = (s & ~bit) - KOVA_IDLE_SLEEP_ONE + KOVA_IDLE_SEARCH_ONE;
            if (!atomic_compare_exchange_strong_explicit(&sched->idle_state, &s, next,
                                                         memory_order_acq_rel, memory_order_acquire)) {
                continue;
            }
            bool need_wake = false;
            if (notify_reserve(sched->workers[idx].idle, KOVA_IDLE_REDIRECT, &need_wake)) {
                if (need_wake) wake_target = &sched->workers[idx];
                break;
            }
            /* Rare race where word was already ACTIVE; release search token and retry. */
            atomic_fetch_sub_explicit(&sched->idle_state, KOVA_IDLE_SEARCH_ONE,
                                      memory_order_acq_rel);
        }
        keel_lightlock_unlock(&sched->idle_sleep_gate);
        if (wake_target) kova_sched_os_wake(&wake_target->idle->word, 1);
        return;
    }

    /* Hierarchical 2-level O(1) bitmap path for 32 < W <= 256. */
    if (idle_is_hier(sched)) {
        uint64_t s = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
        if (KOVA_IDLE_SEARCHING(s) > 0u || KOVA_IDLE_SLEEPING(s) == 0u) return;

        size_t start = idle_is_pool_worker(sched, target) ? target->index : 0u;
        ws_worker_t* wake_target = NULL;
        keel_lightlock_lock(&sched->idle_sleep_gate);
        for (;;) {
            s = atomic_load_explicit(&sched->idle_state, memory_order_acquire);
            if (KOVA_IDLE_SEARCHING(s) > 0u || KOVA_IDLE_SLEEPING(s) == 0u) break;
            size_t idx = 0u;
            if (!idle_hier_find_from(sched, start, &idx)) break;
            uint64_t next = s - KOVA_IDLE_SLEEP_ONE + KOVA_IDLE_SEARCH_ONE;
            if (!atomic_compare_exchange_strong_explicit(&sched->idle_state, &s, next,
                                                         memory_order_acq_rel, memory_order_acquire)) {
                continue;
            }
            (void)idle_hier_clear_sleep_bit_locked(sched, idx);
            bool need_wake = false;
            if (notify_reserve(sched->workers[idx].idle, KOVA_IDLE_REDIRECT, &need_wake)) {
                if (need_wake) wake_target = &sched->workers[idx];
                break;
            }
            atomic_fetch_sub_explicit(&sched->idle_state, KOVA_IDLE_SEARCH_ONE,
                                      memory_order_acq_rel);
        }
        keel_lightlock_unlock(&sched->idle_sleep_gate);
        if (wake_target) kova_sched_os_wake(&wake_target->idle->word, 1);
        return;
    }

    /* Fallback linear scan only when W > 256. */
    atomic_fetch_add_explicit(&sched->idle_linear_scans, 1u, memory_order_relaxed);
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

static bool idle_cancel_impl(ws_worker_t* worker, bool keep_search) {
    keel_sched_idle_t* idle = worker->idle;
    ready_sched_t* sched = worker->sched;
    uint32_t word;
    if (idle_is_pool_worker(sched, worker)) {
        keel_lightlock_lock(&sched->idle_sleep_gate);
        word = atomic_exchange_explicit(&idle->word, KOVA_IDLE_ACTIVE, memory_order_acq_rel);
        if (idle->in_sleep_mask) {
            idle->in_sleep_mask = false;
            idle_clear_sleep_bit_locked(sched, worker->index);
        }
        keel_lightlock_unlock(&sched->idle_sleep_gate);
    } else {
        word = atomic_exchange_explicit(&idle->word, KOVA_IDLE_ACTIVE, memory_order_acq_rel);
    }
    if (word == KOVA_IDLE_REDIRECT && idle_is_pool_worker(sched, worker)) {
        idle->is_searching = true;
    }
    if (idle->waited) {
        /* Selection happens after cancel. Keep the wake until we know
         * whether pinned mail displaces the undirected work. */
        idle->redirect_pending = (word == KOVA_IDLE_REDIRECT);
        if (word == KOVA_IDLE_REDIRECT && !keep_search) {
            kova_sched_idle_stop_searching(worker);
        }
        return idle->is_searching;
    }
    /* The final probe found a task before we could wait. Pass a racing
     * undirected signal on before entering potentially blocking user code. */
    if (word == KOVA_IDLE_REDIRECT) {
        kova_sched_idle_stop_searching(worker);
        kova_sched_idle_publish(sched, NULL, false);
    }
    return idle->is_searching;
}

void kova_sched_idle_cancel(ws_worker_t* worker) {
    (void)idle_cancel_impl(worker, false);
}

bool kova_sched_idle_cancel_for_loop(ws_worker_t* worker) {
    return idle_cancel_impl(worker, true);
}
