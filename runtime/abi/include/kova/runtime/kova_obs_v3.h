#ifndef KOVA_OBS_V3_H
#define KOVA_OBS_V3_H

#include "kova_obs.h"

#define KOVA_OBS_V3_MAJOR 3u
#define KOVA_OBS_BEST_EFFORT 1u
#define KOVA_OBS_IDENTITY_UNKNOWN 0x0100u
#define KOVA_OBS_TIME_UNKNOWN 0x0200u
#define KOVA_OBS_PROJECTED 0x0400u
#define KOVA_OBS_SAMPLED 0x0800u
#define KOVA_OBS_DISCONTINUITY 0x1000u
#define KOVA_OBS_DURATION 0x2000u
#define KOVA_OBS_INCOMPLETE 0x4000u
#define KOVA_OBS_EXTENSION 0x8000u

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

typedef struct kova_obs_pool kova_obs_pool_t;
typedef struct kova_obs_reader kova_obs_reader_t;

typedef struct {
    uint32_t abi_size;
    uint32_t expected_producers;
    uint32_t slots_per_segment;
    uint32_t segments_per_producer;
    uint64_t mapping_budget_bytes;
    uint64_t auxiliary_budget_bytes;
    uint32_t max_readers;
    uint32_t flags;
} kova_obs_config_v3_t;                       /* 40 */

typedef struct {
    uint32_t worker_id;
    uint32_t binding_gen;
    uint64_t process_incarnation;
} kova_obs_producer_key_t;                    /* 16 */

typedef struct {
    uint64_t capture_epoch;
    uint64_t requested_mono_ns;
    uint64_t trigger_task_id;
    uint32_t trigger_kind;
    uint32_t status;
} kova_obs_capture_ticket_t;                  /* 32 */

typedef struct {
    uint64_t capture_epoch;
    uint64_t retained;
    uint64_t overwritten;
    uint64_t admission_lost;
    uint32_t expected;
    uint32_t participating;
    uint32_t persistence_errors;
    uint32_t status;
} kova_obs_capture_result_t;                  /* 48 */

enum {
    KOVA_OBS_OK = 0,
    KOVA_OBS_PARTIAL = 1,
    KOVA_OBS_BUSY = 2,
    KOVA_OBS_NO_BUDGET = 3,
    KOVA_OBS_DUPLICATE_WRITER = 4,
    KOVA_OBS_NO_SPARE = 5,
    KOVA_OBS_STALE = 6,
    KOVA_OBS_IO_ERROR = 7,
    KOVA_OBS_UNSUPPORTED_ATOMICS = 8,
    KOVA_OBS_CLOSED = 9,
    KOVA_OBS_INCOMPATIBLE_POOL = 10
};

int kova_obs_init_v3(
    const kova_obs_config_v3_t *cfg,
    uint64_t process_incarnation,
    const uint8_t run_id[16]);

int kova_obs_bind_v3(uint32_t worker_id,
                     kova_obs_producer_key_t *out);

void kova_obs_unbind_v3(void);

int kova_obs_request_capture(
    uint32_t kind, uint64_t task,
    kova_obs_capture_ticket_t *out);

void kova_obs_rotate_if_requested(void);

int kova_obs_capture_status(
    uint64_t epoch, kova_obs_capture_result_t *out);

int kova_obs_wait_persisted(
    uint64_t epoch, uint64_t deadline_mono_ns,
    kova_obs_capture_result_t *out);

typedef struct {
    uint64_t first_seq;
    uint64_t epoch_ticks;
    uint64_t epoch_seq;
    uint32_t valid;
    uint32_t reserved;
} RetainedEpochAnchor;                       /* 32 */

typedef struct {
    uint64_t anchor_mono_ns;
    uint64_t anchor_unix_ns;
    uint64_t uncertainty_ns;
    uint64_t discontinuity_gen;
} ClockDomainCalibration;                   /* 32 */

typedef struct {
    kova_obs_ring_header_t base;
    RetainedEpochAnchor retained;
    ClockDomainCalibration clock;

    uint64_t process_incarnation;
    uint64_t segment_gen;
    uint64_t capture_epoch;
    uint64_t segment_begin_seq;
    uint64_t seal_mono_ns;

    uint32_t binding_gen;
    uint32_t record_count;
    uint32_t identity_count;
    uint32_t extension_count;
    uint32_t extension_flags;
    uint32_t header_crc32;
} kova_obs_header_v3_t;                      /* 256 */

typedef struct {
    uint8_t magic[4];        /* KBND */
    uint16_t major;          /* 1 */
    uint16_t flags;
    uint8_t run_id[16];
    uint64_t capture_epoch;
    uint32_t entry_count;
    uint32_t entry_bytes;    /* 32 */
    uint64_t file_bytes;
    uint64_t trigger_task_id;
    uint32_t trigger_kind;
    uint32_t header_crc32;
} kova_obs_bundle_header_t;                 /* 64 */

typedef struct {
    uint16_t type;
    uint16_t flags;
    uint32_t worker_id;
    uint32_t binding_gen;
    uint32_t crc32;
    uint64_t offset;
    uint64_t length;
} kova_obs_bundle_entry_t;                  /* 32 */

typedef struct {
    uint8_t magic[4];       /* COV3 */
    uint16_t version;
    uint16_t header_bytes;
    uint64_t capture_epoch;

    uint32_t expected;
    uint32_t registered;
    uint32_t participating;
    uint32_t producer_rows;

    uint32_t retained_ranges;
    uint32_t unknown_ranges;

    uint64_t overwrite_loss;
    uint64_t admission_loss;
    uint64_t sampling_loss;
    uint64_t privacy_suppression;
    uint64_t export_loss;

    uint64_t known_mask;
    uint64_t incomplete_mask;
} obs_coverage_header_t;                     /* 96 */

