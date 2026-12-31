#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdatomic.h>

#include "kova/runtime/abi_layout_asserts.h"
#include "rt_stackless_internal.h"
#include "rt_sched_internal.h"
#include "task_envelope.h"

/* Note: Private C structs defined inside runtime/native/rt_stackless_{pal,park}.c
 * are also compile-checked directly from their verbatim source definitions by
 * test_abi_layout_gen.py::test_private_c_structs_match_verbatim_runtime_defs.
 * The typedefs below mirror Kova @repr(.c) records (TaskGroup, ReactorWait,
 * Watch, Timer, CloseWait, Shard) and permit prefix for LP64 parity checks. */
typedef struct {
    void* cpu_gate;
    uintptr_t cpu, sched;
    _Atomic uintptr_t stackless;
    size_t workers, max_tasks;
    bool isolated;
    _Atomic bool shutdown;
    bool draining, pump_sl, retiring, drained;
    uint64_t owner;
    int64_t id;
    uintptr_t next;
    _Atomic uint64_t admission;
    _Atomic uint64_t cleanup_failure;
    _Atomic uint64_t offloads;
    void* sl_gate;
} test_sl_manager_view_t;

typedef struct {
    void* group;
    keel_sl_init_fn_t init_fn;
    void* arg;
    void* out;
    uintptr_t ledger;
} test_sl_scope_child_desc_t;

typedef struct {
    void* task;
    void* desc;
    void* done;
} test_sl_permit_job_prefix_t;

typedef struct {
    uint8_t drain[40];
    uintptr_t ws;
    uintptr_t local;
    uintptr_t cancel;
    uintptr_t active;
    uintptr_t limit;
    bool detached;
    bool sticky;
    bool closing;
    bool canceled;
    bool failed_fast;
    bool has_failure;
    bool failure_oom;
    int32_t first_status;
    int64_t first_failure;
    int64_t last_failure;
    int64_t manager;
    uintptr_t pending;
} test_task_group_prefix_t;

typedef struct { size_t target; size_t ops; } test_wake_t;
typedef struct {
    test_wake_t waker;
    size_t callback;
    size_t ctx;
    size_t timer;
    void* shard;
    void* watch;
    void* watch_next;
    void* timer_child;
    void* timer_sibling;
    void* timer_prev;
    void* wake_next;
    uint64_t deadline;
    uint32_t events;
    int32_t result;
    int32_t timer_result;
} test_reactor_wait_t;

typedef struct {
    test_reactor_wait_t wait;
    void* gate;
    void* callback_done;
    size_t subscription;
    void* owner;
    bool callback_in_flight;
} test_timer_t;

typedef struct {
    void* waiters;
    int64_t fd;
    size_t generation;
    uint32_t events;
    uint32_t ready;
    uint32_t installed;
    bool registered;
    bool armed;
    void* fd_next;
    void* gen_next;
    void* change_next;
    void* change_prev;
    bool change_queued;
    size_t owner_link[4];
} test_watch_t;

typedef struct {
    void* next;
    int64_t fd;
    int32_t result;
    bool done;
    bool retire_only;
} test_close_wait_t;

typedef struct {
    int64_t handles[3];
    void* gate;
    test_wake_t drain;
    size_t thread;
    size_t users;
    size_t generation;
    size_t by_fd;
    size_t by_gen;
    size_t buckets;
    size_t count;
    void* timers;
    void* canceled;
    void* changes;
    void* change_tail;
    void* close_done;
    void* pending_closes;
    size_t poll_events;
    size_t poll_native;
    size_t poll_capacity;
    int32_t kind;
    bool stopping;
    bool driver_alive;
    bool polling;
    bool control_pending;
    uint64_t owner;
    bool driving;
} test_shard_t;

