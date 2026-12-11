#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "keel/runtime/rt_core.h"

#if defined(__cplusplus)
#include <atomic>
#define KEEL_SYNC_ATOMIC(T) std::atomic<T>
#define KEEL_SYNC_ALIGNAS(N) alignas(N)
#define KEEL_SYNC_ASSERT static_assert
#else
#include <stdatomic.h>
#define KEEL_SYNC_ATOMIC(T) _Atomic(T)
#define KEEL_SYNC_ALIGNAS(N) _Alignas(N)
#define KEEL_SYNC_ASSERT _Static_assert
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* Cooperative shared locks. The exclusive owner owns the cleanup node until
 * release. A trap while held poisons and releases the lock before fatal exit. */
typedef struct {
#if defined(__cplusplus)
    std::atomic<int32_t> locked;
    std::atomic<bool> poisoned;
    std::atomic<bool> trap_on_poison;
    std::atomic<uint64_t> owner_task_id_gen;
#else
    _Atomic int32_t locked;
    _Atomic bool poisoned;
    _Atomic bool trap_on_poison;
    _Atomic uint64_t owner_task_id_gen;
#endif
    keel_cleanup_node_t cleanup;
} keel_mutex_t;

void keel_mutex_init(keel_mutex_t* m);
bool keel_mutex_lock(keel_mutex_t* m);
void keel_mutex_unlock(keel_mutex_t* m);
/* Explicit legacy poisoning still returns false on acquisition. */
void keel_mutex_mark_poisoned(keel_mutex_t* m);

typedef struct {
#if defined(__cplusplus)
    std::atomic<int32_t> state;
    std::atomic<bool> poisoned;
    std::atomic<bool> trap_on_poison;
#else
    _Atomic int32_t state;
    _Atomic bool poisoned;
    _Atomic bool trap_on_poison;
#endif
    keel_cleanup_node_t cleanup;
} keel_rwlock_t;

void keel_rwlock_init(keel_rwlock_t* rw);
bool keel_rwlock_read_lock(keel_rwlock_t* rw);
void keel_rwlock_read_unlock(keel_rwlock_t* rw);
bool keel_rwlock_write_lock(keel_rwlock_t* rw);
void keel_rwlock_write_unlock(keel_rwlock_t* rw);
void keel_rwlock_mark_poisoned(keel_rwlock_t* rw);

// Carrier-agnostic 2-word Waker + stack-intrusive WaitNode
typedef void (*keel_wake_fn_t)(void* carrier_ctx);

/* Engine-private wait primitives, also available to stackless interop. */
typedef struct keel_wait_op keel_wait_op_t;
typedef struct keel_carrier_wait_node keel_carrier_wait_node_t;

typedef struct {
    void* carrier_ctx;
    keel_wake_fn_t wake_fn;
} keel_waker_t;

typedef struct keel_wait_node {
    keel_waker_t waker;
    uint64_t span_id;
    int64_t deadline_ns;
    bool woken;
    struct keel_wait_node* next;
} keel_wait_node_t;

typedef struct {
    keel_wait_node_t* head;
    keel_wait_node_t* tail;
    size_t count;
} keel_wait_queue_t;

void keel_wait_queue_init(keel_wait_queue_t* q);
void keel_wait_queue_push(keel_wait_queue_t* q, keel_wait_node_t* node);
bool keel_wait_queue_remove(keel_wait_queue_t* q, keel_wait_node_t* node);
bool keel_wait_queue_wake_one(keel_wait_queue_t* q);
size_t keel_wait_queue_wake_all(keel_wait_queue_t* q);

typedef struct keel_cancel_state keel_cancel_state_t;
typedef int32_t keel_wait_status_t;
enum {
    KEEL_WAIT_OK = 1,
    KEEL_SYNC_WAIT_CANCELED = 2,
    KEEL_SYNC_WAIT_TIMED_OUT = 3,
    KEEL_SYNC_WAIT_CLOSED = 4,
    KEEL_SYNC_WAIT_LAGGED = 5,
    KEEL_SYNC_WAIT_INIT_FAILED = 6,
};

/* Blocking operations accept a NULL cancel token and an absolute monotonic
 * deadline in nanoseconds. A deadline <= 0 is indefinite. The token can
 * supply an earlier deadline. Output parameters change only on success,
 * except for explicit lag reporting and the winning select index. */
typedef struct keel_mpmc_chan keel_mpmc_chan_t;
/* A zero-capacity channel transfers directly between a sender and receiver. */
keel_mpmc_chan_t* keel_mpmc_chan_create(size_t capacity);
keel_mpmc_chan_t* keel_mpmc_chan_create_with_permits(size_t capacity);
keel_wait_status_t keel_mpmc_chan_reserve_wait(keel_mpmc_chan_t* ch,
                                             keel_cancel_state_t* cancel, int64_t deadline_ns);
