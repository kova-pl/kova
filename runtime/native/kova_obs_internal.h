#ifndef KOVA_OBS_INTERNAL_H
#define KOVA_OBS_INTERNAL_H
#include <kova/runtime/kova_obs_v3.h>
#include <kova/runtime/kova_obs_safepoint.h>
#include <stdatomic.h>

enum { OBS_SEG_FREE, OBS_SEG_ACTIVE, OBS_SEG_SEALED, OBS_SEG_HELD, OBS_SEG_RETIRED };

typedef struct obs_segment {
    _Atomic uint32_t state;
    uint32_t head, writer_index;
    bool final_cut;
    uint64_t retire_epoch;
    kova_obs_header_v3_t frame;
    kova_obs_record_t *records;
    obs_identity_v3_t *ids;
    obs_extension_v3_t *ext;
    uint64_t admission_loss;
} obs_segment_t;

typedef struct {
    _Alignas(128) _Atomic uint64_t owner;
    _Atomic uint64_t published, ack, failed;
    _Atomic uint32_t generation;
    uint32_t active;
    uint64_t segment_gen, seen, ticks, epoch_seq, last, lost;
    kova_obs_ring_header_t header;
    obs_segment_t *segments[16];
} obs_writer_t;

struct kova_obs_pool {
    uint32_t expected, workers, slots, depth, readers;
    uint64_t incarnation;
    bool legacy;
    uint64_t last_sample;
    ClockDomainCalibration history[64];
    uint32_t samples;
    size_t bytes, stride;
    void *storage;
    obs_writer_t *writers;
    char path[4096];
};

extern kova_obs_pool_t obs;
bool obs_enter(void);
void obs_leave(void);
void obs_sleep(void);
static inline uint32_t obs_index(const obs_segment_t *s, uint32_t ordinal) {
    uint32_t i = s->head + ordinal;
    return i >= obs.slots ? i - obs.slots : i;
}
typedef struct {
    uint64_t retired;
    uint32_t count;
    obs_segment_t **items;
} obs_directory_t;

struct kova_obs_reader {
    atomic_bool used;
    _Atomic uint64_t announced;
    obs_directory_t *dir;
};

enum { OBS_IDLE, OBS_RESERVED, OBS_REQUESTED, OBS_COLLECTING, OBS_PERSISTING };

typedef struct {
    _Atomic uint64_t epoch, request, coalesced;
    _Atomic uint32_t state;
    _Atomic(obs_directory_t *) directory;
    obs_directory_t dirs[67];
    struct kova_obs_reader readers[65];
    kova_obs_capture_ticket_t ticket;
    kova_obs_capture_result_t results[64];
    atomic_bool result_busy, stopping;
    char output[4096];
    uint64_t first_cut, last_cut;
    kova_obs_capture_result_t pending;
    obs_coverage_row_t *rows;
    obs_segment_t **frames;
    uint32_t frame_count, registered, untimed_retries;
    atomic_bool collector_done;
    kova_obs_bundle_entry_t *entries;
    char *buffer;
    ClockDomainCalibration history[64];
    uint32_t samples;
    _Atomic uint32_t fatal_state;
    _Atomic uint64_t durable;
    struct {
        uint64_t epoch, sequence, task, durable;
        kova_obs_producer_key_t producer;
        uint32_t trap, recovery;
    } fatal;
    void (*before_flush)(void);
} obs_control_t;

extern obs_control_t ctrl;
bool obs_start(void);
void obs_stop(void);
int obs_request(uint32_t kind, uint64_t task, const char *path, kova_obs_capture_ticket_t *out);
bool obs_pending(void);
typedef struct {
    kova_obs_decoded_snapshot_t *out;
    size_t head;
    uint64_t first_epoch, epoch;
} obs_snapshot_t;
void obs_snapshot_append(obs_snapshot_t *snap, const kova_obs_header_v3_t *f,
                         uint32_t ordinal, kova_obs_record_t record, const obs_identity_v3_t *id);
void obs_snapshot_finish(obs_snapshot_t *snap);
bool obs_bundle_decode_single(const char *path, kova_obs_decoded_snapshot_t *out);
// Fault injection for the native clock tests, set before starting the pool.
extern atomic_bool obs_clock_unavailable;
uint64_t obs_now_ns(bool wall);
void kova_obs_export_clock_refresh(uintptr_t address);
uint64_t kova_obs_export_clock_unix(uintptr_t address, uint64_t mono);
ClockDomainCalibration obs_calibrate(void);
void obs_clock_update(void);
bool obs_clock_step(const ClockDomainCalibration *old, const ClockDomainCalibration *sample);
#endif
