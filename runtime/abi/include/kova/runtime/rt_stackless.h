#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Tier 4 stackless execution uses backend-agnostic CBPIR state machines
 * (and legacy LLVM switched-resume coroutines until Track 4 removal).
 * The per-task segmented bump slab is independent of the scheduler. */
#define KEEL_ASYNC_FRAME_INITIAL (512u)
#define KEEL_ASYNC_FRAME_LIMIT (8u * 1024u * 1024u)
#define KEEL_SL_PENDING 1

typedef enum keel_poll_status {
    KEEL_POLL_READY    = 0, /* Frame completed; output written to out_ptr; trampoline destroys & pops to parent */
    KEEL_POLL_PENDING  = 1, /* Task parked on waiter/timer/yield; carrier returns to scheduler */
    KEEL_POLL_TAILCALL = 2, /* Child frame pushed onto ctx->active_frame; trampoline loops in O(1) OS stack */
} keel_poll_status_t;

/* Frame header flags (keel_coro_frame_hdr_t.flags) */
#define KEEL_CORO_HDR_HEAP_FALLBACK (1u << 0) /* Allocated via malloc fallback (non-LIFO / select branch) */
#define KEEL_CORO_HDR_HAS_DEFER     (1u << 1) /* Frame owns deferred cleanups (must drain cooperatively) */
#define KEEL_CORO_HDR_PINNED        (1u << 2) /* Task pinned to carrier OS thread (affine / !Send / TLS ref) */
#define KEEL_CORO_HDR_CANCELLING    (1u << 3) /* Frame currently draining cleanups on cancel/destroy */
#define KEEL_CORO_HDR_COMPLETED     (1u << 4) /* Output already written; destroy only frees storage */

typedef enum keel_sl_park_kind {
    KEEL_SL_PARK_NONE     = 0,
    KEEL_SL_PARK_YIELD    = 1, /* Re-enqueue immediately to ready queue */
    KEEL_SL_PARK_TIMER    = 2, /* Insert into scheduler deadline wheel (park_deadline_ns) */
    KEEL_SL_PARK_WAIT_OP  = 3, /* Parked on ctx->wait_op (sync/channel/select/mutex/sem/once/sf/vscope) */
    KEEL_SL_PARK_REACTOR  = 4, /* Parked on reactor fd/timer callback (net/tcp/http/reactor/watch) */
    KEEL_SL_PARK_OFFLOAD  = 5, /* Parked on blocking/CPU offload pool completion */
} keel_sl_park_kind_t;

/* Logical async backtrace record. Sits at fixed offset +16 inside
 * keel_coro_frame_hdr_t for zero-copy LLDB & heartbeat unwinding. */
typedef struct keel_async_frame_hdr {
    struct keel_async_frame_hdr* parent;
    const char* fn_name;
    uint32_t suspend_point;
    uint32_t frame_size;
} keel_async_frame_hdr_t;

typedef struct keel_task_ctx keel_task_ctx_t;
typedef struct keel_coro_frame_hdr keel_coro_frame_hdr_t;

typedef int32_t (*keel_coro_resume_fn_t)(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx);
typedef int32_t (*keel_coro_destroy_fn_t)(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx);
typedef keel_coro_frame_hdr_t* (*keel_sl_init_fn_t)(keel_task_ctx_t* ctx, void* arg, void* out);

/* Exact 48-byte C-ABI header (on 64-bit targets) at byte offset 0 of EVERY
 * lowered M23 coroutine frame. Payload starts at offset +48. */
struct keel_coro_frame_hdr {
    keel_coro_resume_fn_t   resume_fn;    /* +0  (8B) NULL once completed */
    keel_coro_destroy_fn_t  destroy_fn;   /* +8  (8B) runs active defers/cleanups + frees frame */
    keel_async_frame_hdr_t  async_hdr;    /* +16 (24B) parent(+16), fn_name(+24), suspend_point(+32), frame_size(+36) */
    uint32_t                state;        /* +40 (4B) 0=entry, 1..N=resume points, 0xFFFFFFFF=done */
    uint32_t                flags;        /* +44 (4B) KEEL_CORO_HDR_* */
};