void keel_mpmc_chan_finish_permit(keel_mpmc_chan_t* ch, bool send, int64_t value);
/* Close wakes waiters. Destroy requires all callers to have returned. */
void keel_mpmc_chan_close(keel_mpmc_chan_t* ch);
void keel_mpmc_chan_destroy(keel_mpmc_chan_t* ch);
bool keel_mpmc_chan_try_send(keel_mpmc_chan_t* ch, int64_t value);
bool keel_mpmc_chan_try_recv(keel_mpmc_chan_t* ch, int64_t* out);
/* Immediate probes for select fast paths. Returns true for either a successful
 * transfer or terminal closure, with the exact wait status in status_out. */
bool keel_mpmc_chan_try_send_status(keel_mpmc_chan_t* ch, int64_t value,
                                    keel_wait_status_t* status_out);
bool keel_mpmc_chan_try_recv_status(keel_mpmc_chan_t* ch, int64_t* out,
                                    keel_wait_status_t* status_out);
keel_wait_status_t keel_mpmc_chan_send_wait(keel_mpmc_chan_t* ch, int64_t value,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns);
keel_wait_status_t keel_mpmc_chan_recv_wait(keel_mpmc_chan_t* ch, int64_t* out,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns);

/* Non-blocking waker hooks for stackless (Tier 4) consumers. Arm registers a
 * waiter without parking the caller's OS stack. Both return true when the
 * operation completed immediately and false when the caller must wait for the
 * wait operation's carrier waker. Cancel unlinks and releases the arm; it is
 * safe to call after completion. */
bool keel_mpmc_chan_wait_op_arm_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                    keel_carrier_wait_node_t* node, int64_t* out_val,
                                    keel_wait_status_t* out_status);
void keel_mpmc_chan_wait_op_cancel_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                       keel_carrier_wait_node_t* node);
bool keel_mpmc_chan_wait_op_arm_send(keel_mpmc_chan_t* ch, int64_t value, keel_wait_op_t* op,
                                    keel_carrier_wait_node_t* node,
                                    keel_wait_status_t* out_status);
void keel_mpmc_chan_wait_op_cancel_send(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                       keel_carrier_wait_node_t* node);

// 1. oneshot.Channel[i64]
typedef struct {
    int64_t value;
    bool sent;
    bool closed;
    keel_wait_queue_t waiters;
} keel_oneshot_i64_t;

void keel_oneshot_i64_init(keel_oneshot_i64_t* ch);
bool keel_oneshot_i64_send(keel_oneshot_i64_t* ch, int64_t val);
bool keel_oneshot_i64_try_recv(keel_oneshot_i64_t* ch, int64_t* out);
void keel_oneshot_i64_close(keel_oneshot_i64_t* ch);
keel_wait_status_t keel_oneshot_i64_recv_wait(keel_oneshot_i64_t* ch, int64_t* out,
                                            keel_cancel_state_t* cancel, int64_t deadline_ns);

// 2. watch.Channel[i64] (latest state and an independent version per receiver)
typedef struct {
    int64_t value;
    uint64_t version;
    keel_wait_queue_t waiters;
} keel_watch_i64_t;

void keel_watch_i64_init(keel_watch_i64_t* ch, int64_t initial);
void keel_watch_i64_send(keel_watch_i64_t* ch, int64_t val);
bool keel_watch_i64_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out);
keel_wait_status_t keel_watch_i64_changed_wait(const keel_watch_i64_t* ch, uint64_t* last_seen_ver,
                                              int64_t* out, keel_cancel_state_t* cancel,
                                              int64_t deadline_ns);

// 3. broadcast.Channel[i64] (bounded ring buffer with Lagged detection)
#define KEEL_BROADCAST_CAP 16
typedef enum {
    KEEL_BCAST_OK = 0,
    KEEL_BCAST_EMPTY = 1,
    KEEL_BCAST_LAGGED = 2,
} keel_bcast_status_t;

typedef struct {
    int64_t ring[KEEL_BROADCAST_CAP];
    uint64_t head_seq;  // next sequence number to write
    keel_wait_queue_t waiters;
} keel_broadcast_i64_t;