typedef struct {
    union {
        keel_task_ctx_t ctx;
        struct {
            uint8_t _ctx_bytes[KEEL_TASK_CTX_PAYLOAD_BYTES];
            _Alignas(max_align_t) uint8_t inline_frame[KEEL_TASK_INLINE_FRAME_BYTES];
            void* inherited_cancel;
            void* saved_cancel;
            void* saved_envelope;
            void* bound_carrier;
            struct { _Atomic size_t claimed; _Atomic uint32_t gen; _Atomic uint32_t wait_reg_gen; } wake_target;
            _Atomic(void*) tw_sleep_entry;
            _Alignas(8) _Atomic uint64_t ctrl;
            void* slab_next;
            _Atomic uint8_t wait_mode;
            uint8_t ever_atomic;
            _Atomic uint8_t force_destroy;
            bool started;
            int16_t slab_owner_idx;
            uint8_t slab_in_cache;
            uint8_t live_linked;
            _Atomic uint32_t enum_refs;
            uint16_t live_shard;
            uint16_t live_pad;
            _Atomic(void*)* live_slot_ptr;
        };
    };
} test_sl_task_platform_t;

typedef struct {
    kova_tw_entry_t tw;
    uintptr_t sched_handle;
    void* task_view;
    void* pool;
    void* free_next;
    uint64_t wake_gen;
    _Atomic uint32_t detach_state;
    _Atomic uint32_t refs;
} test_sl_tw_sleep_entry_t;

/* Activate generated C11 _Static_assert checks for every single ABI record! */
KOVA_ABI_ASSERT_KEEL_SL_SCHED_LAYOUT_T(keel_sl_sched_layout_t)
KOVA_ABI_ASSERT_KEEL_SL_TASK_LAYOUT_T(keel_sl_task_layout_t)
KOVA_ABI_ASSERT_SL_MANAGER_VIEW_T(test_sl_manager_view_t)
KOVA_ABI_ASSERT_SL_SCOPE_CHILD_DESC_T(test_sl_scope_child_desc_t)
KOVA_ABI_ASSERT_SL_PERMIT_JOB_PREFIX_T(test_sl_permit_job_prefix_t)
KOVA_ABI_ASSERT_TASK_GROUP_PREFIX_T(test_task_group_prefix_t)
KOVA_ABI_ASSERT_REACTOR_WAIT_T(test_reactor_wait_t)
KOVA_ABI_ASSERT_WATCH_T(test_watch_t)
KOVA_ABI_ASSERT_TIMER_T(test_timer_t)
KOVA_ABI_ASSERT_CLOSE_WAIT_T(test_close_wait_t)
KOVA_ABI_ASSERT_SHARD_T(test_shard_t)
KOVA_ABI_ASSERT_KEEL_CONTEXT_FRAME_T(keel_context_frame_t)
KOVA_ABI_ASSERT_KEEL_TASK_ENVELOPE_64B_T(keel_task_envelope_64b_t)
KOVA_ABI_ASSERT_KEEL_CORO_FRAME_HDR_T(keel_coro_frame_hdr_t)
KOVA_ABI_ASSERT_KEEL_RUN_HEADER_T(keel_run_header_t)
KOVA_ABI_ASSERT_KEEL_TASK_CTX_T(keel_task_ctx_t)
KOVA_ABI_ASSERT_SL_TASK_PLATFORM_T(test_sl_task_platform_t)
KOVA_ABI_ASSERT_SL_TW_SLEEP_ENTRY_T(test_sl_tw_sleep_entry_t)

_Static_assert(KEEL_TASK_ENVELOPE_BYTES == KOVA_ABI_KEEL_TASK_ENVELOPE_BYTES, "envelope bytes");
_Static_assert(KEEL_TASK_CTX_PAYLOAD_BYTES == KOVA_ABI_KEEL_TASK_CTX_PAYLOAD_BYTES, "ctx payload");
_Static_assert(KEEL_TASK_INLINE_FRAME_BYTES == KOVA_ABI_KEEL_TASK_INLINE_FRAME_BYTES, "inline frame");
_Static_assert(KOVA_ABI_KEEL_SL_TASK_LAYOUT_T_LOGICAL_SIZE + sizeof(test_sl_task_platform_t) ==
               KOVA_ABI_KEEL_TASK_ALLOC_BYTES, "total task alloc == 1024B");

int main(void) {
    printf("ABI layout static_assert parity OK (fingerprint=0x%016llx, records=18, task_alloc=%uB)\n",
           (unsigned long long)KOVA_ABI_LAYOUT_FINGERPRINT_U64,
           (unsigned)(KOVA_ABI_KEEL_SL_TASK_LAYOUT_T_LOGICAL_SIZE + sizeof(test_sl_task_platform_t)));
    return 0;
}
