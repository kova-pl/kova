#pragma once

#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"

struct keel_cancel_subscription {
    keel_cancel_subscription_t* prev;
    keel_cancel_subscription_t* next;
    keel_cancel_state_t* state;
    keel_exec_rec_t* task;
    keel_cancel_notify_fn notify;
    void* arg;
    bool linked;
    bool firing;
};

bool kova_cancel_is_set_locked(const keel_cancel_state_t* state);
void kova_cancel_unlink_locked(keel_cancel_subscription_t** head, keel_cancel_subscription_t* sub);
bool kova_cancel_attach(keel_cancel_subscription_t* sub, keel_cancel_state_t* state,
                        keel_exec_rec_t* task, keel_cancel_notify_fn notify, void* arg);
void kova_cancel_detach(keel_cancel_subscription_t* sub);
keel_cancel_state_t* kova_cancel_create_owned(keel_cancel_state_t* parent, int64_t deadline_ns);
