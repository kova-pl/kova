/* The portable seed can initialize borrowed tokens and release native task
 * records. Creating an owned cancellation tree requires the Kova runtime. */
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"

#include <stdlib.h>

void keel_cancel_init(keel_cancel_state_t* state, keel_cancel_state_t* parent, int64_t deadline) {
    if (parent && parent->deadline_ns > 0 && (deadline <= 0 || parent->deadline_ns < deadline)) {
        deadline = parent->deadline_ns;
    }
    *state = (keel_cancel_state_t){.deadline_ns = deadline, .parent = parent};
}

struct keel_cancel_owner* keel_cancel_owner_retain(const keel_cancel_state_t* state) {
    if (state && state->owner) abort();
    return NULL;
}

void keel_cancel_owner_release(struct keel_cancel_owner* owner) { if (owner) abort(); }

keel_cancel_state_t* kova_cancel_create_owned(keel_cancel_state_t* parent, int64_t deadline) {
    (void)parent;
    (void)deadline;
    abort();
}
