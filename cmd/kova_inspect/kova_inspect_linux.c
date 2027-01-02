/* S-Digest & Wave A.5 (KOV-1314-ext / KOV-1326-ext):
 * Standalone external read-only postmortem CLI (`kova_inspect`).
 * Maps target SHM strictly with `PROT_READ` + `MAP_SHARED` and tear-free `SeqLock`,
 * emitting canonical `IncidentDigestV1` JSON with `completeness_contract`. */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "kova/runtime/rt_obs_stub.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

typedef struct {
    keel_obs_shm_fatal_v1_t fatal;
    keel_obs_shm_lock_edge_t edges[KEEL_OBS_MAX_LOCK_EDGES];
    uint64_t carrier_tasks[KEEL_OBS_MAX_CARRIERS];
    uint64_t carrier_zero_to[KEEL_OBS_MAX_CARRIERS];
    uint64_t carrier_empty_wake[KEEL_OBS_MAX_CARRIERS];
    uint64_t carrier_since_ns[KEEL_OBS_MAX_CARRIERS];
    uint32_t carrier_site[KEEL_OBS_MAX_CARRIERS];
    uint32_t carrier_active[KEEL_OBS_MAX_CARRIERS];
    uint32_t restart_gen;
    uint64_t write_cursor;
    uint64_t dropped_events;
    uint64_t alloc_active;
    uint64_t alloc_resident;
    uint64_t alloc_frag;
    uint64_t offheap_gap;
    uint32_t carrier_count;
    uint32_t lock_edge_count;
    uint32_t host_pressure_valid;
    uint32_t psi_cpu_bps;
    uint64_t nivcsw_delta;
} inspect_snapshot_t;

static inline void load_fatal_relaxed(const keel_obs_shm_fatal_v1_t* src,
                                      keel_obs_shm_fatal_v1_t* dst) {
    dst->valid = __atomic_load_n(&src->valid, __ATOMIC_RELAXED);
    dst->trap_kind = __atomic_load_n(&src->trap_kind, __ATOMIC_RELAXED);
    dst->site_id = __atomic_load_n(&src->site_id, __ATOMIC_RELAXED);
    dst->restart_gen = __atomic_load_n(&src->restart_gen, __ATOMIC_RELAXED);
    dst->mono_ns = __atomic_load_n(&src->mono_ns, __ATOMIC_RELAXED);
    dst->task_id_gen = __atomic_load_n(&src->task_id_gen, __ATOMIC_RELAXED);
    dst->lhs_val = __atomic_load_n(&src->lhs_val, __ATOMIC_RELAXED);
    dst->rhs_val = __atomic_load_n(&src->rhs_val, __ATOMIC_RELAXED);
    dst->build_id_fold32 = __atomic_load_n(&src->build_id_fold32, __ATOMIC_RELAXED);
    dst->active_site_id = __atomic_load_n(&src->active_site_id, __ATOMIC_RELAXED);
    dst->chaos_seed = __atomic_load_n(&src->chaos_seed, __ATOMIC_RELAXED);
    dst->transcript_hash = __atomic_load_n(&src->transcript_hash, __ATOMIC_RELAXED);
}

static inline void load_lock_edge_relaxed(const keel_obs_shm_lock_edge_t* src,
                                          keel_obs_shm_lock_edge_t* dst) {
    dst->valid = __atomic_load_n(&src->valid, __ATOMIC_RELAXED);
    dst->resource_id = __atomic_load_n(&src->resource_id, __ATOMIC_RELAXED);
    dst->hold_site_id = __atomic_load_n(&src->hold_site_id, __ATOMIC_RELAXED);
    dst->wait_site_id = __atomic_load_n(&src->wait_site_id, __ATOMIC_RELAXED);
    dst->owner_task_id_gen = __atomic_load_n(&src->owner_task_id_gen, __ATOMIC_RELAXED);
    dst->waiter_task_id_gen = __atomic_load_n(&src->waiter_task_id_gen, __ATOMIC_RELAXED);
}

