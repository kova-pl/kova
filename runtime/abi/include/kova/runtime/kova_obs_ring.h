#ifndef KOVA_OBS_RING_H
#define KOVA_OBS_RING_H

#include <keel/runtime/rt_obs_stub.h>
#include <stdatomic.h>

#define KOVA_OBS_RING_DEFAULT_SLOTS 4096u
#define KOVA_OBS_RING_MAX_SLOTS 16384u
#define KOVA_OBS_RING_MAX_TOTAL_BYTES (4u * 1024u * 1024u)
#define KOVA_OBS_RING_MAGIC "KOVOBS01"
#define KOVA_OBS_RING_VERSION 1u

typedef enum {
    KOVA_OBS_SITE_ISLAND_CREATE = KEEL_OBS_ISLAND_CREATE,
    KOVA_OBS_SITE_ISLAND_FREEZE = KEEL_OBS_ISLAND_FREEZE,
    KOVA_OBS_SITE_ISLAND_ADOPT = KEEL_OBS_ISLAND_ADOPT,
    KOVA_OBS_SITE_ISLAND_EVACUATE = KEEL_OBS_ISLAND_EVACUATE,
    KOVA_OBS_SITE_ISLAND_CHUNK_SLOW = KEEL_OBS_ISLAND_CHUNK_SLOW,
    KOVA_OBS_SITE_ISLAND_RELEASE = KEEL_OBS_ISLAND_RELEASE,
    KOVA_OBS_SITE_GC_SWEEP_BEGIN = KEEL_OBS_GC_SWEEP_BEGIN,
    KOVA_OBS_SITE_GC_SWEEP_END = KEEL_OBS_GC_SWEEP_END,
    KOVA_OBS_SITE_GC_PIN_DELAY = KEEL_OBS_GC_PIN_DELAY,
    KOVA_OBS_SITE_TASK_SPAWN = KEEL_OBS_TASK_SPAWN,
    KOVA_OBS_SITE_TASK_PARK = KEEL_OBS_TASK_PARK,
    KOVA_OBS_SITE_TASK_YIELD = KEEL_OBS_TASK_YIELD,
    KOVA_OBS_SITE_TASK_SUSPEND = KEEL_OBS_TASK_SUSPEND,
    KOVA_OBS_SITE_TASK_RESUME = KEEL_OBS_TASK_RESUME,
    KOVA_OBS_SITE_TASK_STACKFUL_FALLBACK = KEEL_OBS_TASK_STACKFUL_FALLBACK,
    KOVA_OBS_SITE_TASK_COMPLETE = KEEL_OBS_TASK_COMPLETE,
    KOVA_OBS_SITE_ISOLATE_FAULT = KEEL_OBS_ISOLATE_FAULT,
    KOVA_OBS_SITE_ISOLATE_DECISION = KEEL_OBS_ISOLATE_DECISION,
    KOVA_OBS_SITE_SCOPE_CANCEL = KEEL_OBS_SCOPE_CANCEL,
    KOVA_OBS_SITE_SCOPE_CANCEL_DELIVER = KEEL_OBS_SCOPE_CANCEL_DELIVER,
    KOVA_OBS_SITE_LOCK_CONTENDED = KEEL_OBS_LOCK_CONTENDED,
    KOVA_OBS_SITE_LOCK_ACQUIRE = KEEL_OBS_LOCK_ACQUIRE,
    KOVA_OBS_SITE_LOCK_RELEASE = KEEL_OBS_LOCK_RELEASE,
    KOVA_OBS_SITE_IO_SUBMIT = KEEL_OBS_IO_SUBMIT,
    KOVA_OBS_SITE_IO_CANCEL = KEEL_OBS_IO_CANCEL,
    KOVA_OBS_SITE_IO_CANCEL_COMPLETE = KEEL_OBS_IO_CANCEL_COMPLETE,
    KOVA_OBS_SITE_IO_COMPLETE = KEEL_OBS_IO_COMPLETE,
    KOVA_OBS_SITE_IO_ORPHAN_CQE = KEEL_OBS_IO_ORPHAN_CQE,
    KOVA_OBS_SITE_TASK_UNPARK = 29,
    KOVA_OBS_SITE_TASK_DRAIN_WAIT = 30,
    KOVA_OBS_SITE_ARENA_CHUNK_BORROW = 31,
    KOVA_OBS_SITE_CHUNK_POOL_MISS = 32,
    KOVA_OBS_SITE_ARENA_ADAPTIVE_SHRINK = 33,
    KOVA_OBS_SITE_ARENA_RELEASE_OS = 34,
    KOVA_OBS_SITE_LEDGER_QUOTA_CROSS = 35,
    KOVA_OBS_SITE_ARENA_BLOAT_RETIRE = 36
} kova_obs_site_id_t;

