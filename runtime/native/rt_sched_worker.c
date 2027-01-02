#include "rt_sched_mail.h"
#include "rt_sched_sysmon.h"

#include <stdlib.h>
#include <string.h>

extern bool kova_obs_active(void);

static KEEL_THREAD_LOCAL ws_worker_t* current_worker;
static KEEL_THREAD_LOCAL ready_sched_t* g_ticking_sched;
static _Atomic bool g_sl_stall_warn_enabled;

#ifdef KOVA_RT_TEST_HOOKS
typedef void (*kova_wave4b_hook_fn_t)(ws_worker_t* worker);
static _Atomic(kova_wave4b_hook_fn_t) g_wave4b_pre_prepare_hook;
static _Atomic(kova_wave4b_hook_fn_t) g_wave4b_help_one_miss_hook;

void kova_wave4b_set_test_hooks(kova_wave4b_hook_fn_t pre_prepare,
                                kova_wave4b_hook_fn_t help_one_miss) {
    atomic_store_explicit(&g_wave4b_pre_prepare_hook, pre_prepare, memory_order_release);
    atomic_store_explicit(&g_wave4b_help_one_miss_hook, help_one_miss, memory_order_release);
}
#endif

void kova_sl_refresh_stall_env(void) {
    const char* env = getenv("KEEL_OBS_FLIGHT_RECORDER");
    if (env && strcmp(env, "1") == 0) {
        kova_heartbeat_set_flight_active(true);
    }
}

bool kova_sl_poll_needs_clock(void) {
    return kova_obs_active() ||
           atomic_load_explicit(&g_sl_stall_warn_enabled, memory_order_relaxed) ||
           kova_heartbeat_clock_required();
}

void kova_sl_set_stall_warn(bool enabled) {
    atomic_store_explicit(&g_sl_stall_warn_enabled, enabled, memory_order_release);
}

/* ============================================================
 * VT-Perf Lane C1: Owner-local 256-slot hashed timer wheel
 * (1 ms resolution, 256 ms horizon, radix-heap overflow,
 *  lock-free MPSC remote inbox, wait-free atomic cancel).
 * ============================================================ */

static inline uint64_t tw_min_u64(uint64_t a, uint64_t b) { return a < b ? a : b; }

static inline unsigned tw_ctz64(uint64_t v) {
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctzll(v);
#else
    unsigned n = 0;
    while ((v & 1ULL) == 0ULL) {
        v >>= 1;
        ++n;
    }
    return n;
#endif
}

static inline void tw_atomic_store_min(_Atomic uint64_t* slot, uint64_t val) {
    uint64_t cur = atomic_load_explicit(slot, memory_order_acquire);
    while (val < cur) {
        if (atomic_compare_exchange_weak_explicit(slot, &cur, val,
                                                  memory_order_seq_cst, memory_order_acquire)) {
            break;
        }
    }
}

static inline uint64_t tw_overflow_next(kova_timer_wheel_t* tw) {
    if (!tw->overflow_count) return UINT64_MAX;
    uint64_t next = kova_timer_next(&tw->overflow);
    return next ? next : UINT64_MAX;
}

static inline uint64_t tw_ceil_tick(uint64_t ns) {
    uint64_t q = ns / KOVA_TW_TICK_NS;
    uint64_t r = ns % KOVA_TW_TICK_NS;
    return (r != 0ULL && q < UINT64_MAX) ? (q + 1ULL) : q;
}

static inline uint64_t tw_tick_boundary_ns(uint64_t tick) {
    return tick <= (UINT64_MAX / KOVA_TW_TICK_NS)
        ? (tick * KOVA_TW_TICK_NS)
        : UINT64_MAX;
}

static inline uint64_t tw_entry_wake_ns(const kova_tw_entry_t* e) {
    uint64_t b = tw_tick_boundary_ns(tw_ceil_tick(e->deadline_ns));
    return b >= e->deadline_ns ? b : e->deadline_ns;
}

static void tw_slot_push(kova_timer_wheel_t* tw, unsigned slot_idx, kova_tw_entry_t* entry,
                         uint64_t wake_ns) {
    kova_tw_slot_t* s = &tw->slots[slot_idx];
    entry->slot = (uint16_t)slot_idx;
    entry->prev = s->tail;
    entry->next = NULL;
    entry->in_wheel = 1u;
    entry->in_overflow = 0u;
    if (s->tail) s->tail->next = entry;
    else s->head = entry;
    s->tail = entry;
    tw->occupied[slot_idx >> 6] |= (1ULL << (slot_idx & 63u));
    ++tw->count;
    if (wake_ns < s->min_ns) s->min_ns = wake_ns;
    if (wake_ns < tw->wheel_min_ns) tw->wheel_min_ns = wake_ns;
}

static bool tw_slot_unlink(kova_timer_wheel_t* tw, unsigned slot_idx, kova_tw_entry_t* entry,
                           uint64_t wake_ns) {
    kova_tw_slot_t* s = &tw->slots[slot_idx];
    if (entry->prev) entry->prev->next = entry->next;
    else s->head = entry->next;
    if (entry->next) entry->next->prev = entry->prev;
    else s->tail = entry->prev;
    entry->prev = entry->next = NULL;
    entry->in_wheel = 0u;
    --tw->count;
    if (!s->head) {
        uint64_t old_min = s->min_ns;
        s->min_ns = UINT64_MAX;
        tw->occupied[slot_idx >> 6] &= ~(1ULL << (slot_idx & 63u));
        tw->slot_dirty[slot_idx >> 6] &= ~(1ULL << (slot_idx & 63u));
        return old_min <= tw->wheel_min_ns || wake_ns <= tw->wheel_min_ns;
    }
    if (wake_ns <= s->min_ns) {
        tw->slot_dirty[slot_idx >> 6] |= (1ULL << (slot_idx & 63u));
        return wake_ns <= tw->wheel_min_ns;
    }
    return false;
}

static uint64_t tw_recompute_wheel_min(kova_timer_wheel_t* tw) {
    ++tw->min_recompute_calls;
    if (!tw->count) {
        tw->slot_dirty[0] = tw->slot_dirty[1] = tw->slot_dirty[2] = tw->slot_dirty[3] = 0ULL;
        return UINT64_MAX;
    }
    /* Only scan entries in slots that actually lost their minimum entry. */
    for (unsigned w = 0; w < 4u; ++w) {
        uint64_t dirty = tw->slot_dirty[w] & tw->occupied[w];
        tw->slot_dirty[w] = 0ULL;
        while (dirty) {
            unsigned bit = tw_ctz64(dirty);
            dirty &= dirty - 1ULL;
            unsigned slot_idx = (w << 6) | bit;
            uint64_t smin = UINT64_MAX;
            for (const kova_tw_entry_t* e = tw->slots[slot_idx].head; e; e = e->next) {
                ++tw->min_scan_visits;
                uint64_t wake_ns = tw_entry_wake_ns(e);
                if (wake_ns < smin) smin = wake_ns;
            }
            tw->slots[slot_idx].min_ns = smin;
        }
    }
    uint64_t best = UINT64_MAX;
    for (unsigned w = 0; w < 4u; ++w) {
        uint64_t bits = tw->occupied[w];
        while (bits) {
            unsigned bit = tw_ctz64(bits);
            bits &= bits - 1ULL;
            unsigned slot_idx = (w << 6) | bit;
            if (tw->slots[slot_idx].min_ns < best) best = tw->slots[slot_idx].min_ns;
        }
    }
    return best;
}

static void tw_insert_owner_inner(kova_timer_wheel_t* tw, kova_tw_entry_t* entry,
                                  uint64_t deadline_ns, uint64_t now_ns) {
    entry->deadline_ns = deadline_ns;
    entry->next = entry->prev = NULL;
    entry->in_wheel = 0u;
    entry->in_overflow = 0u;
    uint64_t delta = deadline_ns > now_ns ? (deadline_ns - now_ns) : 0ULL;
    if (delta == 0ULL) {
        uint64_t target_tick = now_ns / KOVA_TW_TICK_NS;
        unsigned slot_idx = (unsigned)(target_tick & (KOVA_TW_SLOTS - 1u));
        tw_slot_push(tw, slot_idx, entry, deadline_ns);
        tw_atomic_store_min(&tw->next_deadline_ns, deadline_ns);
        return;
    }
    if (delta <= KOVA_TW_HORIZON_NS) {
        uint64_t min_tick = tw->current_tick < UINT64_MAX ? (tw->current_tick + 1ULL) : UINT64_MAX;
        uint64_t ceil_tick = tw_ceil_tick(deadline_ns);
        uint64_t target_tick = ceil_tick > min_tick ? ceil_tick : min_tick;
        uint64_t tick_dist = target_tick > tw->current_tick ? (target_tick - tw->current_tick) : 0ULL;
        uint64_t wake_ns = tw_tick_boundary_ns(target_tick);
        /* P1 #7: Route entries whose rounded tick boundary overflows or equals
         * UINT64_MAX (the empty-wheel sentinel) through the overflow heap. */
        if (tick_dist < KOVA_TW_SLOTS && wake_ns != UINT64_MAX && wake_ns >= deadline_ns) {
            unsigned slot_idx = (unsigned)(target_tick & (KOVA_TW_SLOTS - 1u));
            tw_slot_push(tw, slot_idx, entry, wake_ns);
            tw_atomic_store_min(&tw->next_deadline_ns, wake_ns);
            return;
        }
    }
    entry->in_overflow = 1u;
    kova_timer_insert(&tw->overflow, &entry->overflow_node, deadline_ns);
    ++tw->overflow_count;
    ++tw->overflow_inserts;
    tw_atomic_store_min(&tw->next_deadline_ns, deadline_ns);
}

