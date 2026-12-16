#include "../runtime/native/rt_sched_deque.h"
#include "../runtime/native/rt_sched_home.h"
#include "../runtime/native/rt_sched_park.h"
#include "../runtime/native/rt_stack_quota.h"
#include "../runtime/native/rt_stackless_internal.h"
#include "../runtime/native/rt_causal_internal.h"
#include "../runtime/native/rt_task_local_internal.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_keel_abi.h"
#include <stdlib.h>

/* Bootstrap compiler tasks use dedicated stacks until the Kova runtime links. */
bool kova_home_stack_enabled(void) { return false; }

size_t kova_freeze_stack(kova_frozen_stack_t* image, keel_stack_t* stack,
                         keel_machine_ctx_t* machine, size_t redzone) {
    (void)image; (void)stack; (void)machine; (void)redzone;
    return 0;
}

size_t kova_thaw_stack(kova_frozen_stack_t* image, keel_stack_t* stack) {
    (void)image; (void)stack;
    return 0;
}

int32_t kova_home_stack_prepare(kova_home_stack_t* state, keel_exec_rec_t* rec,
                               keel_stack_pool_t* pool, void* home, bool worker_home) {
    (void)state; (void)rec; (void)pool; (void)home; (void)worker_home;
    abort();
}

bool kova_home_stack_return(kova_home_stack_t* state, keel_exec_rec_t* rec,
                           keel_stack_pool_t* pool, bool was_shared) {
    (void)state; (void)rec; (void)pool; (void)was_shared;
    abort();
}

/* Keep bootstrap pool accounting and use a single mapping per acquisition. */
keel_stack_t* kova_stack_quota_acquire(keel_stack_quota_t* quota, keel_os_mutex_t* gate, size_t capacity) {
    (void)capacity;
    keel_stack_t* stack = kova_stack_os_create(1);
    if (stack) {
        keel_os_mutex_lock(gate);
        ++quota->stats.live_stacks;
        ++quota->stats.total_allocated;
        keel_os_mutex_unlock(gate);
    }
    return stack;
}

void kova_stack_quota_release(keel_stack_quota_t* quota, keel_os_mutex_t* gate, keel_stack_t* stack,
                             bool cache, size_t capacity, size_t watermark) {
    (void)cache; (void)capacity; (void)watermark;
    keel_os_mutex_lock(gate);
    --quota->stats.live_stacks;
    keel_os_mutex_unlock(gate);
    kova_stack_os_destroy(stack);
}

/* The bootstrap compiler can fall back to the scheduler injection queue
 * before it has compiled the Kova runtime archive. */
bool kova_sched_deque_push(kova_sched_deque_t* deque, uintptr_t task) {
    (void)deque;
    (void)task;
    return false;
}

uintptr_t kova_sched_deque_pop(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

uintptr_t kova_sched_deque_steal(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

uint32_t kova_sched_park_begin(kova_sched_park_t* park) {
    uint32_t epoch = atomic_load(&park->epoch);
    atomic_fetch_add(&park->sleepers, 1);
    return epoch;
}

void kova_sched_park_end(kova_sched_park_t* park) {
    atomic_fetch_sub(&park->sleepers, 1);
}

void kova_sched_park_wait(kova_sched_park_t* park, uint32_t epoch, uint64_t deadline_ns) {
    kova_sched_os_wait(&park->epoch, epoch, deadline_ns);
}

void kova_sched_park_publish(kova_sched_park_t* park, size_t count) {
    atomic_fetch_add(&park->epoch, 1);
    uint32_t sleepers = atomic_load(&park->sleepers);
    if (sleepers) kova_sched_os_wake(&park->epoch, count < sleepers ? (uint32_t)count : sleepers);
}

/* The stage-1 link precedes compilation of the full timer wheel. */
void kova_timer_insert(keel_deadline_queue_t* queue, keel_timer_node_t* node, uint64_t deadline) {
    keel_timer_node_t* prev = NULL;
    keel_timer_node_t** link = &queue->buckets[0].head;
    while (*link && (*link)->deadline <= deadline) {
        prev = *link;
        link = &prev->next;
    }
    *node = (keel_timer_node_t){queue, prev, *link, deadline};
    if (*link) (*link)->prev = node;
    *link = node;
}

bool kova_timer_remove(keel_deadline_queue_t* queue, keel_timer_node_t* node) {
    if (node->queue != queue) return false;
    if (node->prev) node->prev->next = node->next;
    else queue->buckets[0].head = node->next;
    if (node->next) node->next->prev = node->prev;
    node->queue = NULL;
    node->prev = node->next = NULL;
    return true;
}

uint64_t kova_timer_next(keel_deadline_queue_t* queue) {
    keel_timer_node_t* head = queue->buckets[0].head;
    return head ? head->deadline : 0;
}

keel_timer_node_t* kova_timer_pop(keel_deadline_queue_t* queue, uint64_t now) {
    keel_timer_node_t* head = queue->buckets[0].head;
    if (!head || head->deadline > now) return NULL;
    kova_timer_remove(queue, head);
    return head;
}

/* Stage-1 uses these three scalar operations while emitting kova_rt_core. */
static memory_order seed_order(keel_mem_order_t order) {
    switch (order) {
        case KEEL_MEM_RELAXED: return memory_order_relaxed;
        case KEEL_MEM_ACQUIRE: return memory_order_acquire;
        case KEEL_MEM_RELEASE: return memory_order_release;
        case KEEL_MEM_ACQ_REL: return memory_order_acq_rel;
        default: return memory_order_seq_cst;
    }
}

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* cell, keel_mem_order_t order) {
    return atomic_load_explicit((const _Atomic int64_t*)&cell->value, seed_order(order));
}

void keel_atomic_i64_store(keel_atomic_i64_t* cell, int64_t value, keel_mem_order_t order) {
    atomic_store_explicit((_Atomic int64_t*)&cell->value, value, seed_order(order));
}

int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* cell, int64_t delta, keel_mem_order_t order) {
    return atomic_fetch_add_explicit((_Atomic int64_t*)&cell->value, delta, seed_order(order));
}

