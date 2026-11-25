#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Carrier-agnostic 2-word Waker + stack-intrusive WaitNode
typedef void (*keel_wake_fn_t)(void* carrier_ctx);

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

// 2. watch.Channel[i64] (single-writer, multi-reader latest state + version)
typedef struct {
    int64_t value;
    uint64_t version;
    keel_wait_queue_t waiters;
} keel_watch_i64_t;

void keel_watch_i64_init(keel_watch_i64_t* ch, int64_t initial);
void keel_watch_i64_send(keel_watch_i64_t* ch, int64_t val);
bool keel_watch_i64_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out);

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

// 4. Completion latch & Shutdown signal
typedef struct {
    bool completed;
    keel_wait_queue_t waiters;
} keel_completion_t;

void keel_completion_init(keel_completion_t* c);
void keel_completion_complete(keel_completion_t* c);
bool keel_completion_is_done(const keel_completion_t* c);

// 5. Semaphore & UpgradableRwLock & SingleFlight
typedef struct {
    int64_t permits;
    keel_wait_queue_t waiters;
} keel_semaphore_t;

void keel_semaphore_init(keel_semaphore_t* s, int64_t permits);
bool keel_semaphore_try_acquire(keel_semaphore_t* s);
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
void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw);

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
int64_t keel_singleflight_do(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader, void* ctx, bool* shared);

#ifdef __cplusplus
}
#endif