bool kova_timer_wheel_init(kova_timer_wheel_t* tw, uint64_t now_ns) {
    if (!tw) return false;
    *tw = (kova_timer_wheel_t){0};
    for (unsigned i = 0; i < KOVA_TW_SLOTS; ++i) {
        tw->slots[i].min_ns = UINT64_MAX;
    }
    tw->current_tick = now_ns / KOVA_TW_TICK_NS;
    tw->wheel_min_ns = UINT64_MAX;
    tw->overflow.anchor = now_ns;
    atomic_init(&tw->remote_head, NULL);
    atomic_init(&tw->remote_min_ns, UINT64_MAX);
    atomic_init(&tw->next_deadline_ns, UINT64_MAX);
    tw->initialized = true;
    return true;
}

void kova_timer_wheel_insert_owner(kova_timer_wheel_t* tw, kova_tw_entry_t* entry,
                                   uint64_t deadline_ns, uint64_t now_ns) {
    if (!tw || !entry) return;
    atomic_init(&entry->remote_next, NULL);
    atomic_store_explicit(&entry->state, KOVA_TW_STATE_ARMED, memory_order_release);
    ++tw->owner_inserts;
    tw_insert_owner_inner(tw, entry, deadline_ns, now_ns);
}

void kova_timer_wheel_insert_remote(kova_timer_wheel_t* tw, kova_tw_entry_t* entry,
                                    uint64_t deadline_ns) {
    if (!tw || !entry) return;
    entry->deadline_ns = deadline_ns;
    entry->next = entry->prev = NULL;
    entry->in_wheel = 0u;
    entry->in_overflow = 0u;
    atomic_store_explicit(&entry->state, KOVA_TW_STATE_ARMED, memory_order_release);
    /* Publish hint BEFORE linking remote_head so a delayed producer can never
     * write a stale remote_min_ns AFTER its entry has already been drained. */
    tw_atomic_store_min(&tw->remote_min_ns, deadline_ns);
    kova_tw_entry_t* head = atomic_load_explicit(&tw->remote_head, memory_order_relaxed);
    do {
        atomic_store_explicit(&entry->remote_next, head, memory_order_relaxed);
    } while (!atomic_compare_exchange_weak_explicit(&tw->remote_head, &head, entry,
                                                    memory_order_seq_cst, memory_order_relaxed));
}

bool kova_timer_wheel_cancel(kova_tw_entry_t* entry) {
    if (!entry) return false;
    uint32_t expected = KOVA_TW_STATE_ARMED;
    return atomic_compare_exchange_strong_explicit(&entry->state, &expected,
                                                   KOVA_TW_STATE_CANCELED,
                                                   memory_order_acq_rel,
                                                   memory_order_acquire);
}

static void tw_drain_remote_into_wheel(kova_timer_wheel_t* tw, uint64_t now_ns,
                                       kova_tw_entry_t** reclaim_head) {
    bool has_hint = atomic_load_explicit(&tw->remote_min_ns, memory_order_acquire) != UINT64_MAX;
    if (!has_hint && !atomic_load_explicit(&tw->remote_head, memory_order_acquire)) return;
    /* Always reconcile remote_min_ns even when remote_head is empty, then
     * re-read remote_head with seq_cst so no newly linked entry is missed. */
    atomic_store_explicit(&tw->remote_min_ns, UINT64_MAX, memory_order_seq_cst);
    kova_tw_entry_t* batch = atomic_exchange_explicit(&tw->remote_head, NULL, memory_order_seq_cst);
    while (batch) {
        kova_tw_entry_t* next = atomic_load_explicit(&batch->remote_next, memory_order_relaxed);
        atomic_store_explicit(&batch->remote_next, NULL, memory_order_relaxed);
        ++tw->remote_inserts;
        if (atomic_load_explicit(&batch->state, memory_order_acquire) != KOVA_TW_STATE_ARMED) {
            batch->next = *reclaim_head;
            *reclaim_head = batch;
            ++tw->canceled_reclaimed;
        } else {
            tw_insert_owner_inner(tw, batch, batch->deadline_ns, now_ns);
        }
        batch = next;
    }
}

static void tw_flush_reclaim_batch(kova_tw_entry_t** batch, size_t* count) {
    size_t n = *count;
    *count = 0;
    for (size_t i = 0; i < n; ++i) {
        kova_tw_entry_t* e = batch[i];
        e->next = NULL;
        if (e->on_reclaim) e->on_reclaim(e, e->arg);
    }
}

static size_t tw_flush_due_batch(kova_timer_wheel_t* tw, kova_tw_entry_t** batch, size_t* count) {
    size_t n = *count;
    *count = 0;
    if (!n) return 0;
    kova_tw_entry_t* fired_list[KOVA_TW_WAKE_BATCH_CAP];
    size_t fired_n = 0;
    kova_timer_hooks_t* hooks = current_worker && current_worker->timer_wheel == tw
                              ? kova_worker_timer_hooks(current_worker) : NULL;
    for (size_t i = 0; i < n; ++i) {
        kova_tw_entry_t* e = batch[i];
        e->next = NULL;
        if (hooks && hooks->promote && hooks->promote(current_worker, e)) {
            batch[i] = NULL;
            continue;
        }
        uint32_t expected = KOVA_TW_STATE_ARMED;
        if (atomic_compare_exchange_strong_explicit(&e->state, &expected, KOVA_TW_STATE_FIRED,
                                                    memory_order_acq_rel, memory_order_acquire)) {
            fired_list[fired_n++] = e;
        } else {
            ++tw->canceled_reclaimed;
        }
    }
    if (fired_n) {
        tw->fired_count += fired_n;
        if (tw->on_fire_batch) {
            tw->on_fire_batch(fired_list, fired_n);
        } else {
            for (size_t i = 0; i < fired_n; ++i) {
                kova_tw_entry_t* e = fired_list[i];
                if (e->on_fire) e->on_fire(e, e->arg);
            }
        }
    }
    for (size_t i = 0; i < n; ++i) {
        kova_tw_entry_t* e = batch[i];
        if (e && e->on_reclaim) e->on_reclaim(e, e->arg);
    }
    return fired_n;
}

static size_t tw_collect_slot_batch(kova_timer_wheel_t* tw, unsigned slot_idx, uint64_t now_ns,
                                    kova_tw_entry_t** due_batch, size_t* due_n,
                                    kova_tw_entry_t** reclaim_batch, size_t* reclaim_n,
                                    bool* wheel_dirty, bool* hit_cap) {
    size_t fired = 0;
    kova_tw_entry_t* cur = tw->slots[slot_idx].head;
    while (cur) {
        kova_tw_entry_t* next = cur->next;
        uint32_t st = atomic_load_explicit(&cur->state, memory_order_acquire);
        if (st != KOVA_TW_STATE_ARMED) {
            uint64_t wns = tw_min_u64(cur->deadline_ns, tw_entry_wake_ns(cur));
            if (tw_slot_unlink(tw, slot_idx, cur, wns)) *wheel_dirty = true;
            reclaim_batch[(*reclaim_n)++] = cur;
            ++tw->canceled_reclaimed;
            if (*reclaim_n == KOVA_TW_WAKE_BATCH_CAP) {
                tw_flush_reclaim_batch(reclaim_batch, reclaim_n);
            }
        } else if (cur->deadline_ns <= now_ns) {
            uint64_t wns = tw_min_u64(cur->deadline_ns, tw_entry_wake_ns(cur));
            if (tw_slot_unlink(tw, slot_idx, cur, wns)) *wheel_dirty = true;
            due_batch[(*due_n)++] = cur;
            if (*due_n == KOVA_TW_WAKE_BATCH_CAP) {
                *hit_cap = true;
                break;
            }
        }
        cur = next;
    }
    return fired;
}

/* Compute occupied slot bitmap restricted to the cyclic range [start, start + len]. */
static void tw_build_range_mask(unsigned start, unsigned len, uint64_t mask[4]) {
    mask[0] = mask[1] = mask[2] = mask[3] = 0ULL;
    unsigned rem = len + 1u;
    if (rem >= KOVA_TW_SLOTS) {
        mask[0] = mask[1] = mask[2] = mask[3] = UINT64_MAX;
        return;
    }
    unsigned pos = start & (KOVA_TW_SLOTS - 1u);
    while (rem > 0u) {
        unsigned w = pos >> 6;
        unsigned off = pos & 63u;
        unsigned take = 64u - off;
        if (take > rem) take = rem;
        uint64_t bits = (take == 64u) ? UINT64_MAX : (((1ULL << take) - 1ULL) << off);
        mask[w] |= bits;
        pos = (pos + take) & (KOVA_TW_SLOTS - 1u);
        rem -= take;
    }
}

