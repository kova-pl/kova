#ifndef KEEL_RT_OBS_STUB_H
#define KEEL_RT_OBS_STUB_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#include <atomic>
#define KEEL_OBS_ATOMIC(T) std::atomic<T>
#define KEEL_OBS_STATIC_ASSERT static_assert
extern "C" {
#else
#define KEEL_OBS_STATIC_ASSERT _Static_assert
#include <stdalign.h>
#define KEEL_OBS_ATOMIC(T) _Atomic(T)
#endif
#define KEEL_OBS_WIRE_MAGIC 0x53424F4Bu
#define KEEL_OBS_WIRE_VERSION 1u
#define KEEL_OBS_WIRE_MAX_PAYLOAD 65536u
/* Opt-in OpenLease request flag and mutually exclusive success reply flags. */
#define KEEL_OBS_WIRE_LEASE_ADMISSION 0x100u
#define KEEL_OBS_WIRE_LEASE_FRESH 0x200u
#define KEEL_OBS_WIRE_LEASE_REPLAYED 0x400u

#define KEEL_OBS_PRED_MAX 32u
#define KEEL_OBS_FIELD_COUNT 3u

typedef enum {
    KEEL_OBS_OP_GET_MANIFEST = 1,
    KEEL_OBS_OP_OVERVIEW = 2,
    KEEL_OBS_OP_OPEN_LEASE = 3,
    KEEL_OBS_OP_DRILL_DOWN = 4,
    KEEL_OBS_OP_CAUSAL_SLICE = 5,
    KEEL_OBS_OP_CLOSE_LEASE = 6,
    KEEL_OBS_OP_POLL_RING = 7
} keel_obs_opcode_t;

typedef enum {
    KEEL_OBS_OK = 0,
    KEEL_OBS_PARTIAL = 1,
    KEEL_OBS_UNAVAILABLE = 2,
    KEEL_OBS_DENIED = 3,
    KEEL_OBS_EXPIRED = 4,
    KEEL_OBS_BAD_REQUEST = 5,
    KEEL_OBS_BREAKER_OPEN = 6
} keel_obs_status_t;

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
typedef enum {
    KEEL_OBS_MEM_RECLAIM_L0,
    KEEL_OBS_MEM_RECLAIM_L1,
    KEEL_OBS_MEM_RECLAIM_L2,
} keel_obs_mem_reclaim_level_t;

/* Trusted, in-process owner operation. L0 releases shared and owner-local
 * idle chunks. L1 is reserved and returns KEEL_OBS_UNAVAILABLE. L2 requests
 * sticky cancellation of the current task through its cleanup chain.
 * Pass NULL for the reserved argument. */
keel_obs_status_t keel_obs_mem_reclaim(keel_obs_mem_reclaim_level_t level, void* reserved);
#endif

typedef enum {
    KEEL_OBS_CLOSED = 0,
    KEEL_OBS_DEGRADED = 1,
    KEEL_OBS_OPEN = 2,
    KEEL_OBS_HALF_OPEN = 3
} keel_obs_breaker_state_t;

typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t opcode;
    uint32_t payload_len;
    uint32_t flags;
    uint64_t request_id;
    uint32_t status;
    uint32_t crc32;
} keel_obs_wire_hdr_t;

typedef enum {
    KEEL_OBS_PRED_NOP = 0,
    KEEL_OBS_PRED_LOAD_FIELD = 1,
    KEEL_OBS_PRED_CONST_I64 = 2,
    KEEL_OBS_PRED_EQ = 3,
    KEEL_OBS_PRED_NE = 4,
    KEEL_OBS_PRED_LT = 5,
    KEEL_OBS_PRED_LE = 6,
    KEEL_OBS_PRED_GT = 7,
    KEEL_OBS_PRED_GE = 8,
    KEEL_OBS_PRED_AND = 9,
    KEEL_OBS_PRED_OR = 10,
    KEEL_OBS_PRED_NOT = 11,
    KEEL_OBS_PRED_BITAND = 12,
    KEEL_OBS_PRED_RET = 13
} keel_obs_pred_opcode_t;

typedef struct {
    uint8_t op;
    uint8_t dst;
    uint8_t src0;
    uint8_t src1;
    uint32_t field_idx;
    int64_t imm;
} keel_obs_pred_insn_t;