static int detect_lock_cycle(const keel_obs_shm_lock_edge_t* edges, uint32_t count,
                             bool* out_self_reentrant, uint32_t* out_primary_site,
                             uint64_t* out_cycle_tasks, uint32_t* out_cycle_resources) {
    *out_self_reentrant = false;
    *out_primary_site = 0u;
    if (count > KEEL_OBS_MAX_LOCK_EDGES) count = KEEL_OBS_MAX_LOCK_EDGES;

    /* 1. Check O(1) same-task self-reentrant deadlock first */
    for (uint32_t i = 0; i < count; ++i) {
        if (!edges[i].valid || edges[i].waiter_task_id_gen == 0u) continue;
        if (edges[i].owner_task_id_gen == edges[i].waiter_task_id_gen) {
            *out_self_reentrant = true;
            *out_primary_site = edges[i].wait_site_id ? edges[i].wait_site_id : edges[i].hold_site_id;
            if (out_cycle_tasks) out_cycle_tasks[0] = edges[i].waiter_task_id_gen;
            if (out_cycle_resources) out_cycle_resources[0] = edges[i].resource_id;
            return 1;
        }
    }

    /* 2. Walk directed WaitTicket -> Owner graph to close multi-lock deadlock cycles (len >= 2) */
    for (uint32_t start = 0; start < count; ++start) {
        if (!edges[start].valid || edges[start].waiter_task_id_gen == 0u || edges[start].owner_task_id_gen == 0u) {
            continue;
        }
        uint64_t origin = edges[start].waiter_task_id_gen;
        uint64_t cur = edges[start].owner_task_id_gen;
        if (out_cycle_tasks) out_cycle_tasks[0] = origin;
        if (out_cycle_resources) out_cycle_resources[0] = edges[start].resource_id;
        uint32_t depth = 1u;
        while (depth < KEEL_OBS_MAX_LOCK_EDGES && cur != 0u) {
            uint64_t next_owner = 0u;
            uint32_t next_res = 0u;
            for (uint32_t j = 0; j < count; ++j) {
                if (edges[j].valid && edges[j].waiter_task_id_gen == cur) {
                    next_owner = edges[j].owner_task_id_gen;
                    next_res = edges[j].resource_id;
                    break;
                }
            }
            if (next_owner == 0u) break;
            if (out_cycle_tasks && depth < 8u) out_cycle_tasks[depth] = cur;
            if (out_cycle_resources && depth < 8u) out_cycle_resources[depth] = next_res;
            depth += 1u;
            if (next_owner == origin) {
                *out_primary_site = edges[start].wait_site_id ? edges[start].wait_site_id : edges[start].hold_site_id;
                return (int)depth;
            }
            cur = next_owner;
        }
    }
    return 0;
}

static const keel_obs_shm_payload_t* decode_layout(const void* mapping, size_t bytes,
                                                     const keel_boot_contract_header_v1_t** boot) {
    if (bytes >= sizeof(keel_obs_shm_header_t)) {
        const keel_obs_shm_header_t* hdr = mapping;
        if (__atomic_load_n(&hdr->magic, __ATOMIC_ACQUIRE) == KEEL_OBS_SHM_MAGIC &&
            (hdr->version == KEEL_OBS_SHM_VERSION_V2 || hdr->version == KEEL_OBS_SHM_VERSION_V1) &&
            hdr->boot.magic == KEEL_BOOT_CONTRACT_MAGIC_V1 &&
            hdr->boot.header_bytes == sizeof(hdr->boot)) {
            *boot = &hdr->boot;
            return &hdr->payload;
        }
    }
    const keel_obs_shm_payload_t* legacy = mapping;
    if (bytes >= sizeof(*legacy) &&
        __atomic_load_n(&legacy->magic, __ATOMIC_ACQUIRE) == KEEL_OBS_SHM_MAGIC &&
        legacy->version == KEEL_OBS_SHM_VERSION_V1)
        return legacy;
    return NULL;
}