typedef enum {
    KOVA_OBS_KIND_POLL_BEGIN = 1,
    KOVA_OBS_KIND_POLL_END,
    KOVA_OBS_KIND_PARK,
    KOVA_OBS_KIND_UNPARK,
    KOVA_OBS_KIND_CANCEL_ROOT,
    KOVA_OBS_KIND_CANCEL_CASCADE,
    KOVA_OBS_KIND_DRAIN_WAIT_BEGIN,
    KOVA_OBS_KIND_DRAIN_WAIT_END,
    KOVA_OBS_KIND_ARENA_CHUNK_BORROW = 31,
    KOVA_OBS_KIND_CHUNK_POOL_MISS,
    KOVA_OBS_KIND_ARENA_ADAPTIVE_SHRINK,
    KOVA_OBS_KIND_ARENA_RELEASE_OS,
    KOVA_OBS_KIND_LEDGER_QUOTA_CROSS,
    KOVA_OBS_KIND_ARENA_BLOAT_RETIRE
} kova_obs_kind_t;

#define KOVA_OBS_AUX_NONE 0u
#define KOVA_OBS_AUX_OVERFLOW 0x80u
#define KOVA_OBS_UNAVAILABLE_REQUEST_TAG 1u
#define KOVA_OBS_UNAVAILABLE_GENERATION 2u
#define KOVA_OBS_UNAVAILABLE_FIELD2 4u

typedef struct kova_obs_slot_v1 {
    _Alignas(8) uint64_t mono_ns;
    uint64_t task_id;
    uint64_t arg0; // wait object, waker, group or (arena_id << 32) | ledger_id
    uint32_t arg1; // wait/cancel generation, poll sequence or bytes
    uint16_t site_id;
    uint8_t kind;
    uint8_t aux;
} kova_obs_slot_v1_t;

_Static_assert(sizeof(kova_obs_slot_v1_t) == 32, "slot size");
_Static_assert(_Alignof(kova_obs_slot_v1_t) == 8, "slot alignment");
_Static_assert(offsetof(kova_obs_slot_v1_t, mono_ns) == 0, "mono_ns");
_Static_assert(offsetof(kova_obs_slot_v1_t, task_id) == 8, "task_id");
_Static_assert(offsetof(kova_obs_slot_v1_t, arg0) == 16, "arg0");
_Static_assert(offsetof(kova_obs_slot_v1_t, arg1) == 24, "arg1");
_Static_assert(offsetof(kova_obs_slot_v1_t, site_id) == 28, "site_id");
_Static_assert(offsetof(kova_obs_slot_v1_t, kind) == 30, "kind");
_Static_assert(offsetof(kova_obs_slot_v1_t, aux) == 31, "aux");

// Little-endian file layout. Slots follow the two cache lines directly.
typedef struct {
    _Alignas(64) char magic[8];
    uint32_t version, worker_id;
    uint64_t process_incarnation;
    uint8_t build_id[32];
    uint32_t slot_capacity;
    _Alignas(64) _Atomic(uint64_t) publish_seq;
    _Atomic(uint64_t) dropped;
    _Atomic(uint32_t) frozen_epoch;
    uint32_t trigger_kind;
    uint64_t trigger_task_id, frozen_seq;
} kova_obs_worker_ring_hdr_t;

_Static_assert(sizeof(kova_obs_worker_ring_hdr_t) == 128, "header size");
_Static_assert(_Alignof(kova_obs_worker_ring_hdr_t) == 64, "header alignment");
_Static_assert(offsetof(kova_obs_worker_ring_hdr_t, publish_seq) == 64, "publication");

typedef struct {
    uint32_t epoch, workers, flush_errors;
    uint64_t retained, dropped;
} kova_obs_freeze_summary_t;

// Caller supplies storage for the newest slots, returned oldest first.
typedef struct {
    kova_obs_slot_v1_t *slots;
    size_t capacity, count;
    kova_obs_worker_ring_hdr_t header;
} kova_obs_decoded_snapshot_t;

// Init and shutdown require quiescent workers. Shutdown retains frozen files.
// Bind each worker ID to a single writer before emitting. A failed bind unbinds.
bool kova_obs_ring_init(uint64_t process_incarnation, const uint8_t build_id[32]);
void kova_obs_ring_shutdown(void);
const kova_obs_worker_ring_hdr_t *kova_obs_ring_acquire_worker(uint32_t worker_id);
size_t kova_obs_ring_mapped_bytes(void);
const char *kova_obs_ring_worker_path(uint32_t worker_id);
void kova_obs_emit_slot(uint16_t site_id, uint8_t kind, uint8_t aux, uint64_t task_id, uint64_t arg0,
                        uint32_t arg1);
bool kova_obs_ring_freeze(uint32_t trigger_kind, uint64_t trigger_task_id, kova_obs_freeze_summary_t *out);
// Read frozen files or quiescent workers only.
bool kova_obs_ring_decode_file(const char *path, kova_obs_decoded_snapshot_t *out);
bool kova_obs_ring_read_worker_snapshot(uint32_t worker_id, kova_obs_decoded_snapshot_t *out);
void kova_obs_ring_test_reset(void);
void kova_obs_slot_expand_v1(const kova_obs_slot_v1_t *slot, const kova_obs_worker_ring_hdr_t *hdr,
                             keel_obs_event_rec_t *out, uint32_t *unavailable_mask);
#endif