size_t kova_timer_wheel_tick_budgeted(kova_timer_wheel_t* tw, uint64_t now_ns,
                                      size_t max_batches, bool* out_more_due) {
    if (out_more_due) *out_more_due = false;
    if (!tw || !tw->initialized) return 0;

    kova_tw_entry_t* due_batch[KOVA_TW_WAKE_BATCH_CAP];
    kova_tw_entry_t* reclaim_batch[KOVA_TW_WAKE_BATCH_CAP];
    size_t due_n = 0;
    size_t reclaim_n = 0;
    size_t fired = 0;
    size_t batches_fired = 0;
    bool wheel_dirty = false;
    bool budget_hit = false;

    kova_tw_entry_t* remote_reclaim = NULL;
    tw_drain_remote_into_wheel(tw, now_ns, &remote_reclaim);
    while (remote_reclaim) {
        kova_tw_entry_t* next = remote_reclaim->next;
        reclaim_batch[reclaim_n++] = remote_reclaim;
        if (reclaim_n == KOVA_TW_WAKE_BATCH_CAP) {
            tw_flush_reclaim_batch(reclaim_batch, &reclaim_n);
        }
        remote_reclaim = next;
    }

    uint64_t now_tick = now_ns / KOVA_TW_TICK_NS;
    if (tw->count) {
        uint64_t scan_mask[4];
        bool scan_all = tw->more_due;
        uint64_t diff = 0;
        if (!scan_all) {
            if (now_tick > tw->current_tick) {
                diff = now_tick - tw->current_tick;
                if (diff >= KOVA_TW_SLOTS) scan_all = true;
                else tw_build_range_mask((unsigned)(tw->current_tick & (KOVA_TW_SLOTS - 1u)),
                                         (unsigned)diff, scan_mask);
            } else {
                unsigned s = (unsigned)(now_tick & (KOVA_TW_SLOTS - 1u));
                scan_mask[0] = scan_mask[1] = scan_mask[2] = scan_mask[3] = 0ULL;
                scan_mask[s >> 6] = (1ULL << (s & 63u));
            }
        }
        if (scan_all) {
            scan_mask[0] = scan_mask[1] = scan_mask[2] = scan_mask[3] = UINT64_MAX;
        }

        for (unsigned w = 0; w < 4u && !budget_hit; ++w) {
            uint64_t bits = tw->occupied[w] & scan_mask[w];
            while (bits) {
                unsigned bit = tw_ctz64(bits);
                unsigned slot_idx = (w << 6) | bit;
                bool hit_cap = false;
                (void)tw_collect_slot_batch(tw, slot_idx, now_ns, due_batch, &due_n,
                                            reclaim_batch, &reclaim_n, &wheel_dirty, &hit_cap);
                if (hit_cap) {
                    fired += tw_flush_due_batch(tw, due_batch, &due_n);
                    ++batches_fired;
                    if (max_batches && batches_fired >= max_batches) {
                        budget_hit = true;
                        break;
                    }
                    /* Re-read current slot if entries remain; otherwise clear bit. */
                    if (tw->slots[slot_idx].head) continue;
                }
                bits &= bits - 1ULL;
            }
        }
        if (!budget_hit && now_tick > tw->current_tick) {
            tw->current_tick = now_tick;
        }
    } else if (now_tick > tw->current_tick) {
        tw->current_tick = now_tick;
    }

    while (tw->overflow_count && !budget_hit) {
        keel_timer_node_t* node = kova_timer_pop(&tw->overflow, now_ns);
        if (!node) break;
        kova_tw_entry_t* e = (kova_tw_entry_t*)node;
        e->in_overflow = 0u;
        --tw->overflow_count;
        if (atomic_load_explicit(&e->state, memory_order_acquire) != KOVA_TW_STATE_ARMED) {
            reclaim_batch[reclaim_n++] = e;
            ++tw->canceled_reclaimed;
            if (reclaim_n == KOVA_TW_WAKE_BATCH_CAP) {
                tw_flush_reclaim_batch(reclaim_batch, &reclaim_n);
            }
        } else {
            due_batch[due_n++] = e;
            if (due_n == KOVA_TW_WAKE_BATCH_CAP) {
                fired += tw_flush_due_batch(tw, due_batch, &due_n);
                ++batches_fired;
                if (max_batches && batches_fired >= max_batches) {
                    budget_hit = true;
                    break;
                }
            }
        }
    }

    if (due_n) {
        fired += tw_flush_due_batch(tw, due_batch, &due_n);
    }
    if (reclaim_n) {
        tw_flush_reclaim_batch(reclaim_batch, &reclaim_n);
    }

    tw->more_due = budget_hit;
    if (out_more_due) *out_more_due = budget_hit;
    if (budget_hit) {
        if (wheel_dirty) tw->wheel_min_dirty = true;
        atomic_store_explicit(&tw->next_deadline_ns, 0ULL, memory_order_release);
    } else {
        if (wheel_dirty || tw->wheel_min_dirty) {
            tw->wheel_min_ns = tw_recompute_wheel_min(tw);
            tw->wheel_min_dirty = false;
        }
        uint64_t local_min = tw_min_u64(tw->wheel_min_ns, tw_overflow_next(tw));
        atomic_store_explicit(&tw->next_deadline_ns, local_min, memory_order_release);
    }
    return fired;
}

size_t kova_timer_wheel_tick(kova_timer_wheel_t* tw, uint64_t now_ns) {
    return kova_timer_wheel_tick_budgeted(tw, now_ns, 0u, NULL);
}

size_t kova_timer_wheel_drain(kova_timer_wheel_t* tw) {
    if (!tw || !tw->initialized) return 0;
    kova_tw_entry_t* reclaim_head = NULL;
    size_t drained = 0;

    atomic_store_explicit(&tw->remote_min_ns, UINT64_MAX, memory_order_seq_cst);
    kova_tw_entry_t* batch = atomic_exchange_explicit(&tw->remote_head, NULL, memory_order_acq_rel);
    while (batch) {
        kova_tw_entry_t* next = atomic_load_explicit(&batch->remote_next, memory_order_relaxed);
        atomic_store_explicit(&batch->remote_next, NULL, memory_order_relaxed);
        batch->in_wheel = 0u;
        batch->in_overflow = 0u;
        batch->next = reclaim_head;
        reclaim_head = batch;
        ++drained;
        batch = next;
    }

    for (unsigned w = 0; w < 4u; ++w) {
        uint64_t bits = tw->occupied[w];
        while (bits) {
            unsigned bit = tw_ctz64(bits);
            bits &= bits - 1ULL;
            unsigned slot_idx = (w << 6) | bit;
            kova_tw_entry_t* cur = tw->slots[slot_idx].head;
            while (cur) {
                kova_tw_entry_t* next = cur->next;
                (void)tw_slot_unlink(tw, slot_idx, cur, UINT64_MAX);
                cur->next = reclaim_head;
                reclaim_head = cur;
                ++drained;
                cur = next;
            }
        }
        tw->occupied[w] = 0ULL;
        tw->slot_dirty[w] = 0ULL;
    }
    tw->count = 0;
    tw->wheel_min_ns = UINT64_MAX;
    tw->wheel_min_dirty = false;

    while (tw->overflow_count) {
        keel_timer_node_t* node = kova_timer_pop(&tw->overflow, UINT64_MAX);
        if (!node) break;
        kova_tw_entry_t* e = (kova_tw_entry_t*)node;
        e->in_overflow = 0u;
        --tw->overflow_count;
        e->next = reclaim_head;
        reclaim_head = e;
        ++drained;
    }

    atomic_store_explicit(&tw->next_deadline_ns, UINT64_MAX, memory_order_release);
    tw->drain_reclaimed += drained;

    while (reclaim_head) {
        kova_tw_entry_t* e = reclaim_head;
        reclaim_head = e->next;
        e->next = NULL;
        uint32_t expected = KOVA_TW_STATE_ARMED;
        (void)atomic_compare_exchange_strong_explicit(&e->state, &expected,
                                                      KOVA_TW_STATE_CANCELED,
                                                      memory_order_acq_rel,
                                                      memory_order_acquire);
        if (e->on_reclaim) e->on_reclaim(e, e->arg);
    }
    return drained;
}

void kova_timer_wheel_destroy(kova_timer_wheel_t* tw) {
    if (!tw || !tw->initialized) return;
    (void)kova_timer_wheel_drain(tw);
    tw->initialized = false;
}

uint64_t kova_timer_wheel_next_deadline(const kova_timer_wheel_t* tw) {
    if (!tw || !tw->initialized) return UINT64_MAX;
    uint64_t local = atomic_load_explicit(&tw->next_deadline_ns, memory_order_acquire);
    uint64_t remote = atomic_load_explicit(&tw->remote_min_ns, memory_order_acquire);
    if (remote == UINT64_MAX &&
        atomic_load_explicit(&tw->remote_head, memory_order_acquire) != NULL) {
        return 0ULL;
    }
    return tw_min_u64(local, remote);
}

kova_timer_wheel_t* kova_ws_worker_timer_wheel(keel_ws_sched_t* pool, size_t index) {
    if (!pool || index >= pool->ready.num_workers) return NULL;
    return pool->ready.workers[index].timer_wheel;
}

void kova_ws_timer_wheel_schedule_remote(keel_ws_sched_t* pool, size_t index,
                                         kova_tw_entry_t* entry, uint64_t deadline_ns) {
    if (!pool || !entry || index >= pool->ready.num_workers) return;
    ws_worker_t* target = &pool->ready.workers[index];
    kova_timer_wheel_insert_remote(target->timer_wheel, entry, deadline_ns);
    kova_sched_idle_publish(&pool->ready, target, true);
}

