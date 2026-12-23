/* verify_cmd: python3 -B -m unittest -v tests/tooling/test_obs_ring_abi_parity.py tests/tooling/test_obs_zero_cost_asm_gate.py && python3 -B scripts/ci_obs_zero_cost_asm_gate.py && git diff --check */
#ifndef KOVA_RUNTIME_OBS_RING_H
#define KOVA_RUNTIME_OBS_RING_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#define KOVA_OBS_RING_STATIC_ASSERT static_assert
#define KOVA_OBS_RING_ALIGNOF(type) alignof(type)
#else
#include <stdalign.h>
#define KOVA_OBS_RING_STATIC_ASSERT _Static_assert
#define KOVA_OBS_RING_ALIGNOF(type) _Alignof(type)
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define KOVA_OBS_RING_HEADER_BYTES 128u
#define KOVA_OBS_RING_SLOT_BYTES 32u
#define KOVA_OBS_RING_DEFAULT_SLOTS 4096u
#define KOVA_OBS_RING_DEFAULT_BYTES (KOVA_OBS_RING_DEFAULT_SLOTS * KOVA_OBS_RING_SLOT_BYTES)
#define KOVA_OBS_RING_MAX_SLOTS 16384u
#define KOVA_OBS_RING_MAX_TOTAL_BYTES (4u * 1024u * 1024u)
#define KOVA_OBS_RING_MAX_WORKERS (KOVA_OBS_RING_MAX_TOTAL_BYTES / KOVA_OBS_RING_DEFAULT_BYTES)

typedef struct kova_obs_slot_v1 {
    uint64_t mono_ns;
    uint64_t task_id;
    uint64_t arg0;
    uint32_t arg1;
    uint16_t site_id;
    uint8_t kind;
    uint8_t aux;
} kova_obs_slot_v1_t;

KOVA_OBS_RING_STATIC_ASSERT(sizeof(kova_obs_slot_v1_t) == 32, "kova observation slot must be 32 bytes");
KOVA_OBS_RING_STATIC_ASSERT(KOVA_OBS_RING_ALIGNOF(kova_obs_slot_v1_t) == 8,
                            "kova observation slot must be 8-byte aligned");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, mono_ns) == 0, "mono_ns offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, task_id) == 8, "task_id offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, arg0) == 16, "arg0 offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, arg1) == 24, "arg1 offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, site_id) == 28, "site_id offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, kind) == 30, "kind offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_slot_v1_t, aux) == 31, "aux offset");

typedef struct kova_obs_ring_header_v1 {
    uint8_t magic[4];
    uint8_t abi_major;
    uint8_t abi_minor;
    uint16_t header_bytes;
    uint16_t machine;
    uint8_t build_id_kind;
    uint8_t build_id_len;
    uint32_t registry_version;
    uint64_t text_rva;
    uint8_t build_id[32];
    uint64_t ticks_per_second;
    uint64_t next_seq;
    uint64_t origin_ticks;
    uint64_t origin_unix_ns;
    uint8_t run_id[16];
    uint32_t worker_id;
    uint32_t slot_count;
    uint64_t dropped_events;
    uint16_t slot_bytes;
    uint16_t clock_kind;
    uint32_t flags;
} kova_obs_ring_header_v1_t;

KOVA_OBS_RING_STATIC_ASSERT(sizeof(kova_obs_ring_header_v1_t) == KOVA_OBS_RING_HEADER_BYTES,
                            "kova observation ring header must be 128 bytes");
KOVA_OBS_RING_STATIC_ASSERT(KOVA_OBS_RING_ALIGNOF(kova_obs_ring_header_v1_t) == 8,
                            "kova observation ring header must be 8-byte aligned");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, magic) == 0, "magic offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, abi_major) == 4, "abi_major offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, abi_minor) == 5, "abi_minor offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, header_bytes) == 6, "header_bytes offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, machine) == 8, "machine offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, build_id_kind) == 10, "build_id_kind offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, build_id_len) == 11, "build_id_len offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, registry_version) == 12,
                            "registry_version offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, text_rva) == 16, "text_rva offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, build_id) == 24, "build_id offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, ticks_per_second) == 56,
                            "ticks_per_second offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, next_seq) == 64, "next_seq offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, origin_ticks) == 72, "origin_ticks offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, origin_unix_ns) == 80,
                            "origin_unix_ns offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, run_id) == 88, "run_id offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, worker_id) == 104, "worker_id offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, slot_count) == 108, "slot_count offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, dropped_events) == 112,
                            "dropped_events offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, slot_bytes) == 120, "slot_bytes offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, clock_kind) == 122, "clock_kind offset");
