#pragma once

#include "kova/runtime/rt_resource.h"
#include "kova/runtime/rt_stackless.h"

#ifdef __cplusplus
#include <atomic>
#define KOVA_RT_ATOMIC(T) std::atomic<T>
#define KOVA_RT_CACHELINE alignas(64)
#else
#include <stdatomic.h>
#define KOVA_RT_ATOMIC(T) _Atomic(T)
#define KOVA_RT_CACHELINE _Alignas(64)
#endif
#include "rt_lightlock.h"

#ifdef __cplusplus
extern "C" {
#endif

#ifdef __cplusplus
#define KOVA_RT_ASSERT static_assert
#define KOVA_RT_ALIGNOF alignof
#else
#define KOVA_RT_ASSERT _Static_assert
#define KOVA_RT_ALIGNOF _Alignof
#endif
#define KOVA_RT_LAYOUT(type, bytes, alignment) \
    KOVA_RT_ASSERT(sizeof(type) == (bytes), #type " size"); \
    KOVA_RT_ASSERT(KOVA_RT_ALIGNOF(type) == (alignment), #type " alignment")
#define KOVA_RT_OFFSET(type, field, offset) \
    KOVA_RT_ASSERT(offsetof(type, field) == (offset), #type "." #field)

enum {
    KOVA_GROUP_MAX_DEPTH = 8,
    KOVA_TASK_SLOTS_PER_PAGE = 1024,
    KOVA_PARK_STRIPES = 64,
    KOVA_WORKER_INVALID = UINT16_MAX
};

typedef enum {
    KOVA_GROUP_OPEN, KOVA_GROUP_CLOSING, KOVA_GROUP_DRAINING, KOVA_GROUP_RETIRED
} kova_group_lifecycle_t;

typedef struct kova_resource_group kova_resource_group_t;
typedef struct kova_group_shared kova_group_shared_t;
typedef struct kova_resource_ledger kova_resource_ledger_t;
typedef struct kova_worker_group_state kova_worker_group_state_t;

typedef KOVA_RT_ATOMIC(kova_worker_group_state_t *)
    kova_worker_group_cell_t;
KOVA_RT_LAYOUT(kova_worker_group_cell_t, 8, 8);

struct kova_resource_group {
    KOVA_RT_CACHELINE uint64_t id;
    uint64_t generation;
    kova_resource_group_t *parent;
    uint32_t weight;
    uint32_t max_parallelism;
    uint64_t cpu_rate_ns;
    uint64_t cpu_burst_ns;
    uint64_t deadline_rate_ns;
    kova_resource_ledger_t *ledger;

    KOVA_RT_CACHELINE KOVA_RT_ATOMIC(uint64_t) refs;
    KOVA_RT_ATOMIC(uint32_t) lifecycle;
    uint32_t depth;
    uint32_t worker_count;
    uint32_t flags;
    kova_worker_group_cell_t *workers;
    kova_group_shared_t *shared;
    uint64_t io_bytes_per_sec;
    uint64_t io_ops_per_sec;
    uint32_t cleanup_bps;
    uint32_t reserved;
};
KOVA_RT_LAYOUT(kova_resource_group_t, 128, 64);
KOVA_RT_OFFSET(kova_resource_group_t, id, 0);
KOVA_RT_OFFSET(kova_resource_group_t, generation, 8);
KOVA_RT_OFFSET(kova_resource_group_t, parent, 16);
KOVA_RT_OFFSET(kova_resource_group_t, weight, 24);
KOVA_RT_OFFSET(kova_resource_group_t, max_parallelism, 28);
KOVA_RT_OFFSET(kova_resource_group_t, cpu_rate_ns, 32);
KOVA_RT_OFFSET(kova_resource_group_t, cpu_burst_ns, 40);
KOVA_RT_OFFSET(kova_resource_group_t, deadline_rate_ns, 48);
KOVA_RT_OFFSET(kova_resource_group_t, ledger, 56);
KOVA_RT_OFFSET(kova_resource_group_t, refs, 64);
KOVA_RT_OFFSET(kova_resource_group_t, lifecycle, 72);
KOVA_RT_OFFSET(kova_resource_group_t, depth, 76);
KOVA_RT_OFFSET(kova_resource_group_t, worker_count, 80);
KOVA_RT_OFFSET(kova_resource_group_t, flags, 84);
KOVA_RT_OFFSET(kova_resource_group_t, workers, 88);
KOVA_RT_OFFSET(kova_resource_group_t, shared, 96);
KOVA_RT_OFFSET(kova_resource_group_t, io_bytes_per_sec, 104);
KOVA_RT_OFFSET(kova_resource_group_t, io_ops_per_sec, 112);
KOVA_RT_OFFSET(kova_resource_group_t, cleanup_bps, 120);
KOVA_RT_OFFSET(kova_resource_group_t, reserved, 124);

/* Low three bits of sidecar.flags describe exclusive queue ownership. */
typedef enum {
    KOVA_QUEUE_NONE, KOVA_QUEUE_COMPLETION_INBOX, KOVA_QUEUE_MAIL_PINNED,
    KOVA_QUEUE_MAIL_STEALABLE, KOVA_QUEUE_DEQUE, KOVA_QUEUE_GROUP,
    KOVA_QUEUE_DISPATCH_LEASED
} kova_queue_owner_t;
#define KOVA_QUEUE_OWNER_MASK UINT16_C(7)

/* Scheduler-owned pages outlive individual task allocations. Only the live
 * task may use the platform's slab_next word as a slot pointer. */
typedef struct {
    kova_resource_group_t *group;
    uint64_t slot_generation;
    uint64_t ready_since_ns;
    uint16_t home_worker;
    uint16_t last_worker;
    uint16_t flags;
    uint8_t priority;
    uint8_t lane;
} kova_task_sched_sidecar_t;
KOVA_RT_LAYOUT(kova_task_sched_sidecar_t, 32, 8);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, group, 0);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, slot_generation, 8);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, ready_since_ns, 16);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, home_worker, 24);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, last_worker, 26);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, flags, 28);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, priority, 30);
KOVA_RT_OFFSET(kova_task_sched_sidecar_t, lane, 31);