typedef struct {
    uint64_t mono_ns;
    uint64_t entity_id;
    uint64_t request_tag;
    uint32_t generation;
    uint32_t site_id;
    uint32_t worker_id;
    uint16_t event_kind;
    uint16_t flags;
    int64_t fields[KEEL_OBS_FIELD_COUNT];
} keel_obs_event_rec_t;

#define KEEL_OBS_ENTITY_WIRE_BYTES 68u
/* The wire record ends at async_sites. Native tail padding is skipped. */
typedef struct {
    uint64_t entity_id;
    uint64_t since_mono_ns;
    uint64_t wait_target_id;
    uint32_t generation;
    uint32_t wait_target_gen;
    uint32_t last_site_id;
    uint16_t entity_kind;
    uint16_t wait_kind;
    uint32_t worker_id;
    uint32_t epoch;
    uint32_t async_depth;
    uint32_t async_sites[4];
} keel_obs_entity_snap_t;

typedef struct {
    int64_t values[KEEL_OBS_FIELD_COUNT];
} keel_obs_scalars_t;

/* The C runtime no longer exports a predicate VM ABI. Callers use the pure
 * Kova implementation in `rt.obs.pred_vm`; the stub evaluates plans internally. */

/* Wire structs use native little-endian layout on the supported targets. Computes
 * the frame CRC with the header's crc32 bytes treated as zero. */
uint32_t keel_obs_wire_crc32(const keel_obs_wire_hdr_t *header, const void *payload);

#define KEEL_OBS_MAX_POOL_BYTES (8u * 1024u * 1024u)
#define KEEL_OBS_MAX_LEASE_KEYS 1024u
#define KEEL_OBS_TIER0_COUNT 28u
#define KEEL_OBS_PAGE_MAX 16u
#define KEEL_OBS_BUILD_ID_BYTES 32u
#define KEEL_OBS_TOKEN_BYTES 32u

/* Tier-0 IDs and event kinds share the same stable numbering. */
typedef enum {
    KEEL_OBS_ISLAND_CREATE = 1,
    KEEL_OBS_ISLAND_FREEZE,
    KEEL_OBS_ISLAND_ADOPT,
    KEEL_OBS_ISLAND_EVACUATE,
    KEEL_OBS_ISLAND_CHUNK_SLOW,
    KEEL_OBS_ISLAND_RELEASE,
    KEEL_OBS_GC_SWEEP_BEGIN,
    KEEL_OBS_GC_SWEEP_END,
    KEEL_OBS_GC_PIN_DELAY,
    KEEL_OBS_TASK_SPAWN,
    KEEL_OBS_TASK_PARK,
    KEEL_OBS_TASK_YIELD,
    KEEL_OBS_TASK_SUSPEND,
    KEEL_OBS_TASK_RESUME,
    KEEL_OBS_TASK_STACKFUL_FALLBACK,
    KEEL_OBS_TASK_COMPLETE,
    KEEL_OBS_ISOLATE_FAULT,
    KEEL_OBS_ISOLATE_DECISION,
    KEEL_OBS_SCOPE_CANCEL,
    KEEL_OBS_SCOPE_CANCEL_DELIVER,
    KEEL_OBS_LOCK_CONTENDED,
    KEEL_OBS_LOCK_ACQUIRE,
    KEEL_OBS_LOCK_RELEASE,
    KEEL_OBS_IO_SUBMIT,
    KEEL_OBS_IO_CANCEL,
    KEEL_OBS_IO_CANCEL_COMPLETE,
    KEEL_OBS_IO_COMPLETE,
    KEEL_OBS_IO_ORPHAN_CQE
} keel_obs_site_id_t;

typedef struct {
    uint32_t site_id;
    uint16_t event_kind;
    uint8_t allowed_field_mask;
    uint8_t sensitive_mask;
} keel_obs_tier0_site_t;

extern const keel_obs_tier0_site_t keel_obs_tier0_sites[KEEL_OBS_TIER0_COUNT];

typedef struct {
    uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES];
    uint8_t token[KEEL_OBS_TOKEN_BYTES];
} keel_obs_auth_t;