KOVA_OBS_RING_STATIC_ASSERT(offsetof(kova_obs_ring_header_v1_t, flags) == 124, "flags offset");

typedef enum kova_obs_site_id_v1 {
    KOVA_OBS_SITE_ISLAND_CREATE = 1,
    KOVA_OBS_SITE_ISLAND_FREEZE = 2,
    KOVA_OBS_SITE_ISLAND_ADOPT = 3,
    KOVA_OBS_SITE_ISLAND_EVACUATE = 4,
    KOVA_OBS_SITE_ISLAND_CHUNK_SLOW = 5,
    KOVA_OBS_SITE_ISLAND_RELEASE = 6,
    KOVA_OBS_SITE_GC_SWEEP_BEGIN = 7,
    KOVA_OBS_SITE_GC_SWEEP_END = 8,
    KOVA_OBS_SITE_GC_PIN_DELAY = 9,
    KOVA_OBS_SITE_TASK_SPAWN = 10,
    KOVA_OBS_SITE_TASK_PARK = 11,
    KOVA_OBS_SITE_TASK_YIELD = 12,
    KOVA_OBS_SITE_TASK_SUSPEND = 13,
    KOVA_OBS_SITE_TASK_RESUME = 14,
    KOVA_OBS_SITE_TASK_STACKFUL_FALLBACK = 15,
    KOVA_OBS_SITE_TASK_COMPLETE = 16,
    KOVA_OBS_SITE_ISOLATE_FAULT = 17,
    KOVA_OBS_SITE_ISOLATE_DECISION = 18,
    KOVA_OBS_SITE_SCOPE_CANCEL = 19,
    KOVA_OBS_SITE_SCOPE_CANCEL_DELIVER = 20,
    KOVA_OBS_SITE_LOCK_CONTENDED = 21,
    KOVA_OBS_SITE_LOCK_ACQUIRE = 22,
    KOVA_OBS_SITE_LOCK_RELEASE = 23,
    KOVA_OBS_SITE_IO_SUBMIT = 24,
    KOVA_OBS_SITE_IO_CANCEL = 25,
    KOVA_OBS_SITE_IO_CANCEL_COMPLETE = 26,
    KOVA_OBS_SITE_IO_COMPLETE = 27,
    KOVA_OBS_SITE_IO_ORPHAN_CQE = 28,
    KOVA_OBS_SITE_TASK_UNPARK = 29,
    KOVA_OBS_SITE_TASK_DRAIN_WAIT = 30,
    KOVA_OBS_SITE_ARENA_CHUNK_BORROW = 31,
    KOVA_OBS_SITE_CHUNK_POOL_MISS = 32,
    KOVA_OBS_SITE_ARENA_ADAPTIVE_SHRINK = 33,
    KOVA_OBS_SITE_ARENA_RELEASE_OS = 34,
    KOVA_OBS_SITE_LEDGER_QUOTA_CROSS = 35,
    KOVA_OBS_SITE_ARENA_BLOAT_RETIRE = 36,
    KOVA_OBS_SITE_COUNT = 36
} kova_obs_site_id_v1_t;

KOVA_OBS_RING_STATIC_ASSERT(KOVA_OBS_RING_DEFAULT_BYTES == 128u * 1024u,
                            "default observation ring payload must be 128 KiB");
KOVA_OBS_RING_STATIC_ASSERT(KOVA_OBS_RING_MAX_TOTAL_BYTES == 4u * 1024u * 1024u,
                            "observation process cap must be 4 MiB");

#ifdef __cplusplus
}
#endif

#undef KOVA_OBS_RING_STATIC_ASSERT
#undef KOVA_OBS_RING_ALIGNOF

#endif