void kova_ws_get_batch_metrics(keel_ws_sched_t* pool, kova_ws_batch_metrics_t* out) {
    if (!out) return;
    *out = (kova_ws_batch_metrics_t){0};
    if (!pool) return;
    for (size_t i = 0; i < pool->ready.num_workers; ++i) {
        ws_worker_t* w = &pool->ready.workers[i];
        out->steal_batch_calls += atomic_load_explicit(&w->steal_batch_calls, memory_order_relaxed);
        out->steal_batch_items += atomic_load_explicit(&w->steal_batch_items, memory_order_relaxed);
        uint64_t sm = atomic_load_explicit(&w->steal_batch_max, memory_order_relaxed);
        if (sm > out->steal_batch_max) out->steal_batch_max = sm;
        out->mail_drain_calls += atomic_load_explicit(&w->mail_drain_calls, memory_order_relaxed);
        out->mail_drain_items += atomic_load_explicit(&w->mail_drain_items, memory_order_relaxed);
        uint64_t mm = atomic_load_explicit(&w->mail_drain_max, memory_order_relaxed);
        if (mm > out->mail_drain_max) out->mail_drain_max = mm;
        out->poll_epochs += atomic_load_explicit(&w->dispatch_count, memory_order_relaxed);
    }
}

static void worker_flush_lifo_slot(ws_worker_t* worker) {
    if (!worker || !worker->lifo_slot) return;
    ready_task_t* leftover = worker->lifo_slot;
    worker->lifo_slot = NULL;
    if (!kova_sched_deque_push(&worker->deque, (uintptr_t)leftover)) {
        kova_sched_mail_push(worker, KEEL_MAIL_STEALABLE,
                             (keel_sl_task_layout_t*)((uintptr_t)leftover & ~SL_TAG));
    }
    kova_sched_idle_publish(worker->sched, worker, false);
}

void kova_ws_flush_lifo_slot(void) {
    ws_worker_t* w = current_worker;
    if (!w) return;
    w->lifo_enabled = false;
    worker_flush_lifo_slot(w);
}

ws_worker_t* kova_ws_current_worker_fast(void) {
    return current_worker;
}

ws_worker_t* kova_sched_active_worker(void) {
    /* Compensation carriers share a logical worker, never its deque bottom. */
    ready_task_t* task = kova_sched_current_ready_task();
    if (task && !kova_sched_obs_running && !task->sched->local_obs)
        return &task->sched->workers[task->obs_owner->worker_id];
    return current_worker;
}

int64_t keel_vthread_worker_index(void) {
    ws_worker_t* w = kova_sched_active_worker();
    return w ? (int64_t)w->index : -1;
}

int64_t kova_ws_physical_worker_index(keel_ws_sched_t* sched) {
    return (sched && current_worker && current_worker->sched == &sched->ready)
        ? (int64_t)current_worker->index
        : -1;
}

bool kova_ws_has_sysmon(const keel_ws_sched_t* pool) {
    return pool && pool->ready.sysmon != NULL;
}

uint64_t keel_local_sched_next_deadline_ns(const keel_local_sched_t* manager) {
    if (!manager) return 0u;
    const ready_sched_t* sched = &manager->ready;
    uint64_t t1 = atomic_load_explicit(&sched->next_timer_ns, memory_order_acquire);
    uint64_t t2 = atomic_load_explicit(&sched->sl_timer_next_ns, memory_order_acquire);
    if (t1 == UINT64_MAX) t1 = 0u;
    if (t1 == 0u) return t2;
    if (t2 == 0u) return t1;
    return t1 < t2 ? t1 : t2;
}

uint64_t keel_local_sched_wakeup_gen(const keel_local_sched_t* manager) {
    if (!manager) return 0u;
    return atomic_load_explicit(&manager->ready.wakeup_gen, memory_order_acquire);
}

void kova_sched_queue_task(ready_sched_t* sched, ready_task_t* task) {
    ws_worker_t* worker = current_worker;
    if (task->group && !sched->sysmon && !sched->local_obs &&
        kova_fair_ingest(&sched->workers[task->obs_owner->worker_id], task, keel_monotonic_now_ns())) return;
    if (worker && worker->sched == sched) {
        if (task->admission_start) {
            if (kova_sched_deque_admit(&worker->deque, (uintptr_t)task, worker->deque_incarnation)) return;
        } else if (kova_sched_deque_push(&worker->deque, (uintptr_t)task)) return;
    }
    kova_sched_ready_push(&sched->injection, task, false);
}

/* A spare publishes new pins under the scheduler gate at envelope unbind. */
uintptr_t kova_ws_pin_owner(void) { return (uintptr_t)current_worker; }

/* A spare owns its pinned mailbox but never the logical worker's deque. */
uintptr_t kova_ws_owner(void) {
    return (uintptr_t)(kova_running_spare ? kova_running_spare->physical : current_worker);
}

/* Submissions select a worker with an atomic cursor so they remain safe
 * outside the scheduler gate. Only the worker touches its deque bottom.
 * Full rings fall back to mail. */
void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake) {
    ready_sched_t* sched = &pool->ready;
    ws_worker_t* owner = (ws_worker_t*)(uintptr_t)task->run.pin;
    unsigned lane = owner ? KEEL_MAIL_PINNED : KEEL_MAIL_STEALABLE;
    ws_worker_t* w = current_worker;
    bool local = w && w->sched == sched;
    if (sched->edf && (owner || kova_sched_sidecar(task))) kova_sched_edf_cancel(sched, task);
    if (wake && !local && !sched->sysmon && kova_completion_route(sched, task)) return;
    if (owner) {
        w = owner;
    } else if (!local) {
        size_t index = atomic_fetch_add_explicit(&sched->inject_cursor, 1,
                                                 memory_order_relaxed) % sched->num_workers;
        if (sched->policy) {
            const keel_sched_submit_view_t view = {
                .worker_count = (uint32_t)sched->num_workers, .default_target = (uint32_t)index,
                .sched_deadline_ns = task->sched_deadline_ns,
                .sched_priority = task->sched_priority, .sched_flags = task->sched_flags,
            };
            uint32_t target = kova_sched_policy_choose_target(sched, &view);
            if (target < sched->num_workers) index = target;
        }
        w = &sched->workers[index];
    }
    if ((!owner || owner == &sched->workers[w->index]) && kova_sched_sidecar(task)) {
        if (kova_fair_ingest(w, sl_item(task), keel_monotonic_now_ns()))
            kova_sched_idle_publish(sched, w, owner != NULL);
        else if (!kova_completion_route(sched, task))
            keel_rt_fatal_trap("no eligible worker for managed continuation");
        return;
    }
    if (!owner && sched->edf && kova_sched_edf_enqueue(w, task)) {
        kova_sched_idle_publish(sched, w, false);
        return;
    }
    if (!owner && local) {
        if (wake && w->dispatching && w->lifo_enabled && !sched->edf && !sched->sysmon) {
            if (!w->lifo_slot) {
                w->lifo_slot = sl_item(task);
                if (sched->num_workers == 1) ++w->local_publish_elided;
                return;
            }
            ready_task_t* prev = w->lifo_slot;
            w->lifo_slot = sl_item(task);
            kova_sl_wave2_stat_inc_lifo_evict();
            if (!kova_sched_deque_push(&w->deque, (uintptr_t)prev)) {
                kova_sched_mail_push(w, KEEL_MAIL_STEALABLE,
                                     (keel_sl_task_layout_t*)((uintptr_t)prev & ~SL_TAG));
            }
            kova_sched_idle_publish(sched, w, false);
            return;
        }
        ready_task_t* empty = NULL;
        bool placed_run_next = wake && atomic_compare_exchange_strong_explicit(
            &w->run_next, &empty, sl_item(task),
            memory_order_release, memory_order_relaxed);
        if (placed_run_next || kova_sched_deque_push(&w->deque, (uintptr_t)sl_item(task))) {
            /* VT-Opt 3: Elide idle notification only when the submitter is the
             * active owner worker, num_workers == 1, actively dispatching, and
             * placement succeeded via run_next release CAS. */
            if (placed_run_next && sched->num_workers == 1 && w->dispatching) {
                ++w->local_publish_elided;
            } else {
                kova_sched_idle_publish(sched, w, false);
            }
            return;
        }
    }
    kova_sched_mail_push(w, lane, task);
    /* The shared epoch must broadcast pinned work to reach its owner. */
    kova_sched_idle_publish(sched, w, owner != NULL);
}

