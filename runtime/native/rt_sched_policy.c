#include "rt_sched_internal.h"

#include <stdlib.h>
#include <string.h>

uint32_t kova_sched_local_victim(uintptr_t nodes, uint32_t count, uint32_t thief, uint32_t fallback);

typedef uint32_t (*selector_t)(uint32_t count, uint32_t fallback);
typedef struct {
    uint32_t kind;
    size_t count;
    const uint32_t* entries;
    selector_t select;
} routing_t;

static uint32_t route_target(void* context, const keel_sched_submit_view_t* view) {
    const routing_t* route = context;
    if (route->kind == 3) return route->select(view->worker_count, view->default_target);
    if (route->kind == 2) return route->entries[view->default_target % route->count];
    return view->default_target;
}

static uint32_t route_victim(void* context, const keel_sched_steal_view_t* view) {
    const routing_t* route = context;
    if (route->kind != 1) return view->default_victim;
    return kova_sched_local_victim((uintptr_t)route->entries, view->worker_count,
                                   view->thief, view->default_victim);
}

typedef struct {
    keel_sched_policy_t policy;
    routing_t route;
} adapter_t;

/* Only the temporary descriptor borrows Kova memory. The installed policy
 * owns the table in the same allocation as the callbacks. */
uintptr_t kova_sched_adapter(uint32_t kind, uintptr_t entries, size_t count, selector_t select) {
    if (!kind || kind > 3 || (kind == 3 ? !select : (!entries || !count))) return 0;
    adapter_t* adapter = malloc(sizeof(*adapter));
    if (!adapter) return 0;
    adapter->route = (routing_t){kind, count, (const uint32_t*)entries, select};
    adapter->policy = (keel_sched_policy_t){
        .abi_version = KEEL_SCHED_POLICY_ABI_VERSION, .struct_size = sizeof(keel_sched_policy_t),
        .context = &adapter->route, .choose_target = route_target, .choose_victim = route_victim,
    };
    return (uintptr_t)adapter;
}

void kova_sched_adapter_release(uintptr_t adapter) { free((void*)adapter); }

static keel_sched_policy_t* copy_adapter(const keel_sched_policy_t* source, size_t workers) {
    const routing_t* route = source->context;
    if ((route->kind == 1 && route->count != workers) ||
        route->count > (SIZE_MAX - sizeof(adapter_t)) / sizeof(uint32_t)) return NULL;
    size_t bytes = route->count * sizeof(uint32_t);
    adapter_t* copy = malloc(sizeof(*copy) + bytes);
    if (!copy) return NULL;
    copy->policy = *source;
    copy->policy.context = &copy->route;
    copy->route = *route;
    if (bytes) memcpy(copy + 1, route->entries, bytes);
    copy->route.entries = (const uint32_t*)(copy + 1);
    return &copy->policy;
}


bool kova_sched_policy_init(ready_sched_t* sched, const keel_sched_options_t* options) {
    if (sched->started || sched->policy || sched->edf) return false;
    if (!options) return true;
    if (options->flags) return false;
    const keel_sched_policy_t* policy = options->policy;
    if (!policy) return true;
    if (policy->abi_version != KEEL_SCHED_POLICY_ABI_VERSION ||
        policy->struct_size < sizeof(*policy) || policy->flags) return false;
    if (policy->choose_target == route_target) {
        sched->policy = copy_adapter(policy, sched->num_workers);
        return sched->policy != NULL;
    }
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
