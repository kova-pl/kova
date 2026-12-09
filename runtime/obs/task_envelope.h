#ifndef KEEL_OBS_TASK_ENVELOPE_H
#define KEEL_OBS_TASK_ENVELOPE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdatomic.h>
#if !defined(__wasm__)
#include <stdlib.h>
#if defined(_WIN32)
#include <malloc.h>
#endif
#endif

#define KEEL_TASK_ENVELOPE_BYTES 64u

typedef struct {
    _Alignas(KEEL_TASK_ENVELOPE_BYTES) uint64_t task_id_gen;
    uint64_t scope_id_gen;
    uint64_t trace_id_hi;
    uint64_t trace_id_lo;
    uint64_t span_id;
    uint64_t deadline_mono_ns;
    union {
        _Atomic uint64_t* counter;
        uint64_t address;
    } retry_budget_ptr;
    uint32_t owner_ledger_id;
    uint16_t workload_id;
    uint16_t flags;
} keel_task_envelope_64b_t;

_Static_assert(sizeof(keel_task_envelope_64b_t) == 64, "TaskEnvelope size");
_Static_assert(_Alignof(keel_task_envelope_64b_t) == 64, "TaskEnvelope alignment");
_Static_assert(offsetof(keel_task_envelope_64b_t, retry_budget_ptr) == 48, "TaskEnvelope retry quota");

const keel_task_envelope_64b_t* keel_obs_task_envelope_current(void);
bool keel_obs_task_trace_set(uint64_t trace_hi, uint64_t trace_lo, uint64_t span_id);

#if !defined(__wasm__)
keel_task_envelope_64b_t* keel_task_envelope_swap(keel_task_envelope_64b_t* next);

static inline void* keel_task_aligned_alloc(size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, KEEL_TASK_ENVELOPE_BYTES);
#else
    return aligned_alloc(KEEL_TASK_ENVELOPE_BYTES, size);
#endif
}

static inline void keel_task_aligned_free(void* task) {
#if defined(_WIN32)
    _aligned_free(task);
#else
    free(task);
#endif
}

static inline keel_task_envelope_64b_t keel_task_envelope_inherit(const keel_task_envelope_64b_t* parent) {
    keel_task_envelope_64b_t child = *parent;
    child.task_id_gen = 0;
    return child;
}
#endif
#endif