void keel_broadcast_i64_init(keel_broadcast_i64_t* ch);
void keel_broadcast_i64_send(keel_broadcast_i64_t* ch, int64_t val);
keel_bcast_status_t keel_broadcast_i64_try_recv(const keel_broadcast_i64_t* ch, uint64_t* cursor, int64_t* out, uint64_t* skipped);
/* Subscribe to future messages. Use a zero cursor to start at the beginning
 * of the stream. Each receiver owns its cursor. A lagged receive advances it
 * to the oldest retained message and reports how many messages were skipped. */
uint64_t keel_broadcast_i64_subscribe(const keel_broadcast_i64_t* ch);
keel_wait_status_t keel_broadcast_i64_recv_wait(const keel_broadcast_i64_t* ch, uint64_t* cursor,
                                               int64_t* out, uint64_t* skipped,
                                               keel_cancel_state_t* cancel, int64_t deadline_ns);

// 4. Completion latch & Shutdown signal
typedef struct {
    bool completed;
    keel_wait_queue_t waiters;
} keel_completion_t;

void keel_completion_init(keel_completion_t* c);
void keel_completion_complete(keel_completion_t* c);
bool keel_completion_is_done(const keel_completion_t* c);
void keel_completion_signal(keel_completion_t* c);
keel_wait_status_t keel_completion_wait(keel_completion_t* c, keel_cancel_state_t* cancel,
                                       int64_t deadline_ns);

typedef struct { keel_completion_t completion; } keel_shutdown_t;
void keel_shutdown_init(keel_shutdown_t* shutdown);
void keel_shutdown_trigger(keel_shutdown_t* shutdown);
keel_wait_status_t keel_shutdown_wait(keel_shutdown_t* shutdown, keel_cancel_state_t* cancel,
                                     int64_t deadline_ns);

typedef enum {
    KEEL_SELECT_RECV,
    KEEL_SELECT_SEND,
    KEEL_SELECT_COMPLETION,
    KEEL_SELECT_CANCEL,
    KEEL_SELECT_DEADLINE,
} keel_select_kind_t;

typedef struct {
    keel_select_kind_t kind;
    union {
        struct { keel_mpmc_chan_t* channel; int64_t* out; } recv;
        struct { keel_mpmc_chan_t* channel; int64_t value; } send;
        keel_completion_t* completion;
        keel_cancel_state_t* cancel;
        int64_t deadline_ns;
    } as;
} keel_select_arm_t;

#define KEEL_SELECT_NO_ARM SIZE_MAX
/* Explicit cancel/deadline arms report their index. The optional cancellation
 * and deadline arguments apply to the whole selection and report NO_ARM.
 * Ready resource arms are probed in randomized order. */
keel_wait_status_t keel_select_wait(const keel_select_arm_t* arms, size_t count,
                                   keel_cancel_state_t* cancel, int64_t deadline_ns,
                                   size_t* winner);

typedef struct { bool locked; } keel_comutex_t;
void keel_comutex_init(keel_comutex_t* mutex);
bool keel_comutex_try_lock(keel_comutex_t* mutex);
keel_wait_status_t keel_comutex_lock(keel_comutex_t* mutex, keel_cancel_state_t* cancel,
                                   int64_t deadline_ns);
void keel_comutex_unlock(keel_comutex_t* mutex);

typedef struct {
    int64_t permits;
    keel_wait_queue_t waiters;
} keel_semaphore_t;

void keel_semaphore_init(keel_semaphore_t* s, int64_t permits);
bool keel_semaphore_try_acquire(keel_semaphore_t* s);
keel_wait_status_t keel_semaphore_acquire_wait(keel_semaphore_t* s, keel_cancel_state_t* cancel,
                                              int64_t deadline_ns);
void keel_semaphore_release(keel_semaphore_t* s);

typedef struct {
    int32_t readers;
    bool has_upgrader;
    bool writing;
    bool poisoned;
} keel_upgradable_rwlock_t;

void keel_upgradable_rwlock_init(keel_upgradable_rwlock_t* rw);
bool keel_upgradable_rwlock_try_read(keel_upgradable_rwlock_t* rw);
void keel_upgradable_rwlock_read_unlock(keel_upgradable_rwlock_t* rw);
bool keel_upgradable_rwlock_try_upgradable(keel_upgradable_rwlock_t* rw);
bool keel_upgradable_rwlock_upgrade_to_write(keel_upgradable_rwlock_t* rw);
keel_wait_status_t keel_upgradable_rwlock_read_wait(keel_upgradable_rwlock_t* rw,
                                                  keel_cancel_state_t* cancel, int64_t deadline_ns);
keel_wait_status_t keel_upgradable_rwlock_write_wait(keel_upgradable_rwlock_t* rw,
                                                   keel_cancel_state_t* cancel, int64_t deadline_ns);
