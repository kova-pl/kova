#include "kova/runtime/rt_keel_abi.h"
#include <assert.h>

typedef struct {
    void *task, *descriptor;
    void (*done)(int64_t);
    int ran, released;
} Job;
extern int32_t kova_sl_permit_reserve(int64_t, bool, keel_sl_init_fn_t, Job*);
extern void kova_sl_permit_resolve(Job*, bool);
extern int64_t kova_sl_scope_active(int64_t);

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    Job* job = arg;
    assert(ctx && !out && !job->released && !job->ran++);
    return NULL;
}
static void finish(int64_t addr) {
    Job* job = (Job*)(uintptr_t)addr;
    assert(job->ran && !job->released++);
}
int main(void) {
    int64_t mgr = keel_vthread_local_create(1);
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    Job abandoned = {0}, rejected = {0}, child = {.done = finish};
    assert(!kova_sl_permit_reserve(scope, true, init, &abandoned));
    assert(keel_vthread_active(mgr) == 1 && !keel_vthread_spawned(mgr));
    assert(kova_sl_permit_reserve(scope, true, init, &rejected) == KEEL_SPAWN_OVERLOADED);
    assert(kova_sl_scope_active(scope) == 1);
    kova_sl_permit_resolve(&abandoned, false);
    assert(!kova_sl_scope_active(scope) && !keel_vthread_active(mgr));
    assert(!kova_sl_permit_reserve(scope, true, init, &child));
    assert(keel_vthread_scope_join(scope) == -3);
    kova_sl_permit_resolve(&child, true);
    assert(keel_vthread_active(mgr) == 1 && keel_vthread_spawned(mgr) == 1);
    assert(keel_vthread_join(mgr, 0) && child.released == 1);
    assert(!keel_vthread_scope_join(scope));
    keel_vthread_scope_destroy(scope);
    keel_vthread_destroy(mgr);
}