typedef struct keel_async_slab_chunk {
    struct keel_async_slab_chunk* prev;
    size_t capacity;
    size_t used;
    uint64_t reserved; /* pads header to 32B (16B aligned) on 64-bit */
} keel_async_slab_chunk_t;

typedef struct keel_async_slab {
    keel_async_slab_chunk_t* current;
    size_t limit;
    size_t live;
    size_t peak;
} keel_async_slab_t;

typedef keel_async_slab_t keel_task_frame_arena_t;

typedef struct keel_sl_sched keel_sl_sched_t;

/* LLVM switched-resume ABI: the entry returns the coroutine handle. The first
 * two words of that handle are { resume, destroy }. */
typedef void* (*keel_sl_entry_fn_t)(void* arg);
typedef void (*keel_sl_resume_fn_t)(void* handle);
typedef void (*keel_sl_destroy_fn_t)(void* handle);

/* Monotonic process counters, independent of scheduler lifetime. */
typedef struct keel_execution_stats {
    uint64_t stackless_tasks_started;
    uint64_t native_os_thread_tasks_started;
    uint64_t stackless_steals;
    uint64_t ready_fastpath_hits;
    uint64_t budget_yields;
    uint64_t carrier_stalls; /* Poll or synchronous callback exceeded 5 ms. */
} keel_execution_stats_t;

keel_execution_stats_t keel_execution_stats(void);

typedef struct keel_sl_stats {
    int64_t spawned;
    int64_t completed;
    int64_t active;
    int64_t suspends;
    int64_t frame_bytes_live;
    int64_t frame_bytes_peak;
    int64_t stackful_fallbacks;
} keel_sl_stats_t;

/* Per-task segmented bump slab. Initial chunk 512 B, then 1 KiB, 2 KiB, ...
 * up to the configured limit. Alloc/free are O(1) bump operations. */
void keel_async_slab_init(keel_async_slab_t* slab, size_t limit);
void keel_async_slab_destroy(keel_async_slab_t* slab);
void* keel_async_slab_alloc(keel_async_slab_t* slab, size_t bytes);
void keel_async_slab_free(keel_async_slab_t* slab, void* ptr, size_t bytes);

/* Current-task frame allocation. Falls back to malloc/free outside a
 * stackless task so generated code can be linked in either mode. */
void* keel_async_frame_alloc(size_t bytes);
void keel_async_frame_free(void* ptr, size_t bytes);

void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size);
void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point);
void keel_async_frame_pop(keel_async_frame_hdr_t* hdr);
/* Formats "leaf@suspend#2 -> mid@suspend#1 -> root" and returns the length. */
size_t keel_async_backtrace_format(char* out, size_t capacity);

#if defined(__wasm__) && defined(KEEL_RT_WASM_INTERNAL)
/* Transfer the current backtrace chain at a host suspension boundary. */
keel_async_frame_hdr_t* keel_wasm_swap_frame_head(keel_async_frame_hdr_t* head);
#endif

#if !defined(__wasm__)
/* Stackless scheduler. Isolated mode runs detached OS worker threads; local
 * mode is driven only by the creating thread through wait_idle/destroy. */
keel_sl_sched_t* keel_sl_sched_create(size_t num_workers, size_t max_tasks);
keel_sl_sched_t* keel_sl_sched_create_local(size_t max_tasks);
void keel_sl_sched_destroy(keel_sl_sched_t* sched);
int32_t keel_sl_sched_spawn(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry, void* arg);
/* Zero max_tasks means unlimited. A zero deadline waits indefinitely. */
int32_t keel_sl_sched_wait_idle(keel_sl_sched_t* sched, int64_t deadline_ns);
keel_sl_stats_t keel_sl_sched_stats(keel_sl_sched_t* sched);

/* Primitive stackless suspension operations, called from lowered functions. */
void keel_sl_pin_current(void);
int32_t keel_sl_yield_arm(void);
int32_t keel_sl_sleep_try(int64_t ns);
int32_t keel_sl_sleep_arm(int64_t ns);
int32_t keel_sl_chan_recv_try(int64_t channel, int64_t slot);
int32_t keel_sl_chan_recv_arm(int64_t channel, int64_t slot);
int32_t keel_sl_chan_send_try(int64_t channel, int64_t value);
int32_t keel_sl_chan_send_arm(int64_t channel, int64_t value);
int64_t keel_sl_last_status(void);
#endif