typedef struct {
    keel_obs_auth_t auth;
    uint8_t idempotency_key[16];
    uint64_t ttl_ns;
    uint32_t site_id;
    uint32_t count;
    keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX];
} keel_obs_open_req_t;

/* Extended scalar leases use the same 96-byte prefix. Flags and function_id
 * are zero. FNV-1a-64 covers build_id[32], cost[0..56) and count instructions.
 * The instance token authenticates the request separately. */
#define KOVA_PROBE_COST_MAGIC UINT32_C(0x4252504b)
typedef struct {
    uint32_t magic;
    uint16_t version, bytes;
    uint32_t site_id, function_id;
    uint32_t max_instructions, max_field_reads, max_traversal_nodes, max_bytes_read;
    uint16_t max_call_depth, max_stack_bytes, vm_instruction_count, flags;
    uint64_t allowed_fields, sensitive_fields, plan_fingerprint;
} kova_probe_cost_v1_t;

typedef struct {
    keel_obs_auth_t auth;
    uint8_t idempotency_key[16];
    uint64_t ttl_ns;
    uint32_t site_id, count;
    kova_probe_cost_v1_t cost;
    keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX];
} keel_obs_open_v1_t;

typedef struct {
    uint64_t lease_id;
    uint64_t expires_mono_ns;
} keel_obs_lease_t;

typedef struct {
    keel_obs_auth_t auth;
    uint64_t lease_id;
    uint32_t worker_id;
    uint32_t limit;
} keel_obs_poll_req_t;

typedef struct {
    keel_obs_auth_t auth;
    uint64_t lease_id;
} keel_obs_close_req_t;

typedef struct {
    uint64_t cooldown_until_ns;
    uint64_t disabled_gen;
    uint32_t breaker_state;
    uint32_t worker_count;
} keel_obs_overview_t;

typedef struct {
    uint32_t count;
    uint32_t dropped; /* Cumulative since this lease opened on this worker. */
    keel_obs_event_rec_t records[KEEL_OBS_PAGE_MAX];
} keel_obs_page_t;

typedef enum {
    KEEL_OBS_READ_MORE, /* Unread records remain and another page can make progress. */
    KEEL_OBS_READ_DONE, /* The page reached the sampled write high-water mark. */
    KEEL_OBS_READ_BUDGET_EXHAUSTED /* Too few units for the attempt or to continue reading. */
} keel_obs_read_state_t;

/* Sequences start at zero for each lease and worker. Before consuming the page,
 * the readable records occupy [oldest_readable_seq, write_high_water_seq).
 * The exclusive write high-water mark and cumulative ring-full drops come from
 * the same producer publication. Drops do not consume sequence numbers. */
typedef struct {
    uint64_t oldest_readable_seq;
    uint64_t write_high_water_seq;
    uint32_t dropped;
    keel_obs_read_state_t state;
} keel_obs_read_window_t;

typedef struct {
    keel_obs_read_window_t window;
    uint32_t count;
    keel_obs_event_rec_t records[KEEL_OBS_PAGE_MAX];
} keel_obs_read_page_t;

/* Opt in to a window reply by appending LE u32 KEEL_OBS_POLL_WINDOW to
 * keel_obs_poll_req_t. The OK payload is LE oldest/head (u64), dropped,
 * state and count (u32), then count event records with no prefix padding.
 * The unextended request retains the legacy reply. */
#define KEEL_OBS_POLL_WINDOW 1u
#define KEEL_OBS_READ_PAGE_WIRE_PREFIX 28u

typedef struct {
    uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES];
    keel_obs_tier0_site_t sites[KEEL_OBS_TIER0_COUNT];
} keel_obs_manifest_t;

#define KEEL_OBS_SNAPSHOT_WORKERS 16u
#define KEEL_OBS_SNAPSHOT_PAGES 4u
#define KEEL_OBS_SNAPSHOT_CAP (32u + 2u * KEEL_OBS_BUILD_ID_BYTES + \
    24u * KEEL_OBS_SNAPSHOT_WORKERS + KEEL_OBS_PAGE_MAX * KEEL_OBS_ENTITY_WIRE_BYTES)

typedef struct {
    uint64_t start_mono_ns, end_mono_ns, dropped;
    uint16_t shards, entities, events, build_id_bytes;
} keel_obs_evidence_header_t;

