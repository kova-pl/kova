#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"
#endif
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include <stdlib.h>
#include <string.h>
#endif
#include "rt_alloc_alignment.h"
#include "rt_causal_internal.h"

#if !defined(__wasm__) && !defined(KEEL_WASM_MINIMAL) && !defined(KOVA_RT_PURE_CAUSAL)
#if defined(__linux__)
#include "flight_recorder.h"
#endif

static KEEL_THREAD_LOCAL keel_task_causal_slot_t thread_causal;
static _Atomic uint64_t next_failure_id = 1;

static keel_task_causal_slot_t* current_causal_slot(void) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    return slot ? slot : &thread_causal;
}

struct keel_task_admission {
    keel_task_admission_t* next;
    int64_t breaker_id;
    uint64_t watermark;
};

static keel_task_admission_t** admission_link(keel_task_causal_slot_t* slot, int64_t breaker_id) {
    keel_task_admission_t** link = &slot->admissions;
    while (*link && (*link)->breaker_id != breaker_id) link = &(*link)->next;
    return link;
}

uint64_t keel_task_causal_admit(int64_t breaker_id) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    uint64_t watermark = (slot ? slot : &thread_causal)->failure.occurrence_id;
    /* A task with no failure has no earlier occurrence to exclude. */
    if (!watermark) return 0;
    if (!slot) slot = keel_carrier_thread_causal_slot(true);

    keel_task_admission_t* admission = malloc(sizeof(*admission));
    if (!admission) keel_rt_fatal_trap("cannot allocate breaker admission");
    *admission = (keel_task_admission_t){
        .next = slot->admissions,
        .breaker_id = breaker_id,
        .watermark = watermark,
    };
    slot->admissions = admission;
    return watermark;
}

uint64_t keel_task_causal_take_admission(int64_t breaker_id) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    if (!slot) slot = keel_carrier_thread_causal_slot(false);
    if (!slot) return 0;

    keel_task_admission_t** link = admission_link(slot, breaker_id);
    keel_task_admission_t* admission = *link;
    if (!admission) return 0;
    uint64_t watermark = admission->watermark;
    *link = admission->next;
    free(admission);
    return watermark;
}

uint64_t keel_task_causal_test_admission_count(void) {
    const keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    if (!slot) slot = keel_carrier_thread_causal_slot(false);
    if (!slot) return 0;

    uint64_t count = 0;
    for (const keel_task_admission_t* admission = slot->admissions; admission; admission = admission->next)
        ++count;
    return count;
}

void keel_task_causal_clear_admissions(keel_task_causal_slot_t* slot) {
    while (slot->admissions) {
        keel_task_admission_t* admission = slot->admissions;
        slot->admissions = admission->next;
        free(admission);
    }
}

const keel_failure_cause_t* keel_task_causal_current(void) {
    return &current_causal_slot()->failure;
}

uint64_t keel_task_causal_related_occurrence(void) {
    return current_causal_slot()->related_occurrence_id;
}

/* Explicit boundaries start the next chain without discarding past breadcrumbs. */
void keel_task_causal_prepare(uint64_t root_occurrence_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->retry_root = root_occurrence_id;
    slot->start_next = true;
}

uint64_t keel_task_causal_retry_enter(void) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->start_next = true;
    return slot->retry_root;
}

void keel_task_causal_retry_leave(uint64_t enclosing_root, bool succeeded) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->retry_root = enclosing_root;
    slot->start_next = succeeded;
    slot->explicit_origin_pending = false;
}

static void causal_start(keel_task_causal_slot_t* slot, uint32_t site_id,
                         uint64_t cause_tag, uint64_t related_occurrence_id) {
    uint64_t id = atomic_fetch_add_explicit(&next_failure_id, 1, memory_order_relaxed);
    uint64_t root = slot->retry_root ? slot->retry_root : related_occurrence_id;
    slot->failure = (keel_failure_cause_t){
        .occurrence_id = id,
        .root_occurrence_id = root ? root : id,
        .cause_tag = cause_tag,
        .site_id = site_id,
    };
    slot->related_occurrence_id = related_occurrence_id;
    slot->start_next = false;
}