void kova_ws_submit_batch(keel_ws_sched_t* pool, keel_sl_task_layout_t** tasks, size_t count) {
    if (!pool || !tasks || !count) return;
    ready_sched_t* sched = &pool->ready;
    ws_worker_t* cw = current_worker;
    bool local = cw && cw->sched == sched;
    bool need_shared_wake = false;
    ws_worker_t* shared_target = local ? cw : NULL;
    for (size_t i = 0; i < count; ++i) {
        keel_sl_task_layout_t* task = tasks[i];
        ws_worker_t* owner = (ws_worker_t*)(uintptr_t)task->run.pin;
        if (kova_sched_sidecar(task) || (owner && sched->edf)) {
            kova_ws_submit(pool, task, true);
            continue;
        }
        if (owner) {
            kova_sched_mail_push(owner, KEEL_MAIL_PINNED, task);
            kova_sched_idle_publish(sched, owner, true);
            continue;
        }
        if (sched->edf) {
            ws_worker_t* w = local ? cw : &sched->workers[
                atomic_fetch_add_explicit(&sched->inject_cursor, 1, memory_order_relaxed) % sched->num_workers];
            if (kova_sched_edf_enqueue(w, task)) {
                need_shared_wake = true;
                shared_target = w;
                continue;
            }
        }
        if (local) {
            if (count == 1u && cw->dispatching && cw->lifo_enabled && !cw->lifo_slot &&
                !sched->edf && !sched->sysmon) {
                cw->lifo_slot = sl_item(task);
                if (sched->num_workers == 1) ++cw->local_publish_elided;
                continue;
            }
            if (!kova_sched_deque_push(&cw->deque, (uintptr_t)sl_item(task))) {
                kova_sched_mail_push(cw, KEEL_MAIL_STEALABLE, task);
            }
            need_shared_wake = true;
            shared_target = cw;
        } else {
            size_t idx = atomic_fetch_add_explicit(&sched->inject_cursor, 1,
                                                   memory_order_relaxed) % sched->num_workers;
            ws_worker_t* w = &sched->workers[idx];
            kova_sched_mail_push(w, KEEL_MAIL_STEALABLE, task);
            need_shared_wake = true;
            if (!shared_target) shared_target = w;
        }
    }
    if (need_shared_wake) {
        kova_sched_idle_publish(sched, shared_target, false);
    }
}

/* Stackless timer owners publish the next deadline outside the admission
 * gate so workers can skip timer promotion when nothing is due. Zero denotes
 * an empty deadline queue and becomes the UINT64_MAX sentinel. */
void kova_ws_set_next_timer(keel_ws_sched_t* pool, uint64_t deadline_ns) {
    if (!pool) return;
    uint64_t val = deadline_ns ? deadline_ns : UINT64_MAX;
    uint64_t prev = atomic_exchange_explicit(&pool->ready.next_timer_ns,
                                             val, memory_order_acq_rel);
    if (val != prev && g_ticking_sched != &pool->ready) {
        atomic_fetch_add_explicit(&pool->ready.sl_timer_epoch, 1u, memory_order_release);
    }
}

static void record_max_u64(_Atomic uint64_t* slot, uint64_t val) {
    uint64_t cur = atomic_load_explicit(slot, memory_order_relaxed);
    while (val > cur) {
        if (atomic_compare_exchange_weak_explicit(slot, &cur, val,
                                                  memory_order_relaxed, memory_order_relaxed)) {
            break;
        }
    }
}

static size_t deque_free_slots(const ws_worker_t* worker) {
    uint32_t cap = (uint32_t)(worker->deque.mask + 1u);
    uint32_t depth = kova_sched_deque_depth((uintptr_t)&worker->deque);
    return depth < cap ? (size_t)(cap - depth) : 0u;
}

static void observe_transfer(ready_task_t* task, uint32_t from, uint32_t to, uint32_t ordinal, uint16_t method) {
    if (!task || !kova_obs_active()) return;
    uint16_t index = ((uintptr_t)task & SL_TAG)
        ? ((keel_sl_task_layout_t*)((uintptr_t)task & ~SL_TAG))->run.delivery : task->delivery;
    obs_transfer(index, from, to, ordinal, method);
}

static ready_task_t* take_mail_batch(ws_worker_t* thief, ws_worker_t* src) {
    size_t cap = (size_t)(thief->deque.mask + 1u);
    size_t half_cap = cap > 1u ? (cap / 2u) : 1u;
    size_t room = deque_free_slots(thief);
    size_t limit = 1u + room;
    if (limit > half_cap) limit = half_cap;
    if (limit > KOVA_MAIL_BATCH_MAX) limit = KOVA_MAIL_BATCH_MAX;
    keel_sl_task_layout_t* batch[KOVA_MAIL_BATCH_MAX];
    size_t n = kova_sched_mail_drain(src, KEEL_MAIL_STEALABLE, batch, limit);
    if (!n) return NULL;
    atomic_fetch_add_explicit(&thief->mail_drain_calls, 1u, memory_order_relaxed);
    atomic_fetch_add_explicit(&thief->mail_drain_items, n, memory_order_relaxed);
    record_max_u64(&thief->mail_drain_max, (uint64_t)n);
    bool redistributed = false;
    for (size_t i = 1; i < n; ++i) {
        if (thief != src) observe_transfer(sl_item(batch[i]), src->index, thief->index, i, 2);
        if (kova_sched_deque_push(&thief->deque, (uintptr_t)sl_item(batch[i]))) {
            redistributed = true;
        } else {
            kova_sched_mail_push(thief, KEEL_MAIL_STEALABLE, batch[i]);
            redistributed = true;
        }
    }
    if (redistributed) kova_sched_idle_publish(thief->sched, thief, false);
    return sl_item(batch[0]);
}

/* Amortized batch drain from global injection queue:
 *   n = min(cap / 2, max(1, global_len / W), KOVA_INJECT_BATCH_MAX) */
static ready_task_t* take_injection_batch(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    if (!atomic_load_explicit(&sched->injection.has_tasks, memory_order_acquire)) return NULL;
    size_t cap = (size_t)(worker->deque.mask + 1u);
    size_t half_cap = cap > 1u ? (cap / 2u) : 1u;
    size_t room = deque_free_slots(worker);
    size_t max_items = 1u + room;
    if (max_items > half_cap) max_items = half_cap;
    if (max_items > KOVA_INJECT_BATCH_MAX) max_items = KOVA_INJECT_BATCH_MAX;
    ready_task_t* batch[KOVA_INJECT_BATCH_MAX];
    size_t n = kova_sched_ready_pop_batch(&sched->injection, batch, max_items, sched->num_workers);
    if (!n) return NULL;
    bool redistributed = false;
    for (size_t i = 0; i < n; ++i) observe_transfer(batch[i], UINT32_MAX, worker->index, i, 3);
    for (size_t i = 1u; i < n; ++i) {
        if (kova_sched_deque_push(&worker->deque, (uintptr_t)batch[i])) {
            redistributed = true;
        } else {
            kova_sched_ready_push(&sched->injection, batch[i], false);
            redistributed = true;
        }
    }
    if (redistributed) kova_sched_publish_work_fast(sched, false);
    return batch[0];
}

static void worker_update_ewma_poll(ws_worker_t* worker) {
    uint64_t now = keel_monotonic_now_ns();
    if (worker->poll_window_start_ns && now > worker->poll_window_start_ns &&
        worker->poll_window_dispatches) {
        uint64_t avg_ns = (now - worker->poll_window_start_ns) / worker->poll_window_dispatches;
        if (!worker->ewma_dispatch_ns) {
            worker->ewma_dispatch_ns = avg_ns;
        } else {
            worker->ewma_dispatch_ns = (worker->ewma_dispatch_ns * 3u + avg_ns) >> 2;
        }
        uint64_t denom = worker->ewma_dispatch_ns ? worker->ewma_dispatch_ns : 1u;
        uint64_t next_iv = KOVA_GLOBAL_POLL_TARGET_NS / denom;
        if (next_iv < KOVA_GLOBAL_POLL_MIN) next_iv = KOVA_GLOBAL_POLL_MIN;
        if (next_iv > KOVA_GLOBAL_POLL_MAX) next_iv = KOVA_GLOBAL_POLL_MAX;
        worker->global_poll_interval = (uint32_t)next_iv;
    }
    worker->poll_window_start_ns = now;
    worker->poll_window_dispatches = 0u;
    worker->global_poll_countdown = worker->global_poll_interval
        ? worker->global_poll_interval : KOVA_GLOBAL_POLL_INIT;
}

static ready_task_t* take_pinned_mail(ws_worker_t* worker) {
    if (kova_ws_owner() != (uintptr_t)worker) return NULL;
    if (worker->pinned_count) {
        keel_sl_task_layout_t* task = worker->pinned_buf[worker->pinned_head];
        worker->pinned_buf[worker->pinned_head] = NULL;
        worker->pinned_head = (uint8_t)((worker->pinned_head + 1u) & (KOVA_MAIL_BATCH_MAX - 1u));
        --worker->pinned_count;
        return sl_item(task);
    }
    if (worker->sched->sysmon) {
        keel_sl_task_layout_t* task = kova_sched_mail_try_pop(worker, KEEL_MAIL_PINNED);
        if (!task) return NULL;
        atomic_fetch_add_explicit(&worker->mail_drain_calls, 1u, memory_order_relaxed);
        atomic_fetch_add_explicit(&worker->mail_drain_items, 1u, memory_order_relaxed);
        record_max_u64(&worker->mail_drain_max, 1u);
        return sl_item(task);
    }
    size_t n = kova_sched_mail_drain(worker, KEEL_MAIL_PINNED,
                                     worker->pinned_buf, KOVA_MAIL_BATCH_MAX);
    if (!n) return NULL;
    atomic_fetch_add_explicit(&worker->mail_drain_calls, 1u, memory_order_relaxed);
    atomic_fetch_add_explicit(&worker->mail_drain_items, n, memory_order_relaxed);
    record_max_u64(&worker->mail_drain_max, (uint64_t)n);
    keel_sl_task_layout_t* first = worker->pinned_buf[0];
    worker->pinned_buf[0] = NULL;
    worker->pinned_head = n > 1u ? 1u : 0u;
    worker->pinned_count = (uint8_t)(n - 1u);
    return sl_item(first);
}

static ready_task_t* worker_take_run_next(ws_worker_t* worker) {
    if (!atomic_load_explicit(&worker->run_next, memory_order_relaxed)) return NULL;
    return atomic_exchange_explicit(&worker->run_next, NULL, memory_order_acq_rel);
}

