#ifndef KEEL_RT_OBS_STUB_H
#define KEEL_RT_OBS_STUB_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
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
struct keel_local_gc;
#define KEEL_MEM_GC_ROOT_DEPTH 8u

typedef struct {
    uint64_t reachable_objects;
    uint64_t reachable_bytes;
    uint32_t site_ids[KEEL_MEM_GC_ROOT_DEPTH];
    uint8_t depth;
    uint8_t redacted_mask; /* Bit i identifies a sensitive, zeroed site_ids[i]. */
    uint8_t truncated;
    uint8_t reserved[5];
} keel_obs_gc_retention_t;

/* Owner-only query at GC quiescence. Count reachable objects at one public
 * allocation site and report one path from a matching object toward gc->root.
 * A zero depth on success means there is no match. Results contain only counts
 * and semantic site IDs. The query can use scratch space proportional to depth. */
keel_obs_status_t keel_obs_gc_retention(struct keel_local_gc* gc, uint32_t site_id,
                                       keel_obs_gc_retention_t* out);

typedef enum {
    KEEL_OBS_MEM_RECLAIM_L0,
    KEEL_OBS_MEM_RECLAIM_L1,
    KEEL_OBS_MEM_RECLAIM_L2,
} keel_obs_mem_reclaim_level_t;

/* Trusted, in-process owner operation. L0 releases shared and owner-local
 * idle chunks. L1 queues a collection on gc. L2 requests sticky cancellation
 * of the current task, which must exit through its cleanup chain. Only L1
 * consumes the gc argument. */
keel_obs_status_t keel_obs_mem_reclaim(keel_obs_mem_reclaim_level_t level, struct keel_local_gc* gc);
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

/* Wire structs use native little-endian layout on the supported targets. Computes
 * the frame CRC with the header's crc32 bytes treated as zero. */
uint32_t keel_obs_wire_crc32(const keel_obs_wire_hdr_t *header, const void *payload);

/* A source operand must have been defined by an earlier instruction. Only the
 * final instruction may return. The evaluator requires this verified plan and
 * receives scalar values by value, with no instruction that accesses host memory. */
bool keel_obs_pred_verify(const keel_obs_pred_insn_t *plan, uint32_t count,
                          uint64_t allowed_field_mask, uint64_t sensitive_mask);
bool keel_obs_pred_eval(const keel_obs_pred_insn_t *plan, uint32_t count,
                        keel_obs_scalars_t scalars);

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

typedef union {
    keel_obs_auth_t auth;
    keel_obs_open_req_t open;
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
 * worker index has one owner. Serialize control calls (request, read_ring,
 * health, listen, serve_once) on one control thread. Destroy only after all
 * control and worker calls have stopped. */
keel_obs_stub_t *keel_obs_init(const keel_obs_config_t *config);
void keel_obs_destroy(keel_obs_stub_t *stub);
void keel_obs_worker_tick(keel_obs_stub_t *stub, uint32_t worker_id);
keel_obs_emit_result_t keel_obs_emit(keel_obs_stub_t *stub, uint32_t worker_id,
                                     keel_obs_event_rec_t event);

/* Supply an independent deployment pressure sample each health window.
 * Exhausted worker slices add to the sample. Socket requests cannot supply it. */
keel_obs_breaker_state_t keel_obs_health(keel_obs_stub_t *stub, uint32_t pressure);

/* Local control-thread read using the authenticated poll arguments. On OK,
 * consumes count records starting at oldest_readable_seq from the shared worker
 * ring. The next unread sequence is oldest_readable_seq + count. The snapshot
 * bounds this page even if more records arrive. Drops are reported independently
 * of the page state. Each attempt and each record returned costs one page unit.
 * An empty window is DONE if the attempt could be charged. With no units for an
 * attempt, returns OK with the window, zero records and BUDGET_EXHAUSTED.
 * On request errors the output is untouched. */
keel_obs_status_t keel_obs_read_ring(keel_obs_stub_t *stub, const keel_obs_poll_req_t *req,
                                     keel_obs_read_page_t *page);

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

/* Append one newline-terminated audit record to a regular file on POSIX.
 * Lock across tail repair, append and sync of both file and parent directory.
 * On write or sync failure, try to restore the last complete record boundary
 * and report failure. Defer thread cancellation until the descriptors are
 * closed. Linux suppresses file-size signals on the calling thread during
 * write or truncate. Other POSIX platforms run each write or truncate in a
 * short-lived child with signals blocked and without invoking fork handlers.
 * Platforms without either mechanism report failure. The caller's signal
 * policy is preserved. */
bool keel_obs_audit_append(const char *path, const char *record, size_t length);

/* Install process-wide SIGINT and SIGTERM handlers during POSIX startup.
 * Returns 0 on success and -1 on failure. Once set by either signal, the
 * stop flag stays set for the process lifetime and can be read by any thread. */
int keel_obs_install_stop_signals(void);
bool keel_obs_stop_requested(void);

#ifdef __cplusplus
}
#endif

#endif
