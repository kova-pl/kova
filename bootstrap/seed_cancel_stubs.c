/* The portable seed can initialize borrowed tokens, park without a token,
 * and release native records. Live subscriptions require the Kova runtime. */
#include "rt_cancel_internal.h"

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

bool kova_cancel_is_set_locked(const keel_cancel_state_t* state) {
    for (; state; state = state->shielded ? NULL : state->parent) {
        if (state->canceled) return true;
    }
    return false;
}

bool keel_cancel_is_canceled(const keel_cancel_state_t* state) { return kova_cancel_is_set_locked(state); }

bool kova_cancel_attach(keel_cancel_subscription_t* sub, keel_cancel_state_t* state,
                        keel_exec_rec_t* task, keel_cancel_notify_fn notify, void* arg) {
    if (state) abort();
    *sub = (keel_cancel_subscription_t){.task = task, .notify = notify, .arg = arg};
    return false;
}

void kova_cancel_detach(keel_cancel_subscription_t* sub) { if (sub->state) abort(); }

keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* state, keel_cancel_notify_fn notify, void* arg) {
    (void)arg;
    if (state && notify) abort();
    return NULL;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* sub) { if (sub) abort(); }

void keel_cancel_trigger(keel_cancel_state_t* state) {
    if (!state) return;
    if (state->waiters.head) abort();
    state->canceled = true;
}

void keel_cancel_notify_task(keel_exec_rec_t* task, keel_cancel_state_t* state) {
    (void)task;
    keel_cancel_trigger(state);
}