/* Leave native peers for available workers without letting a native
 * deque entry hide a continuation. Never publish to a foreign bottom. */
static ready_task_t* take_deque(ws_worker_t* worker, bool steal, bool native) {
    ready_task_t* task = (ready_task_t*)(steal ? kova_sched_deque_steal(&worker->deque)
                                               : kova_sched_deque_pop(&worker->deque));
    if (task && !native && !((uintptr_t)task & SL_TAG)) {
        kova_sched_ready_push(&worker->sched->injection, task, false);
        kova_sched_publish_work_fast(worker->sched, false);
        return NULL;
    }
    return task;
}

/* Bounded repeated single-item Chase-Lev steals:
 *   target = clamp(floor(avail / 2), 1, KOVA_STEAL_BATCH_MAX)
 * bounded by thief deque free capacity + 1 (the item executed immediately). */
static ready_task_t* steal_deque_batch(ws_worker_t* thief, ws_worker_t* victim, bool native) {
    uint32_t avail = kova_sched_deque_depth((uintptr_t)&victim->deque);
    ready_task_t* first = take_deque(victim, true, native);
    if (!first) return NULL;
    size_t target = avail > 1u ? (size_t)(avail / 2u) : 1u;
    if (target > KOVA_STEAL_BATCH_MAX) target = KOVA_STEAL_BATCH_MAX;
    if (thief->sched->policy && thief->sched->policy->batch_limit && avail > 1u) {
        const keel_sched_batch_view_t view = {
            .worker_count = (uint32_t)thief->sched->num_workers,
            .worker = (uint32_t)victim->index,
            .available = avail,
            .default_limit = (uint32_t)target,
        };
        uint32_t lim = kova_sched_policy_batch(thief->sched, &view);
        if (lim >= 1u && lim < target) target = lim;
    }
    size_t max_take = 1u + deque_free_slots(thief);
    if (target > max_take) target = max_take;

    size_t claimed = 1u;
    bool redistributed = false;
    while (claimed < target) {
        if (!kova_sched_deque_depth((uintptr_t)&victim->deque)) break;
        ready_task_t* extra = take_deque(victim, true, native);
        if (!extra) break;
        observe_transfer(extra, victim->index, thief->index, claimed, 1);
        if (!kova_sched_deque_push(&thief->deque, (uintptr_t)extra)) {
            if ((uintptr_t)extra & SL_TAG) {
                kova_sched_mail_push(thief, KEEL_MAIL_STEALABLE,
                                     (keel_sl_task_layout_t*)((uintptr_t)extra & ~SL_TAG));
            } else {
                kova_sched_ready_push(&thief->sched->injection, extra, false);
            }
            redistributed = true;
            ++claimed;
            break;
        }
        redistributed = true;
        ++claimed;
    }
    if (redistributed) kova_sched_idle_publish(thief->sched, thief, false);
    atomic_fetch_add_explicit(&thief->steal_batch_calls, 1u, memory_order_relaxed);
    atomic_fetch_add_explicit(&thief->steal_batch_items, claimed, memory_order_relaxed);
    record_max_u64(&thief->steal_batch_max, (uint64_t)claimed);
    return first;
}

static uint8_t* ingress_age(ws_worker_t* w, unsigned i) {
    return i == 0 ? &w->injection_age :
           i == 1 ? &w->stealable_mail_age : &w->pinned_mail_age;
}

unsigned kova_ingress_select(ws_worker_t* w, unsigned mask, bool native, bool age,
                             bool due, uint64_t now) {
    unsigned best = 3, oldest = 7;
    /* Reserved cleanup precedes opportunistic probes. Forced turns
     * still age and win even under continuous cleanup pressure. */
    if (age && w->sched && atomic_load_explicit(&w->sched->cleanup.has_tasks, memory_order_acquire))
        due = false;
    due |= now - w->last_ingress_service_ns >= 20000;
    for (unsigned k = 0; k < 3; ++k) {
        unsigned i = (w->ingress_cursor + k) % 3;
        if (!(mask & (1u << i))) continue;
        uint8_t* a = ingress_age(w, i);
        if (age && *a < UINT8_MAX) ++*a;
        if (!i && !native) continue;
        if (*a > oldest) {
            oldest = *a;
            best = i;
        } else if (due && best == 3) best = i;
    }
    return best;
}

void kova_ingress_served(ws_worker_t* w, unsigned source, uint64_t now) {
    *ingress_age(w, source) = 0;
    w->ingress_cursor = (uint8_t)((source + 1) % 3);
    w->last_ingress_service_ns = now;
    w->run_next_streak = 0;
}

static ready_task_t* poll_ingress(ws_worker_t* w, bool native, bool age, bool due) {
    unsigned mask = atomic_load_explicit(&w->sched->injection.has_tasks, memory_order_acquire);
    if (atomic_load_explicit(&w->has_mail[KEEL_MAIL_STEALABLE], memory_order_acquire)) mask |= 2;
    if (w->pinned_count || atomic_load_explicit(&w->has_mail[KEEL_MAIL_PINNED], memory_order_acquire))
        mask |= 4;
    if (!mask) return NULL;
    uint64_t now = keel_monotonic_now_ns();
    while (mask) {
        unsigned i = kova_ingress_select(w, mask, native, age, due, now);
        if (i == 3) break;
        ready_task_t* item = i == 0 ? take_injection_batch(w) :
                             i == 1 ? take_mail_batch(w, w) : take_pinned_mail(w);
        if (item) {
            kova_ingress_served(w, i, now);
            return item;
        }
        mask &= ~(1u << i);
        age = false;
        due = true;
    }
    return NULL;
}

static ready_task_t* worker_take(ws_worker_t* worker, bool* stolen, bool native,
                                 bool force_steal) {
    ready_sched_t* sched = worker->sched;
    kova_completion_drain(worker);
    ++worker->pops;
    bool global_due = false;
    if (KEEL_UNLIKELY(worker->global_poll_countdown <= 1u)) {
        global_due = true;
        worker_update_ewma_poll(worker);
    } else {
        --worker->global_poll_countdown;
    }
    /* Precise wakes outside dispatch occupy run_next. Reserve a turn
     * distinct from the ingress and oldest-deque turns even under load. */
    if ((worker->pops & 15) == 4) {
        ready_task_t* direct = worker_take_run_next(worker);
        if (direct) {
            ++worker->run_next_streak;
            return direct;
        }
    }
    /* Mail and injection batches leave unbound tasks on the deque. They
     * need a first poll to join a group even when managed work never drains. */
    if (worker->deque_due && kova_sched_deque_depth((uintptr_t)&worker->deque)) {
        ready_task_t* oldest = take_deque(worker, true, native);
        if (oldest) {
            worker->deque_due = false;
            worker->run_next_streak = 0;
            return oldest;
        }
    }
    /* Ingress may take this turn. Keep the debt through empty probes
     * and lost steals, and pay it before ingress on the next take. */
    if (!(worker->pops & 15)) worker->deque_due = true;
    ready_task_t* ingress = poll_ingress(worker, native, true, global_due || (worker->pops & 15) == 8);
    if (ingress) return ingress;
    ready_task_t* cleanup = native ? kova_sched_ready_pop(&sched->cleanup, true) : NULL;
    if (cleanup) return cleanup;
    if (native) {
        ready_task_t* managed = kova_fair_pick_now(worker, stolen);
        if (managed) return managed;
    }
    if (sched->edf) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_take(worker);
        if (task) return sl_item(task);
    }
    /* Bypass the direct slot periodically so injected, queued, and
     * expired work cannot be starved by a wake-handoff ping-pong. */
    bool fair = worker->run_next_streak >= 15;
    if (fair) worker->run_next_streak = 0;
    if (!fair) {
        ready_task_t* direct = worker_take_run_next(worker);
        if (direct) {
            ++worker->run_next_streak;
            return direct;
        }
        worker->run_next_streak = 0;
    }
    ready_task_t* task = fair ? poll_ingress(worker, native, false, true) : NULL;
    if (!task) task = take_deque(worker, false, native);
    if (!task) task = poll_ingress(worker, native, false, true);
    if (task) return task;
    /* The fair turn skipped the direct slot above; drain it before sleep. */
    task = worker_take_run_next(worker);
    if (task) return task;

    if (sched->num_workers <= 1u) return NULL;
    /* Throttle concurrent steal storms to max(1, W / 2). The mandatory
     * post-prepare final re-check sets force_steal=true so the last searcher
     * can never sleep while sibling work exists. */
    if (!force_steal && !kova_sched_idle_try_search(worker)) return NULL;

    size_t victim = worker->index;
    /* Rotate the starting point only. Every peer still gets one probe. */
    if (sched->policy && sched->num_workers > 1) {
        const keel_sched_steal_view_t view = {
            .worker_count = (uint32_t)sched->num_workers, .thief = (uint32_t)worker->index,
            .default_victim = (uint32_t)((victim + 1) % sched->num_workers),
        };
        uint32_t choice = kova_sched_policy_choose_victim(sched, &view);
        if (choice < sched->num_workers && choice != worker->index)
            victim = choice ? choice - 1 : sched->num_workers - 1;
    }
    for (size_t i = 1; i < sched->num_workers; ++i) {
        if (++victim == sched->num_workers) victim = 0;
        if (victim == worker->index) {
            if (++victim == sched->num_workers) victim = 0;
        }
        ws_worker_t* target = &sched->workers[victim];
        task = NULL;
        /* Ingest on behalf of the owner. Only movable lanes can be taken
         * here, and a managed continuation still needs a fair claim. */
        if (kova_completion_drain(target) && native) {
            task = kova_fair_pick_now(worker, stolen);
            if (task) return task;
        }
        uint16_t method = 4;
        if (sched->edf) {
            keel_sl_task_layout_t* edf_task = kova_sched_edf_try_steal(target);
            if (edf_task) task = sl_item(edf_task);
        }
        if (!task) { method = 1; task = steal_deque_batch(worker, target, native); }
        if (!task) { method = 2; task = take_mail_batch(worker, target); }
        if (!task) { method = 5; task = worker_take_run_next(target); }
        if (task) {
            observe_transfer(task, target->index, worker->index, 0, method);
            if ((uintptr_t)task & SL_TAG) kova_record_sl_steal();
            *stolen = true;
            return task;
        }
    }
    return NULL;
}

