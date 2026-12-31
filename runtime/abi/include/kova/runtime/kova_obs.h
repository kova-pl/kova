#ifndef KOVA_OBS_H
#define KOVA_OBS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
#define KOVA_OBS_ASSERT(expr, msg) _Static_assert(expr, msg)
#define KOVA_OBS_ALIGN8 _Alignas(8)
#define KOVA_OBS_ALIGNOF(type) _Alignof(type)
#else
#define KOVA_OBS_JOIN_(a,b) a##b
#define KOVA_OBS_JOIN(a,b) KOVA_OBS_JOIN_(a,b)
#define KOVA_OBS_ASSERT(expr, msg) typedef char KOVA_OBS_JOIN(KOVA_OBS_ASSERT_PREFIX, __LINE__)[(expr) ? 1 : -1]
#if defined(_MSC_VER)
#define KOVA_OBS_ALIGN8 __declspec(align(8))
#define KOVA_OBS_ALIGNOF(type) __alignof(type)
#elif defined(__GNUC__) || defined(__clang__)
#define KOVA_OBS_ALIGN8 __attribute__((aligned(8)))
#define KOVA_OBS_ALIGNOF(type) __alignof__(type)
#else
#define KOVA_OBS_ALIGN8
#define KOVA_OBS_ALIGNOF(type) offsetof(struct { char c; type value; }, value)
#endif
#endif

#define KOVA_OBS_ASSERT_PREFIX kova_obs_assert_
#define KOVA_OBS_RING_MAGIC "KOBS"
#define KOVA_OBS_ABI_MAJOR 2u
#define KOVA_OBS_ABI_MINOR 0u
#define KOVA_OBS_REGISTRY_VERSION 2u
// V2 file limits only. V3 negotiates its pool at startup.
#define KOVA_OBS_RING_DEFAULT_SLOTS 4092u
#define KOVA_OBS_RING_MAX_SLOTS 16384u
#define KOVA_OBS_RING_MAX_TOTAL_BYTES (4u * 1024u * 1024u)
#define KOVA_OBS_FLAG_FROZEN 1u
#define KOVA_OBS_CLOCK_MONOTONIC_NS 1u
#define KOVA_OBS_LOC_RVA_TAG 0x80000000u

typedef uint16_t kova_obs_event_kind_t;
enum {
    KOVA_OBS_EV_TIME_EPOCH = 0x0001,
    KOVA_OBS_EV_RING_FREEZE = 0x0002,
    KOVA_OBS_EV_POLL_BEGIN = 0x1001,
    KOVA_OBS_EV_POLL_END = 0x1002,
    KOVA_OBS_EV_TASK_PARK = 0x1003,
    KOVA_OBS_EV_TASK_UNPARK = 0x1004,
    KOVA_OBS_EV_CANCEL_ROOT = 0x1005,
    KOVA_OBS_EV_CANCEL_CASCADE = 0x1006,
    KOVA_OBS_EV_DRAIN_WAIT_BEGIN = 0x1007,
    KOVA_OBS_EV_DRAIN_WAIT_END = 0x1008,
    KOVA_OBS_EV_LOCK_CONTENDED = 0x1009,
    KOVA_OBS_EV_LOCK_ACQUIRE = 0x100a,
    KOVA_OBS_EV_LOCK_RELEASE = 0x100b,
    KOVA_OBS_EV_POLL_DURATION = 0x100c, // elapsed_ns, poll sequence
    KOVA_OBS_EV_ARENA_CHUNK_BORROW = 0x2001,
    KOVA_OBS_EV_CHUNK_POOL_MISS = 0x2002,
    KOVA_OBS_EV_ARENA_ADAPTIVE_SHRINK = 0x2003,
    KOVA_OBS_EV_ARENA_RELEASE_OS = 0x2004,
    KOVA_OBS_EV_LEDGER_QUOTA_CROSS = 0x2005,
    KOVA_OBS_EV_ARENA_BLOAT_RETIRE = 0x2006,
    KOVA_OBS_EV_IO_SUBMIT = 0x3001,
    KOVA_OBS_EV_IO_COMPLETE = 0x3002,
    KOVA_OBS_EV_IO_CANCEL = 0x3003,
    KOVA_OBS_EV_IO_ORPHAN_CQE = 0x3004,
    KOVA_OBS_EV_FAULT_TRAP = 0x4001,
    KOVA_OBS_EV_WATCHDOG_STALL = 0x4002,
    KOVA_OBS_EV_PROBE_HIT = 0x5001,
    // Compiler phases: 1 scan, 2 parse, 3 hir, 4 mono, 5 codegen, 6 link, 7 daemon_req.
    KOVA_OBS_EV_COMPILE_PHASE_BEGIN = 0x6001, // phase_id, unit_count
    KOVA_OBS_EV_COMPILE_PHASE_END = 0x6002, // phase_id, elapsed_ns
    KOVA_OBS_EV_COMPILE_CACHE_STAT = 0x6003, // hits, misses
    KOVA_OBS_EV_COMPILE_SLOW_UNIT = 0x6004, // unit_hash_or_id, elapsed_ns
    KOVA_OBS_EV_UI_FRAME_BEGIN = 0x7001, // frame_seq, budget_ns
    KOVA_OBS_EV_UI_FRAME_END = 0x7002, // frame_seq, elapsed_ns, flags bit 0 = jank
    KOVA_OBS_EV_UI_REACTIVE_FLUSH = 0x7003, // dirty_nodes, cascade_depth_or_ns
    KOVA_OBS_EV_UI_SCROLL_FALLBACK = 0x7004, // fallback_reason, damage_rect_count
    // Cache kinds: 1 paragraph, 2 atlas, 3 retained_paint.
    KOVA_OBS_EV_UI_CACHE_PRESSURE = 0x7005, // cache_kind, evicted_or_misses
    KOVA_OBS_EV_UI_FAST_REFRESH = 0x7006, // refresh_epoch, elapsed_ns
};

