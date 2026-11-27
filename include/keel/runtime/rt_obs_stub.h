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

/* The shared field list occupies 68 bytes before tail padding. Keep these
 * fields as defined until the conflicting 64-byte wire size is resolved. */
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

#ifdef __cplusplus
}
#endif

#endif