typedef struct {
    KOVA_RT_ATOMIC(uint64_t) refs;
    KOVA_RT_ATOMIC(uint64_t) incarnation;
    KOVA_RT_ATOMIC(uint32_t) delivery_refs;
    KOVA_RT_ATOMIC(uint32_t) flags;
    void *meter;
    void *completion;
    void *resource_ticket;
    void *sample;
    uint32_t slot_index;
    uint32_t next_free;
} kova_task_slot_meta_t;
KOVA_RT_LAYOUT(kova_task_slot_meta_t, 64, 8);
KOVA_RT_OFFSET(kova_task_slot_meta_t, refs, 0);
KOVA_RT_OFFSET(kova_task_slot_meta_t, incarnation, 8);
KOVA_RT_OFFSET(kova_task_slot_meta_t, delivery_refs, 16);
KOVA_RT_OFFSET(kova_task_slot_meta_t, flags, 20);
KOVA_RT_OFFSET(kova_task_slot_meta_t, meter, 24);
KOVA_RT_OFFSET(kova_task_slot_meta_t, completion, 32);
KOVA_RT_OFFSET(kova_task_slot_meta_t, resource_ticket, 40);
KOVA_RT_OFFSET(kova_task_slot_meta_t, sample, 48);
KOVA_RT_OFFSET(kova_task_slot_meta_t, slot_index, 56);
KOVA_RT_OFFSET(kova_task_slot_meta_t, next_free, 60);

typedef struct kova_task_slot kova_task_slot_t;
struct kova_task_slot {
    kova_task_sched_sidecar_t hot;
    kova_task_slot_meta_t meta;
    struct sl_pressure* pressure;
    uint64_t frame_bytes;
    kova_task_slot_t* next;
    void* task;
};

/* Allocate these separately with cache-line alignment. Stripe depth changes
 * at park/held commitment, independently of wait-list registration. */
typedef struct {
    KOVA_RT_CACHELINE KOVA_RT_ATOMIC(uint64_t) frame_live;
    KOVA_RT_ATOMIC(uint64_t) frame_peak;
    KOVA_RT_ATOMIC(uint64_t) chunk_committed;
    KOVA_RT_ATOMIC(uint64_t) inline_live;
    KOVA_RT_ATOMIC(uint64_t) heap_live;
    KOVA_RT_ATOMIC(uint64_t) pending_reclaim;
    KOVA_RT_ATOMIC(uint64_t) retained_cache;
    KOVA_RT_ATOMIC(uint64_t) reserved;
} kova_frame_counters_t;
KOVA_RT_LAYOUT(kova_frame_counters_t, 64, 64);
KOVA_RT_OFFSET(kova_frame_counters_t, frame_live, 0);
KOVA_RT_OFFSET(kova_frame_counters_t, frame_peak, 8);
KOVA_RT_OFFSET(kova_frame_counters_t, chunk_committed, 16);
KOVA_RT_OFFSET(kova_frame_counters_t, inline_live, 24);
KOVA_RT_OFFSET(kova_frame_counters_t, heap_live, 32);
KOVA_RT_OFFSET(kova_frame_counters_t, pending_reclaim, 40);
KOVA_RT_OFFSET(kova_frame_counters_t, retained_cache, 48);
KOVA_RT_OFFSET(kova_frame_counters_t, reserved, 56);

typedef struct {
    KOVA_RT_CACHELINE keel_lightlock_t gate;
    uint64_t parked;
    uint64_t ready_held;
    uint64_t registered;
} kova_park_stripe_t;
KOVA_RT_LAYOUT(kova_park_stripe_t, 64, 64);
KOVA_RT_OFFSET(kova_park_stripe_t, gate, 0);
KOVA_RT_OFFSET(kova_park_stripe_t, parked, 8);
KOVA_RT_OFFSET(kova_park_stripe_t, ready_held, 16);
KOVA_RT_OFFSET(kova_park_stripe_t, registered, 24);