enum {
    KEEL_OBS_SHARD_IN_SYSTEMSTACK = 1u,
    KEEL_OBS_SHARD_STALE = 2u,
    KEEL_OBS_SHARD_MISSED_SLOTS = 4u,
};

typedef struct {
    uint32_t worker_id, epoch;
    uint64_t running_since_mono_ns;
    uint32_t last_site_id, flags;
} keel_obs_shard_wire_t;

typedef struct {
    keel_obs_auth_t auth;
    uint64_t lease_id;
    uint64_t entity_or_tag;
    uint32_t generation;
} keel_obs_snapshot_req_t;

/* Authenticated Overview extension. Start with COV3, a new nonzero epoch,
 * first_worker=cursor=0. Continue with PAG3 and the exact next cursor.
 * Each cursor is consumed once. A final zero cursor ends this generation.
 * This describes native lease rings only, independently of legacy SHM. */
#define KEEL_OBS_COV3 UINT32_C(0x33564f43)
#define KEEL_OBS_PAG3 UINT32_C(0x33474150)
typedef struct {
    keel_obs_auth_t auth;
    uint32_t magic;
    uint16_t version, flags;
    uint64_t capture_epoch;
    uint32_t first_worker, requested_workers;
    uint64_t cursor;
} keel_obs_coverage_req_t;

typedef struct {
    uint32_t worker_id, lease_generation;
    uint64_t first_seq, end_seq;
    uint32_t dropped, flags;
} keel_obs_ring_coverage_t;

enum { KEEL_OBS_COVERAGE_ACTIVE = 1u, KEEL_OBS_COVERAGE_EXHAUSTED = 2u };

typedef struct {
    uint32_t magic;
    uint16_t version, partial;
    uint64_t capture_epoch, page_generation, next_cursor;
    uint32_t expected_workers, count;
    keel_obs_ring_coverage_t rows[KEEL_OBS_PAGE_MAX];
} keel_obs_coverage_page_t;

typedef union {
    keel_obs_coverage_req_t coverage;
    keel_obs_coverage_page_t coverage_page;
    keel_obs_auth_t auth;
    keel_obs_open_req_t open;
    keel_obs_open_v1_t open_v1;
    keel_obs_poll_req_t poll;
    keel_obs_close_req_t close;
    keel_obs_lease_t lease;
    keel_obs_overview_t overview;
    keel_obs_page_t page;
    keel_obs_manifest_t manifest;
    keel_obs_snapshot_req_t snapshot;
    uint8_t evidence[KEEL_OBS_SNAPSHOT_CAP];
} keel_obs_payload_t;

typedef struct keel_obs_stub keel_obs_stub_t;
typedef uint64_t (*keel_obs_clock_fn)(void *ctx);
typedef keel_obs_status_t (*keel_obs_snapshot_fn)(void *ctx, uint16_t opcode, uint64_t entity_or_tag,
    uint32_t generation, const uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES], uint8_t *out, uint32_t *length);

typedef struct {
    keel_obs_auth_t auth; /* Raw build ID, zero-padded, and a random instance token. */
    size_t pool_bytes; /* Zero selects the 8 MiB default cap. */
    uint32_t worker_count;
    uint32_t ring_capacity; /* Power of two, in records per worker. */
    uint32_t attempts_per_worker;
    uint32_t page_units_per_worker;
    uint32_t probe_units; /* Total across workers and both types of work. */
    uint32_t soft_pressure;
    uint32_t hard_pressure;
    uint64_t max_ttl_ns;
    uint64_t budget_window_ns; /* Minimum time between ordinary reservations. */
    uint64_t cooldown_ns;
    uint64_t probe_window_ns;
    keel_obs_clock_fn clock; /* Thread-safe monotonic nanoseconds, or NULL on POSIX. */
    void *clock_ctx;
    uint32_t peer_uid; /* Expected kernel UID when configured. */
    bool peer_uid_configured; /* Otherwise use the effective UID at init. */
    keel_obs_snapshot_fn snapshot; /* Optional bounded scheduler query, on the control thread. */
    void *snapshot_ctx;
} keel_obs_config_t;

