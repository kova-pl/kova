/* The bootstrap compiler has no task-cause consumers. Its native carrier can
 * still release task records and its emitted Err branches can record sites. */
#include "keel/runtime/rt_obs_stub.h"
#include "rt_causal_internal.h"

void keel_task_causal_clear_admissions(keel_task_causal_slot_t* slot) { (void)slot; }

const keel_task_causal_slot_t* keel_task_causal_note_site(uint32_t site_id) {
    static const keel_task_causal_slot_t empty;
    (void)site_id;
    return &empty;
}

void keel_obs_record_err_origin(uint32_t site_id) { (void)site_id; }
void keel_obs_record_err_propagation(uint32_t site_id) { (void)site_id; }