keel_wait_status_t keel_upgradable_rwlock_upgradable_wait(keel_upgradable_rwlock_t* rw,
                                                        keel_cancel_state_t* cancel, int64_t deadline_ns);
/* On cancellation or timeout the caller still holds the upgradable lock. */
keel_wait_status_t keel_upgradable_rwlock_upgrade_wait(keel_upgradable_rwlock_t* rw,
                                                     keel_cancel_state_t* cancel, int64_t deadline_ns);
void keel_upgradable_rwlock_upgradable_unlock(keel_upgradable_rwlock_t* rw);
void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw);

typedef bool (*keel_once_init_fn)(void* arg);
typedef struct { uint8_t state; } keel_once_t;
void keel_once_init(keel_once_t* once);
/* A failed initializer returns INIT_FAILED to its caller and lets a waiter
 * or a later caller retry. Cancellation can stop callers waiting to run. */
keel_wait_status_t keel_once_call(keel_once_t* once, keel_once_init_fn init, void* arg,
                                keel_cancel_state_t* cancel, int64_t deadline_ns);

// SingleFlight[i64, i64]: coalesces concurrent duplicate lookups by key; leader cancel does not kill waiters
typedef int64_t (*keel_sf_loader_fn)(int64_t key, void* ctx);
typedef struct {
    int64_t key;
    int64_t value;
    bool ready;
    uint32_t calls;
} keel_singleflight_entry_t;

typedef struct {
    keel_singleflight_entry_t entries[32];
    size_t count;
} keel_singleflight_t;

void keel_singleflight_init(keel_singleflight_t* sf);
/* Legacy cached lookup. Up to 32 completed keys are retained. */
int64_t keel_singleflight_do(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader, void* ctx, bool* shared);
/* Coalesce only concurrent executions. The leader's loader runs to completion
 * and each caller can independently cancel or time out while waiting to join. */
keel_wait_status_t keel_singleflight_do_wait(keel_singleflight_t* sf, int64_t key,
                                           keel_sf_loader_fn loader, void* ctx, int64_t* out,
                                           bool* shared, keel_cancel_state_t* cancel, int64_t deadline_ns);

typedef struct keel_once_map keel_once_map_t;
keel_once_map_t* keel_once_map_create(void);
/* Requires all lookups to have returned. */
void keel_once_map_destroy(keel_once_map_t* map);
keel_wait_status_t keel_once_map_get_wait(keel_once_map_t* map, int64_t key, keel_sf_loader_fn loader,
                                        void* ctx, int64_t* out, keel_cancel_state_t* cancel,
                                        int64_t deadline_ns);


/* R-Holder (KOV-1318-ext): Single 64-byte cache-line mutex/lease header co-locating
 * `state` (offset 0) and `owner_task_id_gen` (offset 8) in the SAME 64B cache line.
 * Uncontended acquire reserves the state with CAS before inspecting the owner;
 * O(1) self-reentrant deadlock check runs strictly in the `state != 0` slow path. */
#define KEEL_HOLDER_LOCK_OK 1
#define KEEL_HOLDER_LOCK_CONTENDED 0
#define KEEL_HOLDER_LOCK_SELF_REENTRANT (-1)
#define KEEL_HOLDER_LOCK_CYCLE_DEADLOCK (-2)

typedef struct keel_mutex_holder64 {
    KEEL_SYNC_ALIGNAS(64) KEEL_SYNC_ATOMIC(uint32_t) state;
    KEEL_SYNC_ATOMIC(uint32_t) waiter_count;
    KEEL_SYNC_ATOMIC(uint64_t) owner_task_id_gen;
    uint32_t resource_id;
    KEEL_SYNC_ATOMIC(uint32_t) hold_site_id;
    uint64_t resource_gen;
    KEEL_SYNC_ATOMIC(uint64_t) last_waiter_task_id_gen;
    uint64_t pad[3];
} keel_mutex_holder64_t;
KEEL_SYNC_ASSERT(sizeof(keel_mutex_holder64_t) == 64, "keel_mutex_holder64_t must fit in one 64B cache line");

void keel_mutex_holder64_init(keel_mutex_holder64_t* m, uint32_t resource_id, uint64_t resource_gen);
int32_t keel_mutex_holder64_try_or_contend(keel_mutex_holder64_t* m, uint64_t self_task_id_gen, uint32_t site_id);
void keel_mutex_holder64_unlock(keel_mutex_holder64_t* m);

#undef KEEL_SYNC_ATOMIC
#undef KEEL_SYNC_ALIGNAS
#undef KEEL_SYNC_ASSERT

#ifdef __cplusplus
}
#endif
