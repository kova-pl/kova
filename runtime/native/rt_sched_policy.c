#include "rt_sched_internal.h"

#include <stdlib.h>

bool kova_sched_policy_init(ready_sched_t* sched, const keel_sched_options_t* options) {
    if (sched->started || sched->policy || sched->edf) return false;
    if (!options) return true;
    if (options->flags) return false;
    const keel_sched_policy_t* policy = options->policy;
    if (!policy) return true;
    if (policy->abi_version != KEEL_SCHED_POLICY_ABI_VERSION ||
        policy->struct_size < sizeof(*policy) || policy->flags) return false;
    keel_sched_policy_t* copy = malloc(sizeof(*copy));
    if (!copy) return false;
    *copy = *policy;
    sched->policy = copy;
    return true;
}

void kova_sched_policy_destroy(ready_sched_t* sched) {
    const keel_sched_policy_t* policy = sched->policy;
    sched->policy = NULL;
    if (policy && policy->destroy_context) policy->destroy_context(policy->context);
    free((void*)policy);
}

uint32_t kova_sched_policy_choose_target(ready_sched_t* sched, const keel_sched_submit_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    if (p && p->choose_target) {
        uint32_t index = p->choose_target(p->context, view);
        if (index < view->worker_count && index < sched->num_workers) return index;
    }
    return view->default_target;
}

uint32_t kova_sched_policy_choose_victim(ready_sched_t* sched, const keel_sched_steal_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    if (p && p->choose_victim) {
        uint32_t index = p->choose_victim(p->context, view);
        if (index < view->worker_count && index < sched->num_workers && index != view->thief)
            return index;
    }
    return view->default_victim;
}

uint32_t kova_sched_policy_batch(ready_sched_t* sched, const keel_sched_batch_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    uint32_t limit = view->default_limit;
    if (limit > view->available) limit = view->available;
    if (limit && p && p->batch_limit) {
        uint32_t requested = p->batch_limit(p->context, view);
        if (requested && requested < limit) return requested;
    }
    return limit;
}

bool kova_sched_edf_enqueue(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    (void)worker;
    (void)task;
    return false;
}

keel_sl_task_layout_t* kova_sched_edf_try_take(ws_worker_t* worker) {
    (void)worker;
    return NULL;
}

bool kova_sched_edf_remove(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    (void)worker;
    (void)task;
    return false;
}