typedef enum {
    KOVA_OBS_BUILD_ID_UNKNOWN = 0,
    KOVA_OBS_BUILD_ID_ELF = 1,
    KOVA_OBS_BUILD_ID_MACHO = 2,
    KOVA_OBS_BUILD_ID_PE_RSDS = 3
} kova_obs_build_id_kind_t;

typedef enum {
    KOVA_OBS_MACHINE_UNKNOWN = 0,
    KOVA_OBS_MACHINE_AARCH64 = 1,
    KOVA_OBS_MACHINE_X86_64 = 2,
    KOVA_OBS_MACHINE_WASM32 = 3,
    KOVA_OBS_MACHINE_WASM64 = 4
} kova_obs_machine_t;

// Little-endian wire layout. next_seq counts fully published records.
// Deltas are relative to origin_ticks until TIME_EPOCH replaces it with arg0.
// loc_id is zero, a static compiler ID, or a tagged image-relative address.
typedef struct kova_obs_ring_header {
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
} kova_obs_ring_header_t;

KOVA_OBS_ASSERT(sizeof(kova_obs_ring_header_t) == 128, "ring_header size");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, magic) == 0, "magic");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, abi_major) == 4, "abi_major");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, abi_minor) == 5, "abi_minor");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, header_bytes) == 6, "header_bytes");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, machine) == 8, "machine");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, build_id_kind) == 10, "build_id_kind");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, build_id_len) == 11, "build_id_len");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, registry_version) == 12, "registry_version");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, text_rva) == 16, "text_rva");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, build_id) == 24, "build_id");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, ticks_per_second) == 56, "ticks_per_second");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, next_seq) == 64, "next_seq");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, origin_ticks) == 72, "origin_ticks");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, origin_unix_ns) == 80, "origin_unix_ns");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, run_id) == 88, "run_id");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, worker_id) == 104, "worker_id");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, slot_count) == 108, "slot_count");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, dropped_events) == 112, "dropped_events");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, slot_bytes) == 120, "slot_bytes");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, clock_kind) == 122, "clock_kind");
KOVA_OBS_ASSERT(offsetof(kova_obs_ring_header_t, flags) == 124, "flags");

typedef struct kova_obs_record {
    KOVA_OBS_ALIGN8 uint32_t delta_ticks;
    uint16_t event_kind;
    uint16_t flags;
    uint32_t task_id;
    uint32_t loc_id;
    uint64_t arg0;
    uint64_t arg1;
} kova_obs_record_t;

KOVA_OBS_ASSERT(sizeof(kova_obs_record_t) == 32, "record size");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, delta_ticks) == 0, "delta_ticks");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, event_kind) == 4, "event_kind");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, flags) == 6, "flags");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, task_id) == 8, "task_id");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, loc_id) == 12, "loc_id");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, arg0) == 16, "arg0");
KOVA_OBS_ASSERT(offsetof(kova_obs_record_t, arg1) == 24, "arg1");

KOVA_OBS_ASSERT(KOVA_OBS_ALIGNOF(kova_obs_record_t) == 8, "record alignment");
KOVA_OBS_ASSERT(sizeof(kova_obs_ring_header_t) + KOVA_OBS_RING_DEFAULT_SLOTS * sizeof(kova_obs_record_t)
                   == 128u * 1024u, "default ring budget");

#undef KOVA_OBS_ASSERT_PREFIX

typedef struct {
    uint32_t epoch, workers, flush_errors;
    uint64_t retained, dropped;
} kova_obs_freeze_summary_t;

// Caller supplies storage for the newest slots, returned oldest first.
typedef struct {
    kova_obs_record_t *slots;
    size_t capacity, count;
    kova_obs_ring_header_t header;
} kova_obs_decoded_snapshot_t;

// Init and shutdown require quiescent workers. Shutdown retains frozen files.
// Bind each worker ID to a single writer before emitting. A failed bind unbinds.
bool kova_obs_ring_init(uint64_t process_incarnation, const uint8_t run_id[16]);
void kova_obs_ring_shutdown(void);
const kova_obs_ring_header_t *kova_obs_ring_acquire_worker(uint32_t worker_id);
size_t kova_obs_ring_mapped_bytes(void);
const char *kova_obs_ring_worker_path(uint32_t worker_id);
uint32_t kova_obs_caller_rva(void);
uint32_t kova_obs_pc_to_loc_rva(uintptr_t pc);
void kova_obs_emit(uint16_t event_kind, uint16_t flags, uint32_t task_id, uint32_t loc_id,
                   uint64_t arg0, uint64_t arg1);
bool kova_obs_ring_is_frozen(void);
bool kova_obs_ring_freeze(uint32_t trigger_kind, uint64_t trigger_task_id, kova_obs_freeze_summary_t *out);
// A freeze persists a logical cut. Recording continues in a private segment.
// Read frozen files or quiescent workers only.
bool kova_obs_ring_dump_to_file(const char *path);
bool kova_obs_ring_decode_file(const char *path, kova_obs_decoded_snapshot_t *out);
bool kova_obs_ring_read_worker_snapshot(uint32_t worker_id, kova_obs_decoded_snapshot_t *out);
void kova_obs_ring_test_reset(void);
#endif