static void worker_count_dispatch(ws_worker_t* worker, bool stolen) {
    ++worker->poll_epoch;
    ++worker->poll_window_dispatches;
    atomic_fetch_add_explicit(&worker->dispatch_count, 1, memory_order_relaxed);
    if (stolen) atomic_fetch_add_explicit(&worker->sched->admission.steal_count, 1,
                                          memory_order_relaxed);
}

/* admission.gate pins the attached scheduler through timer promotion. */
static uint64_t tick_stackless_locked(ready_sched_t* sched) {
    if (!sched->stackless) return 0u;
    ready_sched_t* prev = g_ticking_sched;
    g_ticking_sched = sched;
    uint64_t ep = atomic_load_explicit(&sched->sl_timer_epoch, memory_order_acquire);
    uint64_t dl = sched->tick(sched->stackless, keel_monotonic_now_ns());
    g_ticking_sched = prev;
    if (atomic_load_explicit(&sched->sl_timer_epoch, memory_order_acquire) == ep) {
        atomic_store_explicit(&sched->sl_timer_next_ns, dl, memory_order_release);
        atomic_store_explicit(&sched->sl_timer_synced_epoch, ep, memory_order_release);
    }
    return dl;
}

/* Lock-free miss-path check for legacy stackless timers. Only acquires
 * admission.gate / S_GATE when timer state actually changed or a cached
 * legacy deadline is due. */
static uint64_t sync_stackless_timer(ready_sched_t* sched) {
    if (!atomic_load_explicit(&sched->sl_attached, memory_order_acquire)) return 0u;
    uint64_t ep = atomic_load_explicit(&sched->sl_timer_epoch, memory_order_acquire);
    uint64_t synced = atomic_load_explicit(&sched->sl_timer_synced_epoch, memory_order_acquire);
    if (KEEL_LIKELY(ep == synced)) {
        uint64_t cached = atomic_load_explicit(&sched->sl_timer_next_ns, memory_order_acquire);
        if (atomic_load_explicit(&sched->sl_timer_epoch, memory_order_acquire) == ep) {
            if (cached == 0u) return 0u;
            if (cached > keel_monotonic_now_ns()) return cached;
        }
    }
    keel_os_mutex_lock(&sched->admission.gate);
    uint64_t dl = tick_stackless_locked(sched);
    keel_os_mutex_unlock(&sched->admission.gate);
    return dl;
}

static uint64_t tick_worker_wheel(ws_worker_t* worker) {
    kova_timer_hooks_t* hooks = kova_worker_timer_hooks(worker);
    /* 1 denotes remote work which has yet to enter the timer heap. */
    if (hooks->dispatch_due &&
        atomic_load_explicit(&worker->precise.next_ns, memory_order_acquire) != UINT64_MAX)
        hooks->dispatch_due(worker, kova_sched_sample_wall());
    kova_timer_wheel_t* tw = worker->timer_wheel;
    if (!tw || !tw->initialized) return UINT64_MAX;
    uint64_t hint = kova_timer_wheel_next_deadline(tw);
    bool has_remote = atomic_load_explicit(&tw->remote_head, memory_order_acquire) != NULL;
    if (!tw->more_due && !has_remote && hint == UINT64_MAX) return UINT64_MAX;
    uint64_t now = kova_sched_sample_wall();
    if (tw->more_due || has_remote || hint <= now) {
        bool more_due = false;
        (void)kova_timer_wheel_tick_budgeted(tw, now, KOVA_TW_MAX_BATCHES_PER_TICK, &more_due);
        return more_due ? 0ULL : kova_timer_wheel_next_deadline(tw);
    }
    return hint;
}

#ifdef KOVA_RT_TEST_HOOKS
uint64_t kova_sched_test_tick_worker(ws_worker_t* w) {
    return tick_worker_wheel(w);
}
#endif

static uint64_t merge_deadlines(uint64_t sl_deadline, uint64_t tw_deadline) {
    if (tw_deadline == UINT64_MAX) return sl_deadline;
    if (!sl_deadline) return tw_deadline;
    return tw_deadline < sl_deadline ? tw_deadline : sl_deadline;
}

uint64_t kova_worker_deadline(ws_worker_t* w, uint64_t now, uint64_t deadline) {
    uint64_t precise = atomic_load_explicit(&w->precise.next_ns, memory_order_acquire);
    if (precise) deadline = merge_deadlines(deadline, precise);
    return merge_deadlines(deadline, kova_fair_next_refill(w, now));
}

static ready_task_t* worker_wait_for_work(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    bool stolen = false;
    for (;;) {
        bool timer_due = false;
        if ((worker->pops & 15) == 0) {
            uint64_t next_timer = atomic_load_explicit(&sched->next_timer_ns,
                                                        memory_order_acquire);
            if (next_timer != UINT64_MAX) timer_due = next_timer <= keel_monotonic_now_ns();
        }
        (void)tick_worker_wheel(worker);
        if (!timer_due) {
            ready_task_t* fast = worker_take(worker, &stolen, true, false);
            if (fast) {
                kova_sched_idle_leave_search_for_work(worker);
                worker_count_dispatch(worker, stolen);
                return fast;
            }
        }
        kova_sched_obs_boundary(&worker->obs);
        /* Zero-lock miss path: check atomic stopped, register in packed
         * idle_state (with mandatory seq_cst barrier & last-searcher transfer),
         * then re-check stopped, timers, global inject, and ALL sibling deques. */
        if (atomic_load_explicit(&sched->stopped, memory_order_acquire)) {
            kova_sched_idle_stop_searching(worker);
            return NULL;
        }
#ifdef KOVA_RT_TEST_HOOKS
        {
            kova_wave4b_hook_fn_t hook = atomic_load_explicit(&g_wave4b_pre_prepare_hook,
                                                              memory_order_acquire);
            if (hook) hook(worker);
        }
#endif
        uint32_t epoch = kova_sched_idle_prepare(worker);
        if (atomic_load_explicit(&sched->stopped, memory_order_acquire)) {
            (void)kova_sched_idle_take_was_last_searcher(worker);
            kova_sched_idle_cancel(worker);
            return NULL;
        }
        uint64_t deadline = sync_stackless_timer(sched);
        uint64_t tw_deadline = tick_worker_wheel(worker);
        /* P0 #3 + Wave 4B integration: never enter OS idle wait with a zero
         * re-tick deadline while budgeted wheel work remains pending (0 means
         * infinite wait in PAL), and preserve last-searcher handoff if
         * prepare() dropped the sole search token (1 -> 0). */
        if ((worker->timer_wheel && worker->timer_wheel->initialized &&
             worker->timer_wheel->more_due) ||
            tw_deadline == 0ULL) {
            bool last_searcher = kova_sched_idle_take_was_last_searcher(worker);
            (void)kova_sched_idle_cancel_for_loop(worker);
            if (last_searcher) {
                uint64_t s = kova_sched_idle_state_load(sched);
                if (KOVA_IDLE_SEARCHING(s) == 0u && KOVA_IDLE_SLEEPING(s) > 0u) {
                    kova_sched_idle_publish(sched, NULL, false);
                }
            }
            continue;
        }
        deadline = merge_deadlines(deadline, tw_deadline);
        ready_task_t* task = worker_take(worker, &stolen, true, true);
        if (!task) {
            /* Re-read both hints after prepare. An expired absolute
             * deadline already forces the park to return immediately. */
            deadline = kova_worker_deadline(worker, 0, deadline);
        }
        if (!task && !atomic_load_explicit(&worker->completion_inbox.pending, memory_order_acquire) &&
            !atomic_load_explicit(&sched->stopped, memory_order_acquire)) {
            atomic_fetch_add_explicit(&worker->idle_wait_count, 1, memory_order_relaxed);
            atomic_store_explicit(&worker->sleeping, true, memory_order_relaxed);
            kova_sched_idle_wait(worker, epoch, kova_sched_obs_wait_deadline(&worker->obs, deadline));
            atomic_store_explicit(&worker->sleeping, false, memory_order_relaxed);
        }
        bool last_searcher = kova_sched_idle_take_was_last_searcher(worker);
        (void)kova_sched_idle_cancel_for_loop(worker);
        if (task) {
            /* P0-1 fix: if prepare() dropped the sole search token (1 -> 0) and
             * our final probe found work (leaving potentially more work queued),
             * wake a replacement sleeper before dispatching. */
            if (last_searcher) {
                uint64_t s = kova_sched_idle_state_load(sched);
                if (KOVA_IDLE_SEARCHING(s) == 0u && KOVA_IDLE_SLEEPING(s) > 0u) {
                    kova_sched_idle_publish(sched, NULL, false);
                }
            }
            kova_sched_idle_leave_search_for_work(worker);
            worker_count_dispatch(worker, stolen);
            return task;
        }
    }
}