typedef enum {
    KEEL_OBS_EMIT_INACTIVE,
    KEEL_OBS_EMIT_FILTERED,
    KEEL_OBS_EMIT_RECORDED,
    KEEL_OBS_EMIT_DROPPED,
    KEEL_OBS_EMIT_THROTTLED
} keel_obs_emit_result_t;

/* POSIX reserves the full ring budget at init with untouched anonymous pages,
 * so lease admission performs no malloc/mmap; reclaimed pages are released
 * with madvise. Other platforms allocate rings lazily at admission. Each
 * worker index has one owner. Serialize control calls (request,
 * health, listen, serve_once) on one control thread. Destroy only after all
 * control and worker calls have stopped. */
keel_obs_stub_t *keel_obs_init(const keel_obs_config_t *config);
void keel_obs_destroy(keel_obs_stub_t *stub);
void keel_obs_worker_tick(keel_obs_stub_t *stub, uint32_t worker_id);
keel_obs_emit_result_t keel_obs_emit(keel_obs_stub_t *stub, uint32_t worker_id,
                                     keel_obs_event_rec_t event);
/* Tick and emit a generation-1 event with {tag, worker, 1} fields. Reject
 * out-of-range worker IDs instead of aliasing another producer. */
keel_obs_emit_result_t keel_obs_emit_tagged(keel_obs_stub_t *stub, int64_t worker,
                                           int64_t tag, uint32_t site_id);

/* Supply an independent deployment pressure sample each health window.
 * Exhausted worker slices add to the sample. Socket requests cannot supply it. */
keel_obs_breaker_state_t keel_obs_health(keel_obs_stub_t *stub, uint32_t pressure);

/* Request and response payloads share a buffer. Wire flags and request status
 * are zero except for the opt-in lease admission flags. GET_MANIFEST takes no payload. OVERVIEW takes auth. OPEN_LEASE
 * takes the prefix through count and exactly count instructions. CLOSE_LEASE
 * and POLL_RING take their respective requests. DRILL_DOWN and CAUSAL_SLICE
 * take a lease and identity or request tag. A poll advances the worker ring
 * by a bounded page. Each page attempt and each record returned costs one unit
 * from that worker's page slice. A legacy poll with zero remaining units
 * yields PARTIAL with no payload.
 *
 * One detailed lease at a time. Keys are retained for the instance lifetime
 * (up to KEEL_OBS_MAX_LEASE_KEYS) and never reactivated. A duplicate live key
 * returns the original lease. A retired key returns EXPIRED with the original
 * lease. HALF_OPEN admits one probe for the configured duration, with all its
 * work and ring access confined to worker 0. Its requested TTL must cover
 * that window. */
keel_obs_status_t keel_obs_request(keel_obs_stub_t *stub, uint16_t opcode,
                                    keel_obs_payload_t *payload, uint32_t *len);

/* Listen on a new pathname in a deployment-owned private directory. One
 * credential-checked request/reply per connection. Serve once accepts from
 * the nonblocking listener and bounds I/O on the accepted socket. Returns -1
 * on I/O failure, credential rejection or unsupported platform. */
int keel_obs_listen(keel_obs_stub_t *stub, const char *path);
int keel_obs_serve_once(keel_obs_stub_t *stub);

/* Client-side UDS operations borrow a pinned deployment directory FD. The
 * directory must be owned by root or the effective UID and resist group and
 * other writes. Name is a single basename for a mode-0600 socket. On Linux,
 * both calls require "/proc/self/fd/<directory_fd>/<name>" plus its terminating
 * NUL to fit in sockaddr_un.sun_path. */
typedef struct {
    uint64_t device;
    uint64_t inode;
    uint64_t owner_uid;
} keel_obs_uds_identity_t;

bool keel_obs_uds_identify(int directory_fd, const char *name,
                           keel_obs_uds_identity_t *identity);

/* Exchange one complete wire frame under a single monotonic deadline. Verify
 * the expected socket identity around the exchange and the connected peer's
 * UID before sending. Release the exchange's descriptors on deferred thread
 * cancellation. Return the validated reply size, or zero on failure (including
 * unsupported platforms). Reply bytes are valid only on success. */
