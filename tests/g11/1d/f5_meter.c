// TaskMgr owns the closure frame. Attach to its running task on the first
// poll and leave every subsequent transition to the metered scheduler.
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"

extern bool kova_execution_attach(uintptr_t, KovaExecutionMeter*);
extern void kova_execution_phase(uintptr_t, KovaExecutionPhase);

bool f5_attach(void) {
    static KovaExecutionMeter meter; // One measured continuation per process.
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (!ctx || !ctx->sched_task_view) return false;
    uintptr_t task = (uintptr_t)ctx->sched_task_view;
    kova_meter_init(&meter, 17, 64, 0);
    if (!kova_execution_attach(task, &meter)) return false;
    kova_execution_phase(task, KOVA_RUNNING);
    return true;
}

// F5_CAPS comes from inspect --progress on this binary's CBPIR.
bool f5_checkpoint(void) {
    return kova_sl_meter_checkpoint(1, 0, F5_CAPS) == 0;
}
