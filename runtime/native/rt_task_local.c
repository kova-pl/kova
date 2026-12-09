#include "keel/runtime/rt_types.h"
#include "rt_task_local_internal.h"

#if defined(__wasm__)
#include "rt_wasm_internal.h"
#else
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_wasm.h"
#include <stdlib.h>
#include <string.h>
#endif
#include <stdatomic.h>

/* A carrier owns one reference to its head. Each immutable snapshot owns
 * its predecessor, so children never reference another carrier's stack. */
struct keel_task_local {
    keel_task_local_t* previous;
    keel_cleanup_node_t cleanup;
    _Atomic size_t refs;
    int64_t id;
    size_t size;
    uint8_t bytes[];
};

#if defined(__wasm__)
bool keel_task_is_canceled(void);
KEEL_WASM_ABI uint64_t keel_task_deadline_ns(void) { return 0; }
#endif

KEEL_WASM_ABI bool keel_task_is_cancelled(void) {
#if !defined(__wasm__)
    const keel_cancel_state_t* cancel = keel_task_ambient_cancel();
    if (cancel &&
        (keel_cancel_is_canceled(cancel) ||
         (cancel->deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)cancel->deadline_ns))) {
        return true;
    }
#endif
    return keel_task_is_canceled();
}

static _Atomic int64_t next_id = 7; /* std.task reserves IDs 1 through 6. */

KEEL_WASM_ABI int64_t keel_task_local_create(void) {
    int64_t id = atomic_fetch_add_explicit(&next_id, 1, memory_order_relaxed);
    if (id <= 0) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local identities exhausted"));
    return id;
}

keel_task_local_t* keel_task_local_retain(keel_task_local_t* local) {
    if (local) atomic_fetch_add_explicit(&local->refs, 1, memory_order_relaxed);
    return local;
}

void keel_task_local_release(keel_task_local_t* local) {
    while (local && atomic_fetch_sub_explicit(&local->refs, 1, memory_order_acq_rel) == 1) {
        keel_task_local_t* previous = local->previous;
        free(local);
        local = previous;
    }
}

static void restore_local(void* context, keel_cleanup_reason_t reason);

static keel_task_local_t* current_local(void) {
#if defined(__wasm__)
    /* The waker switches the cleanup chain with the suspended frame. */
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev)
        if (node->fn == restore_local) return node->ctx;
    return NULL;
#else
    return *keel_task_local_current();
#endif
}

static void restore_local(void* context, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_task_local_t* local = context;
#if !defined(__wasm__)
    keel_task_local_t** current = keel_task_local_current();
    if (*current != local) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local scope out of order"));
    *current = keel_task_local_retain(local->previous);
#endif
    keel_task_local_release(local);
}

KEEL_WASM_ABI int64_t keel_task_local_push(int64_t id, int64_t value_address) {
    const keel_str_t* value = (const keel_str_t*)(intptr_t)value_address;
    size_t size = keel_str_len(*value);
    if (size > SIZE_MAX - sizeof(keel_task_local_t))
        keel_trap(KEEL_RT_TRAP_TEXT("task-local value too large"));
    keel_task_local_t* local = malloc(sizeof(*local) + size);
    if (!local) keel_trap(KEEL_RT_TRAP_TEXT("task-local allocation failed"));
#if defined(__wasm__)
    local->previous = keel_task_local_retain(current_local());
#else
    keel_task_local_t** current = keel_task_local_current();
    local->previous = *current;
    *current = local;
#endif
    local->id = id;
    local->size = size;
    atomic_init(&local->refs, 1);
    if (size) memcpy(local->bytes, keel_str_data(value), size);
    keel_cleanup_push(&local->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, restore_local, local);
    return (int64_t)(intptr_t)local;
}

KEEL_WASM_ABI void keel_task_local_pop(int64_t binding) {
    keel_task_local_t* local = (keel_task_local_t*)(intptr_t)binding;
    if (current_local() != local)
        keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local scope out of order"));
    keel_cleanup_pop(&local->cleanup);
    restore_local(local, KEEL_CLEANUP_NORMAL);
}

KEEL_WASM_ABI bool keel_task_local_get(int64_t id, int64_t out_address) {
    for (const keel_task_local_t* local = current_local(); local; local = local->previous) {
        if (local->id != id) continue;
        keel_str_value_copy((keel_str_t*)(intptr_t)out_address, local->bytes, local->size, 0);
        return true;
    }
    return false;
}