size_t keel_obs_uds_exchange(int directory_fd, const char *name,
                             const keel_obs_uds_identity_t *identity, uint32_t timeout_ms,
                             const void *request, size_t request_size,
                             void *reply, size_t reply_capacity);


/* ============================================================================
 * v0.5.x Unified Observability Extensions (R-Boot, W-Err, R-Spin, R-Frag,
 * R-Holder SHM Lock Edges, S-SubBucket & IncidentDigestV1 OOB Contract)
 * ============================================================================ */
#define KEEL_OBS_SHM_VERSION_V1 1u
#define KEEL_OBS_SHM_VERSION_V2 2u
#define KEEL_OBS_SHM_MAGIC 0x4B4F5653484D3031ULL /* "KOVSHM01" */
#define KEEL_BOOT_CONTRACT_MAGIC_V1 0x4B4F56424F4F5431ULL /* "KOVBOOT1" */
#define KEEL_OBS_RECOVERY_POSTMORTEM_SHM 1u
#define KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT 2u
#define KEEL_OBS_TRAP_ARITH_OVERFLOW 101u
#define KEEL_OBS_TRAP_INVARIANT_VIOLATION 102u
#define KEEL_OBS_TRAP_SIGABRT 103u

#define KEEL_BOOT_FLAG_DEGRADED_OPT_O0 (1u << 0)
#define KEEL_BOOT_FLAG_MEM_QUOTA_INVERSION (1u << 1)
#define KEEL_BOOT_FLAG_FD_RLIMIT_INVERSION (1u << 2)
#define KEEL_BOOT_FLAG_CPU_QUOTA_SUBCORE (1u << 3)
#define KEEL_BOOT_FLAG_FALLBACK_MAP_PRIVATE (1u << 4)

#define KEEL_OBS_MAX_CARRIERS 16u
#define KEEL_OBS_MAX_LOCK_EDGES 32u
#define KEEL_OBS_SUB_BUCKETS 16u
#define KEEL_OBS_SHM_EVENT_SLOTS 4096u

/* W-Err (KOV-1319-ext): Fixed 16-byte SiteID[4] scalar breadcrumb ring. */
typedef struct keel_err_breadcrumbs_16b {
    uint32_t sites[4];
} keel_err_breadcrumbs_16b_t;
KEEL_OBS_STATIC_ASSERT(sizeof(keel_err_breadcrumbs_16b_t) == 16, "W-Err SiteID[4] ring must be 16B");

/* R-Boot (KOV-1314-ext): Exact 512-byte BootContractHeaderV1 for second-0 -O0 & quota self-check. */
typedef struct keel_boot_contract_header_v1 {
    uint64_t magic;
    uint32_t header_bytes;
    uint32_t boot_flags;
    uint32_t pid;
    uint32_t euid;
    uint8_t opt_level;
    uint8_t lto_mode;
    uint8_t sanitizer_mask;
    uint8_t recovery_class;
    uint32_t build_id_fold32;
    uint64_t site_table_hash;
    uint64_t boot_mono_ns;
    uint64_t shm_mapped_bytes;
    int64_t cgroup_mem_max_bytes;
    int64_t configured_mem_cap_bytes;
    int64_t cgroup_cpu_quota_us;
    int64_t cgroup_cpu_period_us;
    uint32_t configured_carrier_threads;
    uint32_t thp_enabled;
    uint64_t rlimit_nofile_soft;
    uint64_t required_min_fds;
    uint8_t reserved_pad[512 - 112];
} keel_boot_contract_header_v1_t;
KEEL_OBS_STATIC_ASSERT(sizeof(keel_boot_contract_header_v1_t) == 512, "BootContractHeaderV1 must be 512B");

/* R-Spin (KOV-1315-ext): 128-byte dual-cache-line isolated CarrierHeartbeatSlot.
 * Updated by owning Carrier via single-writer plain load+add + relaxed store (never lock xaddq). */
