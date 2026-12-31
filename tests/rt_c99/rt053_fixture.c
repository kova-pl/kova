#include "rt053_fixture.h"

#include <string.h>

static _Atomic uint64_t now;

void rt053_clock_set(uint64_t now_ns) {
    atomic_store_explicit(&now, now_ns, memory_order_release);
}

uint64_t rt053_clock_now(void) {
    return atomic_load_explicit(&now, memory_order_acquire);
}

void rt053_stamp(kova_latency_sample_t *sample, kova_latency_stage_t stage) {
    if (!sample || (unsigned)stage > KOVA_T7_RESUMED) return;
    sample->t[stage] = rt053_clock_now();
    sample->valid_mask |= (uint8_t)(1u << stage);
}

void rt053_completion_init(kova_io_completion_t *record, uint64_t pool_generation,
                           uint64_t slot_generation, uint64_t wait_generation) {
    memset(record, 0, sizeof(*record));
    atomic_init(&record->refs, 1);
    atomic_init(&record->phase, KOVA_IO_REGISTERED);
    atomic_init(&record->task, 0);
    atomic_init(&record->bindings, 0);
    atomic_init(&record->next, 0);
    record->pool_generation = pool_generation;
    record->slot_generation = slot_generation;
    record->wait_generation = wait_generation;
    record->home_worker = KOVA_WORKER_INVALID;
}

#ifdef KOVA_RT_TEST_HOOKS
static _Atomic(rt053_hook_fn) current_hook;

void rt053_set_hook(rt053_hook_fn hook) {
    atomic_store_explicit(&current_hook, hook, memory_order_release);
}

void rt053_test_hook(rt053_hook_t point, void *task, uint64_t generation) {
    rt053_hook_fn hook = atomic_load_explicit(&current_hook, memory_order_acquire);
    if (hook) hook(point, task, generation);
}
#endif
