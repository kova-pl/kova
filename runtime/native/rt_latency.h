#pragma once

#include "rt053_hooks.h"

enum { KOVA_LATENCY_SLOTS = 256, KOVA_LATENCY_SOURCES = 8, KOVA_LATENCY_BINS = 256 };
typedef enum {
    KOVA_LAT_DETECTION, KOVA_LAT_SETTLEMENT, KOVA_LAT_PUBLICATION, KOVA_LAT_HANDOFF,
    KOVA_LAT_QUEUE, KOVA_LAT_DISPATCH, KOVA_LAT_RESUME, KOVA_LAT_INTERNAL,
    KOVA_LAT_END_TO_END, KOVA_LAT_METRICS
} kova_latency_metric_t;

typedef struct {
    uint64_t bins[KOVA_LATENCY_SOURCES][KOVA_LAT_METRICS][KOVA_LATENCY_BINS];
    uint64_t samples, dropped, clock_errors;
} kova_latency_snapshot_t;

typedef struct kova_worker_diag kova_worker_diag_t;
struct ws_worker;
kova_worker_diag_t* kova_latency_create(uint16_t owner);
kova_worker_diag_t* kova_worker_latency(struct ws_worker* worker);
void kova_latency_retain(kova_worker_diag_t* d);
void kova_latency_release(kova_worker_diag_t* d);
bool kova_latency_configure(kova_worker_diag_t* d, uint32_t shift);

// Caller holds a worker or diagnostic reference. A successful reservation
// independently pins storage until finish. Transfer exclusive ownership by
// release/acquire on the operation's existing publication edge.
kova_latency_sample_t* kova_latency_begin(kova_worker_diag_t* d, unsigned source,
                                          uint64_t task, uint64_t generation);
void kova_latency_stamp(kova_latency_sample_t* s, kova_latency_stage_t stage, uint64_t ns);
void kova_latency_now(kova_latency_sample_t* s, kova_latency_stage_t stage);
void kova_latency_finish(kova_latency_sample_t* s, bool consumed);

// Adds one complete interval to a caller-owned (initially zero) aggregate.
// Returns false if another reader is already rotating this worker's banks.
bool kova_latency_snapshot(kova_worker_diag_t* d, kova_latency_snapshot_t* out, bool reset);
unsigned kova_latency_bin(uint64_t ns);
uint64_t kova_latency_upper(unsigned bin);

// Stackless bindings borrow their sample through the task slot until resume.
kova_latency_sample_t* kova_sl_sample_begin(void* task, unsigned source, uint64_t generation);
void kova_sl_sample_end(void* task, bool consumed);