typedef struct keel_carrier_heartbeat_128b {
    alignas(128) KEEL_OBS_ATOMIC(uint64_t) running_since_mono_ns;
    KEEL_OBS_ATOMIC(uint64_t) tasks_polled_total;
    KEEL_OBS_ATOMIC(uint64_t) io_poll_zero_timeout_total;
    KEEL_OBS_ATOMIC(uint64_t) io_poll_empty_wake_total;
    KEEL_OBS_ATOMIC(uint32_t) last_site_id;
    KEEL_OBS_ATOMIC(uint32_t) in_systemstack;
    KEEL_OBS_ATOMIC(uint32_t) async_sites[4];
    KEEL_OBS_ATOMIC(uint32_t) active_state;
    uint32_t carrier_id;
    uint8_t pad_to_128[128 - 64];
} keel_carrier_heartbeat_128b_t;
KEEL_OBS_STATIC_ASSERT(sizeof(keel_carrier_heartbeat_128b_t) == 128, "CarrierHeartbeatSlot must be 128B");

typedef struct keel_obs_shm_event64 {
    uint64_t seq;
    uint64_t mono_ns;
    uint64_t task_id_gen;
    uint64_t span_id;
    uint32_t kind;
    uint32_t site_id;
    uint64_t arg0;
    uint64_t arg1;
    uint64_t arg2;
} keel_obs_shm_event64_t;
KEEL_OBS_STATIC_ASSERT(sizeof(keel_obs_shm_event64_t) == 64, "OOB SHM event must be 64B");

/* ClockCap/RngCap & @invariant enriched FatalPacketV1 */
typedef struct keel_obs_shm_fatal_v1 {
    uint32_t valid;
    uint32_t trap_kind;
    uint32_t site_id;
    uint32_t restart_gen;
    uint64_t mono_ns;
    uint64_t task_id_gen;
    uint64_t lhs_val;
    uint64_t rhs_val;
    uint32_t build_id_fold32;
    uint32_t active_site_id;
    uint64_t chaos_seed;
    uint64_t transcript_hash;
} keel_obs_shm_fatal_v1_t;

/* R-Holder SHM directed wait/ownership edge for external PROT_READ deadlock cycle autopsy */
typedef struct keel_obs_shm_lock_edge {
    uint32_t valid;
    uint32_t resource_id;
    uint32_t hold_site_id;
    uint32_t wait_site_id;
    uint64_t owner_task_id_gen;
    uint64_t waiter_task_id_gen;
} keel_obs_shm_lock_edge_t;

/* The v1 payload starts at byte zero in legacy files. V2 prefixes the
 * 512-byte boot contract. Both layouts align carrier slots to 128 bytes. */
#define KEEL_OBS_SHM_PAYLOAD_FIELDS \
    uint64_t magic; \
    uint32_t version; \
    uint32_t restart_gen; \
    uint32_t recovery_class; \
    uint32_t capacity_slots; \
    KEEL_OBS_ATOMIC(uint64_t) seqlock; /* odd = write in progress */ \
    KEEL_OBS_ATOMIC(uint64_t) write_cursor; \
    KEEL_OBS_ATOMIC(uint64_t) dropped_events; \
    KEEL_OBS_ATOMIC(uint64_t) allocator_active_bytes; \
    KEEL_OBS_ATOMIC(uint64_t) allocator_resident_bytes; \
    KEEL_OBS_ATOMIC(uint64_t) allocator_fragmentation_bytes; \
    uint64_t foreign_sub_buckets[KEEL_OBS_SUB_BUCKETS]; \
    KEEL_OBS_ATOMIC(uint64_t) unattributed_offheap_gap_bytes; \
    uint32_t host_pressure_valid; \
    uint32_t psi_cpu_some_bps; \
    uint64_t ru_nivcsw_delta; \
    uint32_t carrier_count; \
    uint32_t lock_edge_count; \
    keel_obs_shm_fatal_v1_t fatal_packet; \
    keel_obs_shm_lock_edge_t lock_edges[KEEL_OBS_MAX_LOCK_EDGES]; \
    KEEL_OBS_ATOMIC(uint64_t) edge_sequence; /* previously alignment padding */ \
    alignas(128) keel_carrier_heartbeat_128b_t carriers[KEEL_OBS_MAX_CARRIERS]; \
    keel_obs_shm_event64_t ring[KEEL_OBS_SHM_EVENT_SLOTS];

typedef struct keel_obs_shm_payload {
    KEEL_OBS_SHM_PAYLOAD_FIELDS
} keel_obs_shm_payload_t;

