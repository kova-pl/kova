#include "rt_completion.h"
#include <stdlib.h>

void completion_retain(kova_io_completion_t *c) {
    uint32_t refs = atomic_load_explicit(&c->refs, memory_order_relaxed);
    do {
        if (!refs || refs == UINT32_MAX) abort();
    } while (!atomic_compare_exchange_weak_explicit(&c->refs, &refs, refs + 1,
                memory_order_relaxed, memory_order_relaxed));
}

void completion_release(kova_io_completion_t *c) {
    uint32_t refs = atomic_fetch_sub_explicit(&c->refs, 1, memory_order_acq_rel);
    if (!refs) abort();
    if (refs == 1) kova_completion_retire(c);
}

#include "kova/runtime/rt_io.h"
#include "rt_stackless_internal.h"

void kova_completion_bind(kova_io_completion_t *c, void *task, void *scheduler,
                          uint32_t slot, const kova_completion_binding_t *binding) {
    if (!task || !binding || !binding->validate || !binding->drop || c->registration) abort();
    c->scheduler = (uintptr_t)scheduler;
    c->task_slot = slot;
    c->registration = (uintptr_t)binding;
    atomic_store_explicit(&c->task, (uintptr_t)task, memory_order_release);
}

static void finalize_detach(kova_io_completion_t *c) {
    void *task = (void *)atomic_exchange_explicit(&c->task, 0, memory_order_acq_rel);
    const kova_completion_binding_t *binding = (void *)c->registration;
    if (task) binding->drop(c, task);
}

void kova_completion_detach(kova_io_completion_t *c) {
    uint32_t old = atomic_fetch_or_explicit(&c->bindings, KOVA_BIND_CLOSED, memory_order_acq_rel);
    if (!old) finalize_detach(c);
}

void kova_completion_unpin(kova_io_completion_t *c) {
    uint32_t old = atomic_fetch_sub_explicit(&c->bindings, 1, memory_order_acq_rel);
    if (!(old & KOVA_BIND_MASK)) abort();
    if (old == (KOVA_BIND_CLOSED | 1)) finalize_detach(c);
}

/* Each pin is covered by the caller's producer reference. */
void *kova_completion_pin(kova_io_completion_t *c) {
    uint32_t pins = atomic_load_explicit(&c->bindings, memory_order_acquire);
    do {
        if (pins >= KOVA_BIND_MASK) return NULL;
    } while (!atomic_compare_exchange_weak_explicit(&c->bindings, &pins, pins + 1,
                                                    memory_order_acq_rel, memory_order_acquire));
    void *task = (void *)atomic_load_explicit(&c->task, memory_order_acquire);
    if (!task) kova_completion_unpin(c);
    return task;
}

bool kova_completion_read(kova_io_completion_t *c, int32_t *status, int64_t *result) {
    if (atomic_load_explicit(&c->phase, memory_order_acquire) != KOVA_IO_RESULT_PUBLISHED)
        return false;
    if (status) *status = c->status;
    if (result) *result = c->result;
    return true;
}

kova_publish_result_t publish_completion(kova_io_completion_t *c, uint64_t slot, uint64_t wait,
                                         int32_t status, int64_t result, kova_completion_source_t source) {
    if (!slot || !wait || wait >> 48 || slot != c->slot_generation || wait != c->wait_generation)
        return KOVA_PUBLISH_STALE;
    uint32_t expected = KOVA_IO_REGISTERED;
    if (!atomic_compare_exchange_strong_explicit(&c->phase, &expected, KOVA_IO_COMPLETING,
                                                 memory_order_acq_rel, memory_order_acquire))
        return KOVA_PUBLISH_LOST;
    c->status = status;
    c->result = result;
    c->source = source;
    c->completed_ns = keel_monotonic_now_ns();
    atomic_store_explicit(&c->phase, KOVA_IO_RESULT_PUBLISHED, memory_order_release);

    void *task = kova_completion_pin(c);
    if (!task) return KOVA_PUBLISH_DETACHED;
    const kova_completion_binding_t *binding = (void *)c->registration;
    int32_t wake = KOVA_TC_WAKE_STALE;
    if (binding->validate(c, task)) {
        wake = kova_sl_tc_wake_gen(task, wait);
        if (wake == KOVA_TC_WAKE_PUBLISH)
            kova_sl_ready_publish_atomic((void *)c->scheduler, task, true);
    }
    kova_completion_unpin(c);
    if (wake == KOVA_TC_WAKE_PUBLISH) return KOVA_PUBLISH_QUEUED;
    if (wake == KOVA_TC_WAKE_EARLY) return KOVA_PUBLISH_EARLY;
    if (wake == KOVA_TC_WAKE_HELD) return KOVA_PUBLISH_HELD;
    return KOVA_PUBLISH_STALE;
}
