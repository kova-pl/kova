#pragma once

#include <stdbool.h>
#include <stdint.h>
typedef struct {
    uint64_t occurrence_id;
    uint64_t root_occurrence_id;
    uint64_t cause_tag;
    uint32_t site_id;
} keel_failure_cause_t;

typedef struct { int64_t breaker_id; uint64_t watermark; } keel_task_admission_t;

/* Owned by one logical task lease, outside the compiler's coroutine frames. */
typedef struct {
    keel_failure_cause_t failure;
    uint64_t related_occurrence_id;
    uint64_t retry_root;
    uint64_t breadcrumb_occurrences[4];
    uint32_t sites[4];
    uint32_t cursor;
    uint32_t count;
    bool start_next;
    bool explicit_origin_pending;
    uint32_t admission_next, admission_count;
    keel_task_admission_t admissions[4];
} keel_task_causal_slot_t;

keel_task_causal_slot_t* keel_carrier_causal_slot(void);
keel_task_causal_slot_t* keel_carrier_causal_slot_peek(void);
keel_task_causal_slot_t* keel_carrier_causal_slot_ensure(void);
bool keel_carrier_in_stackless_task(void);
keel_task_causal_slot_t* keel_carrier_thread_causal_slot(bool create);
keel_task_causal_slot_t* keel_stackless_causal_slot(void);
keel_task_causal_slot_t* keel_stackless_causal_slot_peek(void);
keel_task_causal_slot_t* keel_stackless_causal_slot_ensure(void);
bool keel_obs_causal_capture_active(void);
void keel_task_causal_set_capture_enabled(bool enabled);
void keel_task_causal_clear_admissions(keel_task_causal_slot_t* slot);

const keel_failure_cause_t* keel_task_causal_current(void);
const keel_task_causal_slot_t* keel_task_causal_note_site(uint32_t site_id);
uint64_t keel_task_causal_related_occurrence(void);
void keel_task_causal_prepare(uint64_t root_occurrence_id);
uint64_t keel_task_causal_retry_enter(void);
void keel_task_causal_retry_leave(uint64_t enclosing_root, bool succeeded);
uint64_t keel_task_causal_fail(uint32_t site_id, uint64_t cause_tag, uint64_t related_occurrence_id);
uint64_t keel_task_causal_ensure_failure(uint32_t site_id, uint64_t cause_tag);
uint64_t keel_task_causal_breadcrumb_occurrence_at(uint32_t age);
