#include "kova/runtime/rt_keel_abi.h"
#include <stdlib.h>

/* kova-seed gets these functions from seed_rt_core_compat.c. */
int64_t keel_vthread_local_create(int64_t max_tasks) { (void)max_tasks; abort(); }
void keel_vthread_scope_cancel(int64_t scope) { (void)scope; abort(); }
bool keel_vthread_scope_poll(int64_t scope) { (void)scope; abort(); }

bool kova_sched_deque_admit(void* deque, uintptr_t task, uint64_t queue) {
    (void)deque; (void)task; (void)queue;
    return false;
}
uint64_t kova_timer_next_absolute(void* q) { (void)q; return 0; }
int32_t kova_sl_local_step(void* handle) { (void)handle; return 0; }
int32_t kova_reactor_sleep_timed(void* reactor, uint64_t ns, void* cancel,
    void* cb, void* ctx, void** out_timer, uint64_t* out_raw) {
    (void)reactor; (void)ns; (void)cancel; (void)cb; (void)ctx;
    if (out_timer) *out_timer = NULL;
    if (out_raw) *out_raw = 0;
    return -1;
}
uint64_t kova_vthread_next_deadline(int64_t manager) { (void)manager; return 0; }
int64_t kova_vthread_cleanup_until(int64_t manager, uint64_t end) {
    (void)manager; (void)end;
    return 0;
}
void* kova_vthread_local_stackless(int64_t manager) { (void)manager; return NULL; }