/* Fast-path callee-allocated frame alloc/free (16B-aligned bump; LIFO pop;
 * non-LIFO safe via KEEL_CORO_HDR_HEAP_FALLBACK). */
void* keel_task_frame_alloc(keel_task_ctx_t* ctx, size_t bytes, uint32_t* out_flags);
void keel_task_frame_free(keel_task_ctx_t* ctx, void* frame, size_t bytes, uint32_t flags);
void keel_coro_frame_link(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* frame,
                          keel_coro_resume_fn_t resume_fn, keel_coro_destroy_fn_t destroy_fn,
                          const char* fn_name, uint32_t frame_size, uint32_t flags);

/* O(1) iterative trampoline & cancellation driver. */
int32_t keel_sl_trampoline_run(keel_task_ctx_t* ctx);
int32_t keel_sl_trampoline_cancel(keel_task_ctx_t* ctx);

#if !defined(__wasm__)
/* TaskLocalCtx lifecycle, sync dual-entry driver, and M23 frame scheduling. */
keel_task_ctx_t* keel_sl_current_ctx(void);

/* Generated pool-task channels. Arm returns 0 for an immediate result, 1
 * to suspend, 2 for initialization failure, 3 for a compatibility caller.
 * After a suspension, the dispatch owner must finish before frame access
 * or destruction. Pass NULL for the receive destination when abandoning.
 * A false finish means the operation or a cancellation lease is pending. */
int32_t kova_sl_channel_arm_atomic(void *task, int64_t channel, int64_t argument,
                                   bool send, int32_t *immediate_status);
bool kova_sl_channel_finish_atomic(void *task, int64_t *out);
keel_task_ctx_t* keel_sl_swap_ctx(keel_task_ctx_t* next);
keel_task_ctx_t* keel_task_ctx_create(size_t frame_limit);
void keel_task_ctx_init(keel_task_ctx_t* ctx, size_t frame_limit);
void keel_task_ctx_destroy(keel_task_ctx_t* ctx);
void keel_task_ctx_free(keel_task_ctx_t* ctx);
void keel_sl_block_on_frame(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* root_frame);
int32_t keel_sl_block_on_init(keel_sl_init_fn_t init_fn, void* arg, void* out);
int32_t keel_sl_sched_spawn_frame(keel_sl_sched_t* sched, keel_sl_init_fn_t init_fn, void* arg, void* out);

/* Unified 5-kind non-blocking park helpers. */
int32_t keel_sl_park_commit(keel_task_ctx_t* ctx, uint32_t park_kind, uint64_t deadline_ns,
                            void (*cancel_fn)(void*), void* cancel_arg);
void keel_sl_park_notify(keel_task_ctx_t* ctx, int64_t status, int64_t result);
void keel_sl_park_clear(keel_task_ctx_t* ctx);

/* Non-blocking stackless primitives ($sl_init calling convention).
 * Fast-path completions write *out and return NULL with zero frame allocation. */