typedef struct keel_obs_shm_header {
    keel_boot_contract_header_v1_t boot;
#ifdef __cplusplus
    keel_obs_shm_payload_t payload;
#else
    union {
        keel_obs_shm_payload_t payload;
        struct { KEEL_OBS_SHM_PAYLOAD_FIELDS };
    };
#endif
} keel_obs_shm_header_t;
#undef KEEL_OBS_SHM_PAYLOAD_FIELDS
KEEL_OBS_STATIC_ASSERT(offsetof(keel_obs_shm_payload_t, carriers) == 1408, "SHM carrier offset");

KEEL_OBS_STATIC_ASSERT(offsetof(keel_obs_shm_header_t, payload) == 512, "SHM v2 payload offset");
KEEL_OBS_STATIC_ASSERT(sizeof(keel_obs_shm_header_t) == 512 + sizeof(keel_obs_shm_payload_t),
               "SHM v2 size");

int keel_obs_resolve_xdg_runtime_dir(char *out_dir, size_t cap);
void keel_err_breadcrumbs_record_cold(keel_err_breadcrumbs_16b_t *ring, uint32_t *cursor, uint32_t site_id);
void keel_obs_record_err_propagation(uint32_t site_id);
void keel_obs_record_err_origin(uint32_t site_id);
/* Age 0 is the newest breadcrumb for this thread. Zero denotes an empty slot. */
uint32_t keel_obs_err_breadcrumb_at(uint32_t age);
void keel_obs_record_global_invariant_fatal(uint32_t active_site_id, uint32_t build_id_fold32,
                                            uint64_t chaos_seed, uint64_t transcript_hash,
                                            uint64_t lhs_val, uint64_t rhs_val);

#if defined(__linux__)
void keel_obs_record_process_fatal(uint32_t trap_kind, uint64_t task_id);

typedef struct keel_obs_shm_oob_handle {
    keel_obs_shm_header_t* hdr;
    size_t mapped_bytes;
    int fd;
    uint32_t recovery_class;
    uint32_t is_shared_file;
} keel_obs_shm_oob_handle_t;

void keel_obs_populate_boot_contract_v1(keel_boot_contract_header_v1_t *boot,
                                        uint8_t opt_level,
                                        uint8_t recovery_class,
                                        int is_shared_file,
                                        size_t shm_mapped_bytes,
                                        int64_t configured_mem_cap_bytes,
                                        uint32_t configured_carriers,
                                        uint64_t required_min_fds,
                                        uint32_t build_id_fold32,
                                        uint64_t site_table_hash,
                                        int64_t override_cgroup_mem_max);
int keel_obs_shm_oob_open(keel_obs_shm_oob_handle_t* out, const char* dir_path,
                          const char* file_path, size_t requested_bytes,
                          uint32_t restart_gen, int force_fallocate_fail);
void keel_obs_shm_oob_publish_event(keel_obs_shm_oob_handle_t* h, const keel_obs_shm_event64_t* ev);
void keel_obs_shm_oob_record_fatal_trap(keel_obs_shm_oob_handle_t* h, uint32_t trap_kind,
                                        uint32_t site_id, uint64_t mono_ns,
                                        uint64_t task_id_gen, uint64_t lhs_val, uint64_t rhs_val);
void keel_obs_shm_oob_record_invariant_fatal(keel_obs_shm_oob_handle_t* h,
                                             uint32_t active_site_id,
                                             uint32_t build_id_fold32,
                                             uint64_t chaos_seed,
                                             uint64_t transcript_hash,
                                             uint64_t lhs_val,
                                             uint64_t rhs_val);
void keel_obs_shm_oob_sample_allocator_frag(keel_obs_shm_oob_handle_t* h,
                                            const uint64_t* thread_active_ledgers,
                                            const uint64_t* thread_resident_ledgers,
                                            size_t thread_count);
int keel_obs_shm_oob_read_ro(const char* file_path, keel_obs_shm_fatal_v1_t* out_fatal,
                             uint64_t* out_committed_count, uint32_t* out_restart_gen);
void keel_obs_shm_oob_close(keel_obs_shm_oob_handle_t* h);
#endif

#undef KEEL_OBS_ATOMIC

#ifdef __cplusplus
}
#endif

#endif
