// Link against the native keel_rt and kova_rt_core archives.
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "../task_envelope.h"

#include <assert.h>

static void stackful_child(void* arg) {
    const keel_task_envelope_64b_t* parent = arg;
    const keel_task_envelope_64b_t* own = keel_obs_task_envelope_current();
    assert(own != parent && own->span_id == 20);
    assert(keel_obs_task_trace_set(4, 5, 30));
    assert(own->span_id == 30 && parent->span_id == 20);
}

static void* stackless_parent(void* arg) {
    const keel_task_envelope_64b_t* outer = arg;
    const keel_task_envelope_64b_t* own = keel_obs_task_envelope_current();
    assert(own != outer && own->span_id == 10);
    assert(keel_obs_task_trace_set(2, 3, 20));

    int64_t manager = keel_vthread_local_create(0);
    assert(manager);
    assert(keel_vthread_spawn_native(manager, stackful_child, (void*)own) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, 0) == 1);
    assert(keel_obs_task_envelope_current() == own && own->span_id == 20);
    keel_vthread_destroy(manager);
    return NULL;
}

int main(void) {
    assert(keel_obs_task_trace_set(1, 2, 10));
    const keel_task_envelope_64b_t* outer = keel_obs_task_envelope_current();
    int64_t manager = keel_vthread_local_create(0);
    assert(manager);
    assert(keel_vthread_spawn_stackless(manager, stackless_parent, (void*)outer) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, 0) == 1);
    assert(keel_obs_task_envelope_current() == outer && outer->span_id == 10);
    keel_vthread_destroy(manager);
}