keel_coro_frame_hdr_t* keel_sl_chan_send_init(keel_task_ctx_t*, int64_t channel, int64_t value, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_chan_recv_init(keel_task_ctx_t*, int64_t channel, int64_t slot, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_sync_mutex_lock_init(keel_task_ctx_t*, int64_t mutex, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_yield_init(keel_task_ctx_t* ctx, void* out);
keel_coro_frame_hdr_t* keel_sl_sleep_init(keel_task_ctx_t* ctx, int64_t ns, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_reactor_sleep_init(keel_task_ctx_t* ctx, void* reactor, uint64_t ns,
                                                  void* cancel, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_signal_wait_current_init(keel_task_ctx_t* ctx, int64_t watcher,
                                                        int64_t deadline_ns, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_reactor_wait_fd_init(keel_task_ctx_t* ctx, void* reactor, int64_t fd,
                                                    uint32_t events, void* cancel, uint64_t deadline_ns,
                                                    int32_t* out);

/* Non-blocking TCP / Net / HTTP stackless primitives. */
keel_coro_frame_hdr_t* keel_sl_tcp_connect_loopback_init(keel_task_ctx_t* ctx, int64_t port, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_connect_addr_init(keel_task_ctx_t* ctx, const char* host, int64_t port,
                                                     int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_accept_init(keel_task_ctx_t* ctx, int64_t fd, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_send_bytes_init(keel_task_ctx_t* ctx, int64_t fd, const void* data,
                                                   int64_t length, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_send_str_init(keel_task_ctx_t* ctx, int64_t fd, const char* text,
                                                 int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_recv_bytes_init(keel_task_ctx_t* ctx, int64_t fd, void* data,
                                                   int64_t length, int32_t peek, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_tcp_recv_str_init(keel_task_ctx_t* ctx, int64_t fd, int64_t max_bytes,
                                                 const char** out);
keel_coro_frame_hdr_t* keel_sl_udp_recv_bytes_init(keel_task_ctx_t* ctx, int64_t fd, void* data,
                                                   int64_t length, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_net_send_buffer_init(keel_task_ctx_t* ctx, int64_t fd, int64_t buffer,
                                                    int64_t* out);
keel_coro_frame_hdr_t* keel_sl_net_recv_buffer_init(keel_task_ctx_t* ctx, int64_t fd, int64_t buffer,
                                                    int64_t* out);
keel_coro_frame_hdr_t* keel_sl_http_wire_send_parts_init(keel_task_ctx_t* ctx, int64_t handle,
                                                         const void* head, int64_t head_size,
                                                         const void* body, int64_t body_size, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_http_wire_wait_readable_init(keel_task_ctx_t* ctx, int64_t handle, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_http_wire_scan_begin_init(keel_task_ctx_t* ctx, int64_t handle,
                                                         int32_t track_progress, int64_t limit, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_http_wire_scan_next_init(keel_task_ctx_t* ctx, int64_t handle,
                                                        int32_t header, int64_t limit, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_http_shutdown_accept_init(keel_task_ctx_t* ctx, void* stop, int64_t listener,
                                                         int64_t* out);
keel_coro_frame_hdr_t* keel_sl_http_shutdown_wait_init(keel_task_ctx_t* ctx, void* stop, int32_t* out);

/* Non-blocking channel, select, and synchronization stackless primitives. */
keel_coro_frame_hdr_t* keel_sl_mpmc_chan_recv_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t* slot_out,
                                                        void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_mpmc_chan_send_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t value,
                                                        void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_mpmc_chan_reserve_wait_init(keel_task_ctx_t* ctx, void* ch, void* cancel,
                                                           int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_select_wait_init(keel_task_ctx_t* ctx, const void* arms, size_t count,
                                                void* cancel, int64_t deadline, size_t* winner_out, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_comutex_lock_init(keel_task_ctx_t* ctx, void* mutex, void* cancel,
                                                 int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_semaphore_acquire_wait_init(keel_task_ctx_t* ctx, void* sem, void* cancel,
                                                           int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_read_wait_init(keel_task_ctx_t* ctx, void* rw, void* cancel,
                                                                int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_write_wait_init(keel_task_ctx_t* ctx, void* rw, void* cancel,
                                                                 int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_upgradable_wait_init(keel_task_ctx_t* ctx, void* rw,
                                                                      void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_upgrade_wait_init(keel_task_ctx_t* ctx, void* rw,
                                                                   void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_completion_wait_init(keel_task_ctx_t* ctx, void* completion, void* cancel,
                                                    int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_sync_wait_resource_init(keel_task_ctx_t* ctx, uintptr_t owner,
                                                       uintptr_t callback, uintptr_t first,
                                                       uintptr_t second, uintptr_t third,
                                                       void* cancel, int64_t deadline,
                                                       bool fast, bool lock_wait, bool pin_data,
                                                       int32_t* out);
keel_coro_frame_hdr_t* keel_sl_shutdown_wait_init(keel_task_ctx_t* ctx, void* shutdown, void* cancel,
                                                  int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_oneshot_i64_recv_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t* value_out,
                                                          void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_watch_i64_changed_wait_init(keel_task_ctx_t* ctx, const void* ch,
                                                           uint64_t* cursor, int64_t* value_out,
                                                           void* cancel, int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_broadcast_i64_recv_wait_init(keel_task_ctx_t* ctx, const void* ch,
                                                            uint64_t* cursor, int64_t* value_out,
                                                            uint64_t* skipped_out, void* cancel,
                                                            int64_t deadline, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_once_begin_init(keel_task_ctx_t* ctx, void* once, void* cancel,
                                               int64_t deadline, int32_t* out);
void keel_once_commit(void* once, bool initialized);
keel_coro_frame_hdr_t* keel_sl_singleflight_begin_init(keel_task_ctx_t* ctx, void* flight, int64_t key,
                                                       bool cache, void* cancel, int64_t deadline,
                                                       void** token_out, int64_t* value_out, bool* shared_out,
                                                       int32_t* out);
void keel_singleflight_commit(void* token, void* flight, int64_t value, bool success);
keel_coro_frame_hdr_t* keel_sl_mutex_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out);
keel_coro_frame_hdr_t* keel_sl_rwlock_read_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out);
keel_coro_frame_hdr_t* keel_sl_rwlock_write_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out);

/* Non-blocking vthread / vscope / vsupervisor / offload primitives. */
int32_t keel_vthread_spawn_stackless_frame(int64_t manager, keel_sl_init_fn_t init_fn, void* arg, void* out);
int32_t keel_vscope_spawn_stackless(int64_t scope, keel_sl_init_fn_t init_fn, void* arg, void* out);
keel_coro_frame_hdr_t* keel_sl_vthread_join_init(keel_task_ctx_t* ctx, int64_t manager, int64_t deadline_ns,
                                                 int32_t* out);
keel_coro_frame_hdr_t* keel_sl_vthread_join_cleanup_init(keel_task_ctx_t* ctx, int64_t manager,
                                                         int64_t deadline_ns, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_vscope_join_init(keel_task_ctx_t* ctx, int64_t scope, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_vsupervisor_drain_init(keel_task_ctx_t* ctx, int64_t supervisor, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_offload_run_init(keel_task_ctx_t* ctx, void* pool,
                                                int64_t (*callback)(void*), void* arg, void* cancel,
                                                int64_t* result_out, int32_t* out);
keel_coro_frame_hdr_t* keel_sl_ffi_offload_blocking_init(keel_task_ctx_t* ctx, int64_t (*callback)(void*),
                                                         void* arg, int64_t* out);

/* Async reactor fd wait API (mirrors keel_reactor_sleep_async). */
int32_t keel_reactor_wait_fd_async(void* reactor, int64_t fd, uint32_t events, void* cancel,
                                   uint64_t deadline_ns, void (*cb)(void*, int32_t), void* ctx,
                                   void** out_handle);
bool keel_reactor_wait_fd_poll(void* handle, int32_t* out_status);
void keel_reactor_wait_fd_release(void* handle);

/* Unbounded cancellation-only stackless sleep initializer (KOV-2183A). */
keel_coro_frame_hdr_t* keel_sl_sleep_forever_init(keel_task_ctx_t* ctx, int32_t* out);

/* Per-scope intrusive trap-flag registration for structured timeout isolation (KOV-2183A).
 * `node_addr` must point to a zero-initialized 24-byte prefix { trapped, scope_handle, next }
 * that stays live until keel_task_timeout_trap_unregister returns. */
bool keel_task_timeout_trap_register(int64_t scope_handle, int64_t node_addr);
void keel_task_timeout_trap_unregister(int64_t scope_handle);
#endif

/* Status code for targets without host timer support (outside KEEL_IO_* 0..15). */
#define KEEL_SLEEP_UNSUPPORTED 16

/* Non-trapping capability probe for host timer / monotonic clock support.
 * Returns true on native OS targets and weak false on bare WASM. */
bool keel_task_sleep_supported(void);

/* Synchronous task sleep entry points (additive KOV-2183A ABI).
 * Lowered in stackless contexts via keel_sl_sleep_init / keel_sl_sleep_forever_init. */
int32_t keel_task_sleep_ns(int64_t ns);
int32_t keel_task_sleep_forever(void);

/* Switched-resume stepping helpers. step returns non-zero while the coroutine
 * is still suspended; destroy runs the coroutine cleanup/free path. */
int32_t keel_sl_coro_step(void* handle);
void keel_sl_coro_destroy(void* handle);

keel_sl_stats_t keel_sl_global_stats(void);
void keel_sl_record_stackful_fallback(void);

#ifdef __cplusplus
}
#endif