/* The portable compiler uses stackful tasks. Resolve stackless references
 * from the native archives until Stage-1 produces the Kova scheduler. */
bool kova_sl_runs_here(keel_sl_sched_t* sched) { (void)sched; return false; }
keel_async_slab_t* kova_sl_current_slab(void) { return NULL; }
keel_async_frame_hdr_t** keel_async_frame_slot(void) { return NULL; }
keel_task_causal_slot_t* keel_stackless_causal_slot(void) { return NULL; }
keel_task_local_t** keel_stackless_task_local_slot(void) { return NULL; }
uint64_t* keel_stackless_owner_id_slot(void) { return NULL; }

keel_sl_sched_t* keel_sl_sched_create(size_t workers, size_t limit) {
    (void)workers; (void)limit;
    abort();
}
keel_sl_sched_t* keel_sl_sched_create_local(size_t limit) { (void)limit; abort(); }
void keel_sl_sched_destroy(keel_sl_sched_t* sched) { (void)sched; abort(); }
int32_t keel_sl_sched_spawn(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry, void* arg) {
    (void)sched; (void)entry; (void)arg;
    abort();
}
int32_t keel_sl_sched_wait_idle(keel_sl_sched_t* sched, int64_t deadline) {
    (void)sched; (void)deadline;
    abort();
}
void keel_sl_record_stackful_fallback(void) { abort(); }

void kova_sl_wait_wake(void* task, int32_t status) { (void)task; (void)status; abort(); }
void kova_sl_read_stats(keel_sl_sched_t* sched, keel_sl_stats_t* stats, bool global) {
    (void)global;
    if (sched) abort();
    *stats = (keel_sl_stats_t){0};
}

/* The seed's virtual-thread handle holds a single stackful scheduler. */
int64_t keel_vthread_isolated_create(int64_t workers, int64_t limit) {
    if (workers < 0 || limit < 0) return 0;
    return (int64_t)(intptr_t)keel_ws_sched_create((size_t)workers, (size_t)limit);
}

void keel_vthread_destroy(int64_t handle) {
    keel_ws_sched_destroy((keel_ws_sched_t*)(intptr_t)handle);
}

int64_t keel_vthread_scope_create(int64_t handle, int64_t deadline) {
    if (!handle || deadline < 0) return 0;
    return (int64_t)(intptr_t)keel_vscope_create_ws((keel_ws_sched_t*)(intptr_t)handle, NULL, deadline);
}

int64_t keel_vthread_scope_join(int64_t handle) {
    return handle ? keel_vscope_join((keel_vscope_t*)(intptr_t)handle) : -1;
}

void keel_vthread_scope_destroy(int64_t handle) { keel_vscope_destroy((keel_vscope_t*)(intptr_t)handle); }