typedef struct {
    kova_obs_producer_key_t producer;
    uint64_t first_seq;
    uint64_t end_seq;
    uint32_t status;
    uint32_t planes;
} obs_coverage_row_t;                        /* 40 */

typedef struct obs_identity_v3 {
    uint64_t task_id64;
    uint64_t incarnation;
    uint64_t trace_id_hi;
    uint64_t trace_id_lo;
    uint64_t span_id;
    uint64_t parent_span_id;
    uint64_t code_epoch;
    uint32_t token;
    uint32_t flags;
} obs_identity_v3_t;                         /* 64 */

typedef struct obs_extension_v3 {
    uint64_t op_ticket;
    uint64_t resource_id;
    uint64_t resource_incarnation;
    uint64_t wait_gen;

    uint64_t peer_task_id64;
    uint64_t peer_incarnation;

    uint64_t parent_seq;
    uint64_t aux;

    uint32_t parent_worker_id;
    uint32_t parent_binding_gen;
    uint32_t operation_id;
    uint16_t detail;
    uint16_t flags;
} obs_extension_v3_t;                       /* 80 */

void kova_obs_emit_at(
    uint64_t mono_ns,
    const kova_obs_record_t *record,
    const obs_identity_v3_t *identity,
    const struct obs_extension_v3 *extension);

void kova_obs_crash_publish(
    uint32_t trap_kind, uint64_t task_id);

int kova_obs_crash_flush_best_effort(
    uint64_t deadline_mono_ns);

#define KOVA_OBS_ASSERT_PREFIX kova_obs_v3_assert_
KOVA_OBS_ASSERT(sizeof(kova_obs_config_v3_t) == 40, "kova_obs_config_v3_t size");
KOVA_OBS_ASSERT(sizeof(kova_obs_producer_key_t) == 16, "kova_obs_producer_key_t size");
KOVA_OBS_ASSERT(sizeof(kova_obs_capture_ticket_t) == 32, "kova_obs_capture_ticket_t size");
KOVA_OBS_ASSERT(sizeof(kova_obs_capture_result_t) == 48, "kova_obs_capture_result_t size");
KOVA_OBS_ASSERT(sizeof(RetainedEpochAnchor) == 32, "RetainedEpochAnchor size");
KOVA_OBS_ASSERT(sizeof(ClockDomainCalibration) == 32, "ClockDomainCalibration size");
KOVA_OBS_ASSERT(sizeof(kova_obs_header_v3_t) == 256, "kova_obs_header_v3_t size");
KOVA_OBS_ASSERT(sizeof(kova_obs_bundle_header_t) == 64, "kova_obs_bundle_header_t size");
KOVA_OBS_ASSERT(sizeof(kova_obs_bundle_entry_t) == 32, "kova_obs_bundle_entry_t size");
KOVA_OBS_ASSERT(sizeof(obs_coverage_header_t) == 96, "obs_coverage_header_t size");
KOVA_OBS_ASSERT(sizeof(obs_coverage_row_t) == 40, "obs_coverage_row_t size");
KOVA_OBS_ASSERT(sizeof(obs_identity_v3_t) == 64, "obs_identity_v3_t size");
KOVA_OBS_ASSERT(sizeof(obs_extension_v3_t) == 80, "obs_extension_v3_t size");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, retained) == 128, "retained offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, clock) == 160, "clock offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, process_incarnation) == 192, "process_incarnation offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, segment_gen) == 200, "segment_gen offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, capture_epoch) == 208, "capture_epoch offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, segment_begin_seq) == 216, "segment_begin_seq offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, seal_mono_ns) == 224, "seal_mono_ns offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, binding_gen) == 232, "binding_gen offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, record_count) == 236, "record_count offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, identity_count) == 240, "identity_count offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, extension_count) == 244, "extension_count offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, extension_flags) == 248, "extension_flags offset");
KOVA_OBS_ASSERT(offsetof(kova_obs_header_v3_t, header_crc32) == 252, "header_crc32 offset");
#undef KOVA_OBS_ASSERT_PREFIX

// A snapshot pins only immutable, sealed frames until release.
int kova_obs_reader_acquire(kova_obs_reader_t **reader);
void kova_obs_reader_release(kova_obs_reader_t *reader);
size_t kova_obs_reader_count(const kova_obs_reader_t *reader);
const kova_obs_header_v3_t *kova_obs_reader_frame(const kova_obs_reader_t *reader, size_t index);
bool kova_obs_reader_record(const kova_obs_reader_t *reader, size_t index, uint32_t ordinal,
                            kova_obs_record_t *out);
// Read one complete segment in sequence order. Pass NULL slots and zero
// capacity for a header-only query. The retained anchor precedes slots[0].
bool kova_obs_bundle_read_frame(const char *path, uint32_t worker, uint64_t segment_gen,
                                kova_obs_header_v3_t *header, kova_obs_record_t *slots, size_t capacity);
bool kova_obs_bundle_read_worker(const char *path, uint32_t worker, kova_obs_decoded_snapshot_t *out);
bool kova_obs_clock_convert(const ClockDomainCalibration *calibration, uint64_t generation,
                            uint64_t mono_ns, uint64_t *unix_ns, uint64_t *uncertainty_ns);
#endif