int main(int argc, char** argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: kova_inspect <shm_file_path> [--now-mono-ns N]\n");
        return 2;
    }
    const char* shm_path = argv[1];
    uint64_t now_mono_ns = 0u;
    for (int i = 2; i + 1 < argc; ++i) {
        if (strcmp(argv[i], "--now-mono-ns") == 0) {
            now_mono_ns = strtoull(argv[i + 1], NULL, 10);
        }
    }

    int fd = open(shm_path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        printf("{\"schema\":\"kova.incident_digest.v1\",\"completeness_contract\":{\"seqlock_consistent\":false,\"attribution_permitted\":false,\"missing_reason\":\"open_failed\"},\"verdict\":\"unknown\"}\n");
        return 0;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)sizeof(keel_obs_shm_payload_t)) {
        close(fd);
        printf("{\"schema\":\"kova.incident_digest.v1\",\"completeness_contract\":{\"seqlock_consistent\":false,\"attribution_permitted\":false,\"missing_reason\":\"truncated_shm_header\"},\"verdict\":\"unknown\"}\n");
        return 0;
    }

    const void* map_ptr = mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (map_ptr == MAP_FAILED) {
        printf("{\"schema\":\"kova.incident_digest.v1\",\"completeness_contract\":{\"seqlock_consistent\":false,\"attribution_permitted\":false,\"missing_reason\":\"mmap_prot_read_failed\"},\"verdict\":\"unknown\"}\n");
        return 0;
    }

    const keel_boot_contract_header_v1_t* boot = NULL;
    const keel_obs_shm_payload_t* hdr = decode_layout(map_ptr, (size_t)st.st_size, &boot);
    if (!hdr) {
        munmap((void*)map_ptr, (size_t)st.st_size);
        puts("{\"schema\":\"kova.incident_digest.v1\",\"completeness_contract\":{\"magic_verified\":false,"
             "\"attribution_permitted\":false,\"missing_reason\":\"invalid_shm_layout\"},\"verdict\":\"unknown\"}");
        return 0;
    }
    const bool has_boot = boot != NULL;
    const keel_boot_contract_header_v1_t boot_snap = has_boot ? *boot : (keel_boot_contract_header_v1_t){0};
    const uint32_t wire_version = hdr->version;
    inspect_snapshot_t snap = {0};
    bool seqlock_ok = false;

    for (int attempt = 0; attempt < 16; ++attempt) {
        uint64_t s1 = atomic_load_explicit(&hdr->seqlock, memory_order_acquire);
        if ((s1 & 1ULL) != 0ULL) continue; /* odd seqlock -> writer mid-update (torn) */

        inspect_snapshot_t cand = {0};
        cand.restart_gen = __atomic_load_n(&hdr->restart_gen, __ATOMIC_RELAXED);
        cand.write_cursor = atomic_load_explicit(&hdr->write_cursor, memory_order_relaxed);
        cand.dropped_events = atomic_load_explicit(&hdr->dropped_events, memory_order_relaxed);
        cand.alloc_active = atomic_load_explicit(&hdr->allocator_active_bytes, memory_order_relaxed);
        cand.alloc_resident = atomic_load_explicit(&hdr->allocator_resident_bytes, memory_order_relaxed);
        cand.alloc_frag = atomic_load_explicit(&hdr->allocator_fragmentation_bytes, memory_order_relaxed);
        cand.offheap_gap = atomic_load_explicit(&hdr->unattributed_offheap_gap_bytes, memory_order_relaxed);
        cand.host_pressure_valid = __atomic_load_n(&hdr->host_pressure_valid, __ATOMIC_RELAXED);
        cand.psi_cpu_bps = __atomic_load_n(&hdr->psi_cpu_some_bps, __ATOMIC_RELAXED);
        cand.nivcsw_delta = __atomic_load_n(&hdr->ru_nivcsw_delta, __ATOMIC_RELAXED);

        uint32_t raw_carrier_count = __atomic_load_n(&hdr->carrier_count, __ATOMIC_RELAXED);
        cand.carrier_count = raw_carrier_count <= KEEL_OBS_MAX_CARRIERS ? raw_carrier_count : KEEL_OBS_MAX_CARRIERS;
        uint64_t edges = atomic_load_explicit(&hdr->edge_sequence, memory_order_acquire);
        uint32_t raw_lock_edge_count = __atomic_load_n(&hdr->lock_edge_count, __ATOMIC_RELAXED);
        cand.lock_edge_count = raw_lock_edge_count <= KEEL_OBS_MAX_LOCK_EDGES ? raw_lock_edge_count : KEEL_OBS_MAX_LOCK_EDGES;

        load_fatal_relaxed(&hdr->fatal_packet, &cand.fatal);
        for (uint32_t i = 0; i < cand.lock_edge_count; ++i) {
            load_lock_edge_relaxed(&hdr->lock_edges[i], &cand.edges[i]);
        }

        for (uint32_t c = 0; c < cand.carrier_count; ++c) {
            cand.carrier_since_ns[c] = atomic_load_explicit(&hdr->carriers[c].running_since_mono_ns, memory_order_relaxed);
            cand.carrier_tasks[c] = atomic_load_explicit(&hdr->carriers[c].tasks_polled_total, memory_order_relaxed);
            cand.carrier_zero_to[c] = atomic_load_explicit(&hdr->carriers[c].io_poll_zero_timeout_total, memory_order_relaxed);
            cand.carrier_empty_wake[c] = atomic_load_explicit(&hdr->carriers[c].io_poll_empty_wake_total, memory_order_relaxed);
            cand.carrier_site[c] = atomic_load_explicit(&hdr->carriers[c].last_site_id, memory_order_relaxed);
            cand.carrier_active[c] = atomic_load_explicit(&hdr->carriers[c].active_state, memory_order_relaxed);
        }

        atomic_thread_fence(memory_order_acquire);
        // A fatal signal can interrupt the edge writer permanently.
        if ((edges & 1) || edges != atomic_load_explicit(&hdr->edge_sequence, memory_order_relaxed))
            cand.lock_edge_count = 0;
        uint64_t s2 = atomic_load_explicit(&hdr->seqlock, memory_order_relaxed);
        if (s1 == s2 && (!cand.fatal.valid || cand.fatal.restart_gen == cand.restart_gen)) {
            snap = cand;
            seqlock_ok = true;
            break;
        }
    }

    munmap((void*)map_ptr, (size_t)st.st_size);

    bool has_carriers = snap.carrier_count > 0u;
    bool has_locks = snap.lock_edge_count > 0u;
    bool has_fatal = snap.fatal.valid != 0u;
    /* If ring overflow wiped events AND there is no direct state snapshot (no fatal, no locks, no carriers), refuse guessing! */
    bool decisive_intact = seqlock_ok && (has_fatal || has_locks || has_carriers) &&
                           !(snap.dropped_events > 0u && !has_fatal && !has_locks && !has_carriers);

    bool self_reentrant = false;
    uint32_t primary_site = 0u;
    uint64_t cycle_tasks[8] = {0};
    uint32_t cycle_res[8] = {0};
    int cycle_len = 0;
    uint64_t total_empty_spin = 0u;
    uint64_t total_tasks_polled = 0u;
    bool stalled_over_5ms = false;

    const char* verdict = "unknown";
    if (decisive_intact) {
        if (has_fatal && snap.fatal.trap_kind == KEEL_OBS_TRAP_INVARIANT_VIOLATION) {
            verdict = "invariant_fatal_violation";
            primary_site = snap.fatal.active_site_id ? snap.fatal.active_site_id : snap.fatal.site_id;
        } else if (has_fatal) {
            verdict = "fatal_trap_captured";
            primary_site = snap.fatal.site_id;
        } else {
            cycle_len = detect_lock_cycle(snap.edges, snap.lock_edge_count, &self_reentrant,
                                          &primary_site, cycle_tasks, cycle_res);
            for (uint32_t c = 0; c < snap.carrier_count; ++c) {
                uint64_t ep = snap.carrier_zero_to[c] + snap.carrier_empty_wake[c];
                total_empty_spin += ep;
                total_tasks_polled += snap.carrier_tasks[c];
                if (ep >= 64u && primary_site == 0u) primary_site = snap.carrier_site[c];
                if (snap.carrier_active[c] != 0u && snap.carrier_since_ns[c] > 0u &&
                    now_mono_ns > snap.carrier_since_ns[c] && (now_mono_ns - snap.carrier_since_ns[c]) >= 5000000ULL) {
                    stalled_over_5ms = true;
                    if (primary_site == 0u) primary_site = snap.carrier_site[c];
                }
            }

            if (self_reentrant) {
                verdict = "self_reentrant_deadlock";
            } else if (cycle_len >= 2) {
                verdict = "deadlock_cycle_detected";
            } else if (total_empty_spin >= 64u && (total_tasks_polled == 0u || total_empty_spin >= total_tasks_polled * 16u)) {
                verdict = "sub_5ms_empty_spin_livelock";
            } else if (stalled_over_5ms) {
                if (!snap.host_pressure_valid) {
                    /* Host pressure missing -> cannot safely distinguish user CPU stall from OS preemption! */
                    decisive_intact = false;
                    verdict = "unknown";
                } else if (snap.nivcsw_delta > 0u || snap.psi_cpu_bps >= 500u) {
                    verdict = "host_cpu_throttled";
                } else {
                    verdict = "reactor_stall_over_5ms";
                }
            } else {
                verdict = "healthy_running_snapshot";
            }
        }
    }

    printf("{\"schema\":\"kova.incident_digest.v1\","
           "\"wire_version\":%" PRIu32 ","
           "\"pid\":%" PRIu32 ","
           "\"restart_gen\":%" PRIu32 ","
           "\"boot_contract\":{\"present\":%s,\"opt_level\":%" PRIu32 ",\"boot_flags\":%" PRIu32 ",\"degraded_o0\":%s,\"quota_inversion\":%s},"
           "\"completeness_contract\":{\"seqlock_consistent\":%s,\"magic_verified\":true,"
           "\"committed_events\":%" PRIu64 ",\"ring_overflow_gap_events\":%" PRIu64 ","
           "\"has_carrier_heartbeats\":%s,\"has_lock_owner_table\":%s,\"has_host_pressure\":%s,"
           "\"attribution_permitted\":%s},"
           "\"verdict\":\"%s\","
           "\"primary_site_id\":%" PRIu32 ","
           "\"deadlock_cycle_len\":%d,"
           "\"cycle_task_0\":%" PRIu64 ",\"cycle_task_1\":%" PRIu64 ","
           "\"cycle_resource_0\":%" PRIu32 ",\"cycle_resource_1\":%" PRIu32 ","
           "\"empty_spin_polls\":%" PRIu64 ",\"tasks_polled_total\":%" PRIu64 ","
           "\"fatal_chaos_seed\":%" PRIu64 ",\"fatal_transcript_hash\":%" PRIu64 ","
           "\"allocator_active_bytes\":%" PRIu64 ",\"allocator_resident_bytes\":%" PRIu64 ","
           "\"allocator_fragmentation_bytes\":%" PRIu64 ",\"unattributed_offheap_gap_bytes\":%" PRIu64 "}\n",
           wire_version,
           boot_snap.pid,
           snap.restart_gen,
           has_boot ? "true" : "false",
           (uint32_t)boot_snap.opt_level,
           boot_snap.boot_flags,
           (boot_snap.boot_flags & KEEL_BOOT_FLAG_DEGRADED_OPT_O0) ? "true" : "false",
           (boot_snap.boot_flags & (KEEL_BOOT_FLAG_MEM_QUOTA_INVERSION | KEEL_BOOT_FLAG_FD_RLIMIT_INVERSION)) ? "true" : "false",
           seqlock_ok ? "true" : "false",
           snap.write_cursor,
           snap.dropped_events,
           has_carriers ? "true" : "false",
           has_locks ? "true" : "false",
           snap.host_pressure_valid ? "true" : "false",
           decisive_intact ? "true" : "false",
           verdict,
           primary_site,
           cycle_len,
           cycle_tasks[0], cycle_tasks[1],
           cycle_res[0], cycle_res[1],
           total_empty_spin, total_tasks_polled,
           (decisive_intact && has_fatal) ? snap.fatal.chaos_seed : UINT64_C(0),
           (decisive_intact && has_fatal) ? snap.fatal.transcript_hash : UINT64_C(0),
           snap.alloc_active, snap.alloc_resident,
           snap.alloc_frag, snap.offheap_gap);
    return 0;
}
