#pragma once

#include "rt_resource_internal.h"

#ifdef __cplusplus
extern "C" {
#endif

/* A producer holds a record reference across publication. Only the
 * REGISTERED -> COMPLETING winner writes results or schedules a wake.
 * A target binding separately pins the task and scheduler, never a frame. */
typedef enum {
    KOVA_COMPLETION_CHANNEL = 1,
    KOVA_COMPLETION_FD,
    KOVA_COMPLETION_OFFLOAD,
    KOVA_COMPLETION_TIMER,
    KOVA_COMPLETION_CANCEL,
    KOVA_COMPLETION_DEADLINE,
    KOVA_COMPLETION_CLOSED,
    KOVA_COMPLETION_SHUTDOWN
} kova_completion_source_t;

typedef enum {
    KOVA_PUBLISH_STALE = 0,
    KOVA_PUBLISH_LOST,
    KOVA_PUBLISH_EARLY,
    KOVA_PUBLISH_HELD,
    KOVA_PUBLISH_QUEUED,
    KOVA_PUBLISH_DETACHED
} kova_publish_result_t;

typedef struct kova_io_completion kova_io_completion_t;

kova_publish_result_t publish_completion(
    kova_io_completion_t *completion,
    uint64_t slot_generation,
    uint64_t wait_generation,
    int32_t status,
    int64_t result,
    kova_completion_source_t source);

typedef enum {
    KOVA_IO_REGISTERED = 0,
    KOVA_IO_COMPLETING = 1,
    KOVA_IO_RESULT_PUBLISHED = 2,
    KOVA_IO_RETIRED = 3
} kova_io_phase_t;

struct kova_io_completion {
    KOVA_RT_CACHELINE KOVA_RT_ATOMIC(uint32_t) refs;
    KOVA_RT_ATOMIC(uint32_t) phase;
    uint64_t pool_generation;
    uint64_t slot_generation;
    uint64_t wait_generation;
    KOVA_RT_ATOMIC(uintptr_t) task;
    uintptr_t scheduler;
    uint32_t task_slot;
    uint16_t home_worker;
    uint16_t flags;
    KOVA_RT_ATOMIC(uint32_t) bindings;
    uint32_t reserved0;

    KOVA_RT_CACHELINE int64_t result;
    int32_t status;
    uint32_t source;
    uint64_t completed_ns;
    uintptr_t registration;
    uintptr_t owner_ticket;
    uintptr_t sample;
    KOVA_RT_ATOMIC(uintptr_t) next;
    uint32_t pool_index;
    uint32_t result_flags;
};
KOVA_RT_LAYOUT(kova_io_completion_t, 128, 64);
KOVA_RT_OFFSET(kova_io_completion_t, refs, 0);
KOVA_RT_OFFSET(kova_io_completion_t, phase, 4);
KOVA_RT_OFFSET(kova_io_completion_t, pool_generation, 8);
KOVA_RT_OFFSET(kova_io_completion_t, slot_generation, 16);
KOVA_RT_OFFSET(kova_io_completion_t, wait_generation, 24);
KOVA_RT_OFFSET(kova_io_completion_t, task, 32);
KOVA_RT_OFFSET(kova_io_completion_t, scheduler, 40);
KOVA_RT_OFFSET(kova_io_completion_t, task_slot, 48);
KOVA_RT_OFFSET(kova_io_completion_t, home_worker, 52);
KOVA_RT_OFFSET(kova_io_completion_t, flags, 54);
KOVA_RT_OFFSET(kova_io_completion_t, bindings, 56);
KOVA_RT_OFFSET(kova_io_completion_t, reserved0, 60);
KOVA_RT_OFFSET(kova_io_completion_t, result, 64);
KOVA_RT_OFFSET(kova_io_completion_t, status, 72);
KOVA_RT_OFFSET(kova_io_completion_t, source, 76);
KOVA_RT_OFFSET(kova_io_completion_t, completed_ns, 80);
KOVA_RT_OFFSET(kova_io_completion_t, registration, 88);
KOVA_RT_OFFSET(kova_io_completion_t, owner_ticket, 96);
KOVA_RT_OFFSET(kova_io_completion_t, sample, 104);
KOVA_RT_OFFSET(kova_io_completion_t, next, 112);
KOVA_RT_OFFSET(kova_io_completion_t, pool_index, 120);
KOVA_RT_OFFSET(kova_io_completion_t, result_flags, 124);

/* Close admission to new pins before detach. The last pin finalizes it. */
#define KOVA_BIND_CLOSED UINT32_C(0x80000000)
#define KOVA_BIND_MASK   UINT32_C(0x7fffffff)

void completion_retain(kova_io_completion_t *completion);
void completion_release(kova_io_completion_t *completion);
void kova_completion_retire(kova_io_completion_t *completion);

int32_t kova_reactor_wait_fd_completion(
    void *reactor,
    int64_t fd,
    uint32_t events,
    void *cancel,
    uint64_t deadline_ns,
    kova_io_completion_t *completion,
    void **out_handle);

typedef enum {
    KOVA_SUB_REMOVED,
    KOVA_SUB_FIRING,
    KOVA_SUB_ALREADY_REMOVED
} kova_sub_detach_result_t;

kova_sub_detach_result_t
kova_cancel_detach_async(void *subscription);

typedef struct {
    size_t max_running;
    size_t max_queued;
    size_t max_admission_waiters;
    uint64_t max_pending_bytes;
    uint64_t max_wait_ns;
} kova_offload_limits_t;
KOVA_RT_LAYOUT(kova_offload_limits_t, 40, 8);
KOVA_RT_OFFSET(kova_offload_limits_t, max_running, 0);
KOVA_RT_OFFSET(kova_offload_limits_t, max_queued, 8);
KOVA_RT_OFFSET(kova_offload_limits_t, max_admission_waiters, 16);
KOVA_RT_OFFSET(kova_offload_limits_t, max_pending_bytes, 24);
KOVA_RT_OFFSET(kova_offload_limits_t, max_wait_ns, 32);

typedef struct {
    KOVA_RT_CACHELINE KOVA_RT_ATOMIC(uintptr_t) incoming;
    KOVA_RT_ATOMIC(uint32_t) depth;
    KOVA_RT_ATOMIC(uint32_t) pending;
    uint64_t published;

    KOVA_RT_CACHELINE uintptr_t consumer_head;
    uintptr_t consumer_tail;
    uint64_t consumed;
    uint64_t spill_count;
    uint64_t max_depth;
} kova_completion_inbox_t;
KOVA_RT_LAYOUT(kova_completion_inbox_t, 128, 64);
KOVA_RT_OFFSET(kova_completion_inbox_t, incoming, 0);
KOVA_RT_OFFSET(kova_completion_inbox_t, depth, 8);
KOVA_RT_OFFSET(kova_completion_inbox_t, pending, 12);
KOVA_RT_OFFSET(kova_completion_inbox_t, published, 16);
KOVA_RT_OFFSET(kova_completion_inbox_t, consumer_head, 64);
KOVA_RT_OFFSET(kova_completion_inbox_t, consumer_tail, 72);
KOVA_RT_OFFSET(kova_completion_inbox_t, consumed, 80);
KOVA_RT_OFFSET(kova_completion_inbox_t, spill_count, 88);
KOVA_RT_OFFSET(kova_completion_inbox_t, max_depth, 96);

#ifdef __cplusplus
}
#endif