void kova_sched_worker_main(void* arg) {
    ws_worker_t* worker = arg;
    ready_sched_t* sched = worker->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    ++sched->started;
    kova_sched_publish_work_fast(sched, true);
    keel_os_mutex_unlock(&sched->admission.gate);

    keel_heartbeat_attach();
    current_worker = worker;
    kova_sl_set_inline_budget(&worker->inline_budget, &worker->inline_handoff);
    for (;;) {
        kova_sched_obs_boundary(&worker->obs);
        ready_task_t* task = worker_wait_for_work(worker);
        if (!task) break;
        worker->lifo_enabled = !((uintptr_t)task & SL_TAG) ? false : true;
        worker->lifo_streak = 0u;
        worker->inline_handoff = false;
        worker->inline_budget = (uint8_t)KOVA_COOP_BUDGET_INIT;
        worker->next_driver_check_ns = 0u;
        uint64_t chain_start = keel_monotonic_now_ns();
        for (;;) {
            /* Count occupied worker stacks, never queued jobs or reservations. */
            bool native = !((uintptr_t)task & SL_TAG);
            if (native) atomic_fetch_add_explicit(&sched->native_workers, 1, memory_order_relaxed);
            if (sched->sysmon) kova_sched_sysmon_progress(worker, true);
            worker->lifo_enabled = !native && (worker->lifo_streak < KOVA_MAX_LIFO_POLLS_PER_TICK);
            worker->dispatching = !native;
            kova_fair_dispatch(worker, &worker->obs, task);
            worker->dispatching = false;
            if (sched->sysmon) kova_sched_sysmon_progress(worker, false);
            if (native) atomic_fetch_sub_explicit(&sched->native_workers, 1, memory_order_relaxed);

            if (KEEL_LIKELY(!worker->lifo_slot)) break;
            if (atomic_load_explicit(&worker->completion_inbox.pending, memory_order_acquire)) {
                worker_flush_lifo_slot(worker);
                break;
            }
            bool need_service = !kova_lifo_budget(worker->lifo_streak, chain_start, keel_monotonic_now_ns()) ||
                                (worker->inline_budget == 0u) ||
                                (atomic_load_explicit(&sched->next_timer_ns, memory_order_relaxed) != UINT64_MAX);
            if (!need_service && worker->timer_wheel && worker->timer_wheel->initialized) {
                if (worker->timer_wheel->more_due) {
                    need_service = true;
                } else {
                    uint64_t tw_hint = kova_timer_wheel_next_deadline(worker->timer_wheel);
                    if (tw_hint != UINT64_MAX ||
                        atomic_load_explicit(&worker->timer_wheel->remote_head, memory_order_acquire) != NULL) {
                        if (!worker->next_driver_check_ns) {
                            worker->next_driver_check_ns = keel_monotonic_now_ns() + KOVA_DRIVER_CHECK_INTERVAL_NS;
                        }
                        uint64_t now = keel_monotonic_now_ns();
                        if (now >= tw_hint || now >= worker->next_driver_check_ns) {
                            need_service = true;
                        }
                    }
                }
            }
            if (need_service || !worker->lifo_enabled) {
                worker->lifo_enabled = false;
                worker_flush_lifo_slot(worker);
                break;
            }
            ready_task_t* ingress = poll_ingress(worker, true, true, false);
            if (ingress) {
                worker_flush_lifo_slot(worker);
                worker_count_dispatch(worker, false);
                worker->inline_handoff = false;
                task = ingress;
                continue;
            }
            task = worker->lifo_slot;
            worker->lifo_slot = NULL;
            ++worker->lifo_streak;
            ++worker->lifo_inline_dispatches;
            worker->inline_handoff = true;
            kova_sl_wave2_stat_inc_lifo_inline();
            worker_count_dispatch(worker, false);
        }
        worker->inline_handoff = false;
    }
    kova_sl_set_inline_budget(NULL, NULL);
    current_worker = NULL;
    keel_heartbeat_detach();
}

bool kova_ws_runs_here(keel_ws_sched_t* sched) {
    if (!sched) return false;
    ws_worker_t* cw = kova_sched_active_worker();
    if (cw && cw->sched == &sched->ready) return true;
    return kova_running_spare && kova_running_spare->monitor &&
           kova_running_spare->monitor->sched == &sched->ready;
}

uint64_t kova_ws_local_publish_elided(keel_ws_sched_t* pool) {
    if (!pool || !pool->ready.workers) return 0u;
    uint64_t total = 0u;
    for (size_t i = 0; i < pool->ready.num_workers; ++i) {
        total += pool->ready.workers[i].local_publish_elided;
    }
    return total;
}

/* The original admission owns this task until dispatch retires it. The
 * carrier has its own TLS and heartbeat and never drives owner-only queues. */
static void run_native_peer(void* arg) {
    ready_task_t* task = arg;
    keel_heartbeat_attach();
    kova_sched_dispatch_task(task->sched, NULL, task);
    keel_heartbeat_detach();
}

bool kova_os_sched_start(keel_os_thread_fn_t fn, void* arg);

static bool start_native_peer(ready_sched_t* sched, ready_task_t* task) {
    bool handed_off = false;
    task->handoff = &handed_off;
    if (!kova_os_sched_start(run_native_peer, task)) {
        task->handoff = NULL;
        kova_sched_ready_push(task->admission_lane ? &sched->cleanup : &sched->injection, task, true);
        kova_sched_publish_work_fast(sched, false);
        return false;
    }
    /* Give a short callback its turn through return, yield or park. Bound
     * the handoff as foreign blocking calls need not reach a runtime park.
     * Once signalled the task itself may already have been recycled. */
    uint64_t until = keel_monotonic_now_ns() + 1000000;
    keel_os_mutex_lock(&sched->admission.gate);
    while (!handed_off && keel_os_cond_wait(&sched->admission.drained, &sched->admission.gate, until)) {}
    if (!handed_off) task->handoff = NULL;
    keel_os_mutex_unlock(&sched->admission.gate);
    return true;
}

/* Local yields serialize native callbacks. On a work-stealing worker a
 * native peer may park waiting for the yielding callback to resume. */
bool kova_sched_help_one(void) {
    static KEEL_THREAD_LOCAL unsigned depth;
    ready_task_t* caller = kova_sched_current_ready_task();
    if (!caller) return false;
    if (!kova_sched_obs_running) {
        keel_os_mutex_lock(&caller->sched->admission.gate);
        kova_sched_finish_handoff_locked(caller);
        keel_os_mutex_unlock(&caller->sched->admission.gate);
        return false;
    }
    // A synchronous park can keep this worker out of the dispatch loop
    // indefinitely. Service snapshot requests even at the nesting limit.
    kova_sched_obs_boundary(kova_sched_obs_running);
    if (depth >= 16) return false;
    ready_sched_t* sched = caller->sched;
    ws_worker_t* worker = sched->local_obs ? NULL : current_worker;
    if (worker) {
        worker_flush_lifo_slot(worker);
        (void)tick_worker_wheel(worker);
        keel_os_mutex_lock(&sched->admission.gate);
        tick_stackless_locked(sched);
        keel_os_mutex_unlock(&sched->admission.gate);
    }
    bool stolen = false;
    bool saturated = atomic_load_explicit(&sched->native_workers, memory_order_relaxed) == sched->num_workers;
    ready_task_t* task = worker ? worker_take(worker, &stolen, saturated, false) : kova_sched_local_take(sched);
#ifdef KOVA_RT_TEST_HOOKS
    if (worker && !task) {
        kova_wave4b_hook_fn_t hook = atomic_load_explicit(&g_wave4b_help_one_miss_hook,
                                                          memory_order_acquire);
        if (hook) hook(worker);
    }
#endif
    if (worker) {
        /* P0-2 fix: always perform last-searcher handoff on both hit AND miss
         * so help_one() never silently drops the sole search token. */
        kova_sched_idle_leave_search_for_work(worker);
    }
    if (!task) {
        void* peer = atomic_load_explicit(&sched->local_peer, memory_order_acquire);
        return peer && sched->local_step(peer) > 0;
    }
    if ((worker || caller->park_committed) && !((uintptr_t)task & SL_TAG) && !task->owner_only) {
        if (worker) kova_fair_handoff(worker, task);
        if (!start_native_peer(sched, task)) return false;
        if (worker) worker_count_dispatch(worker, stolen);
        return true;
    }
    if (worker) worker_count_dispatch(worker, stolen);
    bool saved_lifo = worker ? worker->lifo_enabled : false;
    bool saved_disp = worker ? worker->dispatching : false;
    if (worker) {
        worker->lifo_enabled = false;
        worker->dispatching = false;
    }
    ++depth;
    if (worker) kova_fair_dispatch(worker, kova_sched_obs_running, task);
    else kova_sched_dispatch_task(sched, kova_sched_obs_running, task);
    --depth;
    if (worker) {
        worker_flush_lifo_slot(worker);
        worker->lifo_enabled = saved_lifo;
        worker->dispatching = saved_disp;
    }
    return true;
}
