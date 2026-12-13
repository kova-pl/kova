// The seed tools link before the Kova flight objects are available.
#if defined(__linux__)
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "../runtime/native/flight_recorder.h"
#include "../runtime/native/flight_watchdog_pal.h"
#include <stdlib.h>

uint32_t keel_obs_flight_boot_flags(uint8_t opt_level, bool shared, int64_t mem_max, int64_t mem_cap,
                                   int64_t cpu_quota, int64_t cpu_period, uint32_t carriers,
                                   uint64_t fd_limit, uint64_t min_fds) {
    uint32_t flags = 0;
    if (!opt_level) flags |= KEEL_BOOT_FLAG_DEGRADED_OPT_O0;
    if (!shared) flags |= KEEL_BOOT_FLAG_FALLBACK_MAP_PRIVATE;
    if (mem_max > 0 && mem_cap > mem_max) flags |= KEEL_BOOT_FLAG_MEM_QUOTA_INVERSION;
    if (fd_limit && min_fds > fd_limit) flags |= KEEL_BOOT_FLAG_FD_RLIMIT_INVERSION;
    if (cpu_quota > 0 && cpu_period > 0 && ((int64_t)carriers + 1) / 2 > 1 + (cpu_quota - 1) / cpu_period)
        flags |= KEEL_BOOT_FLAG_CPU_QUOTA_SUBCORE;
    return flags;
}

static uint64_t usage_delta(int64_t current, int64_t previous) {
    return current >= previous && previous >= 0 ? (uint64_t)(current - previous) : 0;
}

static unsigned classify(keel_flight_heartbeat_sample_t hb, uint64_t now, uint64_t last,
                         const keel_flight_pressure_t *pressure) {
    if (now > last && now - last > 50000000u) return 4u;
    if (!hb.active) return 0u;
    if (!hb.since || now <= hb.since || now - hb.since < 5000000u) return 1u;
    return atomic_load_explicit(&pressure->cpu_some_bps, memory_order_relaxed) >= 2500u ||
           atomic_load_explicit(&pressure->cpu_full_bps, memory_order_relaxed) >= 2500u ? 3u : 2u;
}

void keel_obs_flight_watchdog_run(const keel_obs_shm_header_t *header, uintptr_t address, uint32_t carriers,
                                  const keel_flight_watchdog_ops_t *ops, keel_flight_pressure_sample_t *sample,
                                  keel_flight_heartbeat_sample_t *heartbeat) {
    keel_flight_pressure_t *pressure = (void *)address;
    keel_flight_pressure_sample_t previous = {0};
    bool have_previous = false;
    uint64_t last_tick = ops->clock(), last_sample = 0;
    while (ops->wait_next()) {
        const uint64_t now = ops->clock();
        for (uint32_t i = 0; i < carriers; ++i) {
            _Atomic uint64_t *slot = (void *)ops->read_heartbeat(header, i, heartbeat);
            if (slot) atomic_store_explicit(slot, (heartbeat->sequence << 3) |
                classify(*heartbeat, now, last_tick, pressure), memory_order_release);
        }
        last_tick = now;
        if (now - last_sample < 500000000u) continue;
        const bool have_usage = ops->sample_pressure(sample);
        const bool delta = have_usage && have_previous;
        const uint64_t seq = atomic_load_explicit(&pressure->sequence, memory_order_relaxed);
        atomic_store_explicit(&pressure->sequence, seq + 1u, memory_order_relaxed);
        atomic_thread_fence(memory_order_release);
#define SAVE(field, value) atomic_store_explicit(&pressure->field, value, memory_order_relaxed)
        SAVE(cpu_quota_us, sample->cpu_quota);
        SAVE(cpu_period_us, sample->cpu_period);
        SAVE(mem_max_bytes, sample->mem_max);
        SAVE(nivcsw_delta, delta ? usage_delta(sample->nivcsw, previous.nivcsw) : 0);
        SAVE(majflt_delta, delta ? usage_delta(sample->majflt, previous.majflt) : 0);
        SAVE(minflt_delta, delta ? usage_delta(sample->minflt, previous.minflt) : 0);
        SAVE(cpu_some_bps, sample->cpu_some);
        SAVE(io_full_bps, sample->io_full);
        SAVE(available, sample->available);
        SAVE(cpu_full_bps, sample->cpu_full);
#undef SAVE
        atomic_store_explicit(&pressure->sequence, seq + 2u, memory_order_release);
        previous = *sample;
        have_previous = have_usage;
        last_sample = now;
    }
}

void keel_obs_flight_update_edges(uint32_t *count, keel_obs_shm_lock_edge_t *edges,
                                 const void **locks, const void *lock,
                                 const keel_obs_shm_lock_edge_t *edge, uint32_t capacity) {
    uint32_t i = 0;
    if (edge->owner_task_id_gen) {
        while (i < *count && edges[i].waiter_task_id_gen != edge->waiter_task_id_gen) ++i;
        if (i < capacity) {
            edges[i] = *edge;
            locks[i] = lock;
            if (i == *count) ++*count;
        }
    } else {
        while (i < *count) {
            if (locks[i] == lock && (!edge->waiter_task_id_gen || edges[i].waiter_task_id_gen == edge->waiter_task_id_gen)) {
                const uint32_t last = --*count;
                edges[i] = edges[last];
                locks[i] = locks[last];
            } else {
                ++i;
            }
        }
    }
}

bool keel_obs_flight_update_mutex_owner(flight_mutex_owner_t** owners, const void* lock,
                                        uint64_t task, keel_flight_mutex_action_t action,
                                        keel_obs_shm_lock_edge_t* edge) {
    uintptr_t address = (uintptr_t)lock;
    flight_mutex_owner_t** link = &owners[((address >> 4) ^ (address >> 12)) % 64];
    while (*link && (*link)->lock != lock) link = &(*link)->next;
    if (action == KEEL_FLIGHT_MUTEX_ACQUIRE) {
        if (!*link) {
            *link = malloc(sizeof(**link));
            if (*link) **link = (flight_mutex_owner_t){.lock = lock};
        }
        if (*link) (*link)->task = task;
        return false;
    }
    if (!*link) return false;
    if (action == KEEL_FLIGHT_MUTEX_RELEASE) {
        flight_mutex_owner_t* owner = *link;
        *link = owner->next;
        free(owner);
        *edge = (keel_obs_shm_lock_edge_t){0};
    } else {
        *edge = (keel_obs_shm_lock_edge_t){.valid = 1u, .resource_id = (uint32_t)(address ^ (address >> 32)),
            .owner_task_id_gen = action == KEEL_FLIGHT_MUTEX_WAIT ? (*link)->task : 0, .waiter_task_id_gen = task};
    }
    return true;
}

void keel_obs_flight_allocator_totals(const uint64_t *active, const uint64_t *resident, size_t count,
                                      _Atomic uint64_t *published) {
    uint64_t active_sum = 0, resident_sum = 0;
    for (size_t i = 0; i < count; ++i) {
        if (active) active_sum += active[i];
        if (resident) resident_sum += resident[i];
    }
    keel_obs_shm_header_t *header = (void *)((char *)published -
                                           offsetof(keel_obs_shm_header_t, allocator_active_bytes));
    atomic_store_explicit(&header->allocator_active_bytes, active_sum, memory_order_relaxed);
    atomic_store_explicit(&header->allocator_resident_bytes, resident_sum, memory_order_relaxed);
    atomic_store_explicit(&header->allocator_fragmentation_bytes,
                          resident_sum > active_sum ? resident_sum - active_sum : 0, memory_order_release);
}
#endif