struct kova_resource_owner;
void *kova_owned_slab_alloc(
    keel_async_slab_t *slab,
    size_t bytes,
    struct kova_resource_owner *owner);

void kova_owned_slab_destroy(
    keel_async_slab_t *slab,
    struct kova_resource_owner *owner);

typedef enum {
    KOVA_RES_LIVE_TASK = 0,
    KOVA_RES_TASK_RECORD,
    KOVA_RES_FRAME_BYTES,
    KOVA_RES_HEAP_FALLBACK,
    KOVA_RES_FD_HANDLE,
    KOVA_RES_IO_OUTSTANDING,
    KOVA_RES_IO_BYTES,
    KOVA_RES_TIMER,
    KOVA_RES_CHANNEL_STORAGE,
    KOVA_RES_CPU,
    KOVA_RES_CLEANUP,
    KOVA_RES_COUNT
} kova_resource_kind_t;

typedef enum {
    KOVA_TICKET_EMPTY, KOVA_TICKET_RESERVED, KOVA_TICKET_COMMITTED,
    KOVA_TICKET_SETTLED, KOVA_TICKET_ROLLED_BACK
} kova_ticket_state_t;

typedef enum {
    KOVA_PRESSURE_NORMAL, KOVA_PRESSURE_SOFT, KOVA_PRESSURE_HIGH,
    KOVA_PRESSURE_CRITICAL, KOVA_PRESSURE_HARD, KOVA_PRESSURE_DRAINING
} kova_pressure_t;

/* A live ticket has one owner. Terminal settlement or rollback consumes it. */
typedef struct {
    KOVA_RT_CACHELINE uint64_t hard_limit;
    uint64_t soft_limit;
    KOVA_RT_ATOMIC(uint64_t) reserved;
    KOVA_RT_ATOMIC(uint64_t) logical_live;
    KOVA_RT_ATOMIC(uint64_t) peak;
    KOVA_RT_ATOMIC(uint64_t) rejected;
    KOVA_RT_ATOMIC(uint64_t) settled;
    uint64_t flags;
} kova_resource_cell_t;
KOVA_RT_LAYOUT(kova_resource_cell_t, 64, 64);
KOVA_RT_OFFSET(kova_resource_cell_t, hard_limit, 0);
KOVA_RT_OFFSET(kova_resource_cell_t, soft_limit, 8);
KOVA_RT_OFFSET(kova_resource_cell_t, reserved, 16);
KOVA_RT_OFFSET(kova_resource_cell_t, logical_live, 24);
KOVA_RT_OFFSET(kova_resource_cell_t, peak, 32);
KOVA_RT_OFFSET(kova_resource_cell_t, rejected, 40);
KOVA_RT_OFFSET(kova_resource_cell_t, settled, 48);
KOVA_RT_OFFSET(kova_resource_cell_t, flags, 56);

typedef struct {
    uint64_t resource_id;
    uint64_t generation;
    uint64_t amount;
    uint64_t serial;
    uint32_t kind;
    KOVA_RT_ATOMIC(uint32_t) state;
    void *owner;
} kova_resource_ticket_t;
KOVA_RT_LAYOUT(kova_resource_ticket_t, 48, 8);
KOVA_RT_OFFSET(kova_resource_ticket_t, resource_id, 0);
KOVA_RT_OFFSET(kova_resource_ticket_t, generation, 8);
KOVA_RT_OFFSET(kova_resource_ticket_t, amount, 16);
KOVA_RT_OFFSET(kova_resource_ticket_t, serial, 24);
KOVA_RT_OFFSET(kova_resource_ticket_t, kind, 32);
KOVA_RT_OFFSET(kova_resource_ticket_t, state, 36);
KOVA_RT_OFFSET(kova_resource_ticket_t, owner, 40);

typedef struct {
    uint64_t amount[KOVA_RES_COUNT];
    uint64_t physical_bytes;
} kova_resource_request_t;
KOVA_RT_LAYOUT(kova_resource_request_t, 96, 8);
KOVA_RT_OFFSET(kova_resource_request_t, amount, 0);
KOVA_RT_OFFSET(kova_resource_request_t, physical_bytes, 88);

typedef struct kova_resource_txn kova_resource_txn_t;

int32_t kova_resource_reserve(
    kova_resource_group_t *group,
    const kova_resource_request_t *request,
    kova_resource_txn_t *txn);

void kova_resource_commit(kova_resource_txn_t *txn);
void kova_resource_rollback(kova_resource_txn_t *txn);

bool kova_resource_settle(
    kova_resource_ticket_t *ticket,
    uint64_t actual);

#ifdef __cplusplus
}
#endif