const keel_task_causal_slot_t* keel_task_causal_note_site(uint32_t site_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    if (slot->start_next || !slot->failure.occurrence_id)
        causal_start(slot, site_id, 0, 0);
    slot->explicit_origin_pending = false;
    uint32_t index = slot->cursor++ & 3u;
    slot->sites[index] = site_id;
    slot->breadcrumb_occurrences[index] = slot->failure.occurrence_id;
    if (slot->count < 4u) ++slot->count;
    return slot;
}

uint64_t keel_task_causal_fail(uint32_t site_id, uint64_t cause_tag, uint64_t related_occurrence_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    causal_start(slot, site_id, cause_tag, related_occurrence_id);
    keel_obs_record_err_propagation(site_id);
    slot->explicit_origin_pending = true;
    return slot->failure.occurrence_id;
}

uint64_t keel_task_causal_ensure_failure(uint32_t site_id, uint64_t cause_tag) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    if (slot->start_next || !slot->failure.occurrence_id)
        keel_task_causal_fail(site_id, cause_tag, 0);
    return slot->failure.root_occurrence_id;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_obs_record_err_propagation(uint32_t site_id) {
#if defined(__linux__)
    keel_obs_record_err_site(site_id);
#else
    keel_task_causal_note_site(site_id);
#endif
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_obs_record_err_origin(uint32_t site_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    /* An explicit cause can label the Err returned for that failure once. */
    if (!slot->explicit_origin_pending || slot->start_next)
        causal_start(slot, site_id, 0, 0);
    keel_obs_record_err_propagation(site_id);
}

uint32_t keel_obs_err_breadcrumb_at(uint32_t age) {
    const keel_task_causal_slot_t* slot = current_causal_slot();
    return age < slot->count ? slot->sites[(slot->cursor - 1u - age) & 3u] : 0;
}

uint64_t keel_task_causal_breadcrumb_occurrence_at(uint32_t age) {
    const keel_task_causal_slot_t* slot = current_causal_slot();
    return age < slot->count ? slot->breadcrumb_occurrences[(slot->cursor - 1u - age) & 3u] : 0;
}
#elif defined(__wasm__)
/* Wasm has no native task causal plane. These are only linked by resilience. */
KEEL_WASM_ABI uint64_t keel_task_causal_admit(int64_t breaker_id) { (void)breaker_id; return 0; }
KEEL_WASM_ABI uint64_t keel_task_causal_take_admission(int64_t breaker_id) { (void)breaker_id; return 0; }
KEEL_WASM_ABI const keel_failure_cause_t* keel_task_causal_current(void) { return NULL; }
KEEL_WASM_ABI uint64_t keel_task_causal_related_occurrence(void) { return 0; }
KEEL_WASM_ABI uint64_t keel_task_causal_retry_enter(void) { return 0; }
KEEL_WASM_ABI void keel_task_causal_retry_leave(uint64_t enclosing_root, bool succeeded) {
    (void)enclosing_root;
    (void)succeeded;
}
KEEL_WASM_ABI void keel_task_causal_prepare(uint64_t root_occurrence_id) {
    (void)root_occurrence_id;
}
KEEL_WASM_ABI uint64_t keel_task_causal_fail(uint32_t site_id, uint64_t cause_tag,
                                           uint64_t related_occurrence_id) {
    (void)site_id;
    (void)cause_tag;
    return related_occurrence_id;
}
KEEL_WASM_ABI uint64_t keel_task_causal_ensure_failure(uint32_t site_id, uint64_t cause_tag) {
    (void)site_id;
    (void)cause_tag;
    return 0;
}
#endif
