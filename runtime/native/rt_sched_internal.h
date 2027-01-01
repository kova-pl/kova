#pragma once

/* The credit implementation includes its resource declarations first
 * and uses task->resource_ticket as a ticket lvalue. Stackless metadata
 * (rt053_hooks.h) has a separate resource_ticket field. */
#if defined(KOVA_RT_LAYOUT) && !defined(RT053_HOOK)
#define KOVA_CREDIT_TICKET_LVALUE
#endif

#include "rt_sched_policy.h"
#include "rt_sched_fair.h"
#include "rt_sched_credit.h"
#include "rt_completion.h"
#include "carrier_heartbeat.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_stackless.h"
#include "rt_lightlock.h"
#include "rt_sched_deque.h"
#include "rt_sched_park.h"
#include "rt_stackless_internal.h"
#include "task_envelope.h"
#include "obs_runtime_hooks.h"

#ifdef KOVA_RT_TEST_HOOKS
typedef struct { unsigned wall, cpu; } kova_sched_clock_counts_t;
extern KEEL_THREAD_LOCAL kova_sched_clock_counts_t kova_sched_clock_counts;
#endif

static inline uint64_t kova_sched_sample_wall(void) {
#ifdef KOVA_RT_TEST_HOOKS
    ++kova_sched_clock_counts.wall;
#endif
    return keel_monotonic_now_ns();
}

static inline uint64_t kova_sched_sample_cpu(void) {
#ifdef KOVA_RT_TEST_HOOKS
    ++kova_sched_clock_counts.cpu;
#endif
    return kova_credit_thread_cpu_ns();
}

typedef struct keel_sched_mail keel_sched_mail_t;
typedef struct keel_sched_idle keel_sched_idle_t;
typedef struct keel_sched_tpc keel_sched_tpc_t;
typedef struct keel_sched_edf keel_sched_edf_t;
typedef struct keel_sched_sysmon keel_sched_sysmon_t;

/* Borrowed during creation only. Providers must copy configuration before
 * startup. A null options pointer requests the original pool defaults. */
typedef struct {
    const keel_sched_policy_t* policy;
    uint32_t compensation_limit;
    uint32_t flags;
} keel_sched_options_t;

/* Ready work is intrusive and needs no allocation on wake or yield. A task
 * owns exactly one queue entry from publication until the next dispatch. */
typedef struct ready_sched ready_sched_t;
typedef struct obs_slot obs_slot_t;
typedef struct ready_task {
    struct ready_task *prev, *next;
    ready_sched_t* sched;
    keel_exec_rec_t* rec;
    uint64_t sim_id, task_id;
    struct ready_task *active_next, **active_link;
    uint8_t admission_lane, ops, phase;
    uint16_t resource_wait, delivery;
    uintptr_t resource_addr;
    uint64_t obs_wait_gen;
    bool park_committed, owner_only;
    bool* handoff; /* Protected by admission.gate until the first boundary. */
    keel_sched_obs_worker_t* obs_owner;
    obs_slot_t* obs_slot;
    uint64_t request_tag;
    keel_obs_entity_snap_t progress;
    /* Native ready records own their admission. Stackless tasks carry this
     * state in scheduler-owned sidecars, outside the task allocation. */
    kova_resource_group_t* group;
    kova_resource_ticket_t* admission_ticket;
    uint64_t admission_start;
} ready_task_t;
KOVA_RT_LAYOUT(ready_task_t, 224, 8);
KOVA_RT_OFFSET(ready_task_t, group, 200);
KOVA_RT_OFFSET(ready_task_t, admission_ticket, 208);
KOVA_RT_OFFSET(ready_task_t, admission_start, 216);

enum { READY_TASK_CACHE_CAPACITY = 64 };

enum { OBS_CURSOR_CAPACITY = 512 };
struct obs_slot {
    _Atomic uint64_t version, lifetime, request_tag, entity_id, since_ns, target_id;
    _Atomic uint32_t generation, target_generation, worker_id, phase, last_site, async_depth;
    _Atomic uint32_t async_sites[4], occupied;
    uint64_t id; // registration owner only
    uint8_t padding[24];
};
_Static_assert(sizeof(obs_slot_t) == 128, "cursor stride");
typedef struct {
    _Atomic uint64_t generation, timestamp_ns, ready, running, parked, io_waiters, channel_waiters;
    _Atomic uint64_t parks, dispatches, steals, completed, cleanup, unknown_flags;
} obs_pressure_shard_t;

struct keel_sched_obs_worker {
    ready_sched_t* sched;
    uint32_t worker_id;
    obs_slot_t* cells;
    _Atomic uint64_t births, query_birth, skipped_busy_cells, phases[KEEL_OBS_WAIT_CHANNEL + 1];
    _Atomic size_t slots;
    obs_pressure_shard_t pressure;
    /* Owner-thread cursor. Its high-water mark and lifetime cutoff are set
     * once per epoch. No slot or live-frame pointer leaves the worker. */
    uint32_t scan_epoch;
    uint64_t scan_request_tag;
    size_t scan_pos, scan_end;
    uint64_t scan_birth;
    bool scan_complete;
    _Atomic uint64_t running_since_mono_ns;
    _Atomic uint32_t last_site_id;
    _Atomic bool in_systemstack;
    _Atomic uint32_t ack_epoch;
    _Atomic uint64_t missed_slots;
    /* A single-producer, single-consumer mailbox. A full page pauses the
     * scan; only the reader releases its storage back to the worker. */
    _Atomic bool page_ready;
    keel_sched_obs_page_t page;
    keel_obs_entity_snap_t records[KEEL_OBS_CURSOR_SLOTS];
};

_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) == 52, "KeelObsWire v1 entity fields");

typedef struct {
    keel_lightlock_t gate;
    atomic_bool has_tasks;
    _Atomic size_t len;
    uint64_t incarnation;
    ready_task_t *head, *tail;
} ready_queue_t;

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t drained;
    keel_task_stats_t stats;
    _Atomic uint64_t steal_count;
    _Atomic uint64_t overload_rejections;
    keel_cleanup_reserve_t slots;
    bool closing;
    _Atomic uint64_t active_mirror;
} admission_t;

enum {
    KOVA_STEAL_BATCH_MAX          = 16,
    KOVA_MAIL_BATCH_MAX           = 32,
    KOVA_INJECT_BATCH_MAX         = 64,
    KOVA_MAX_LIFO_POLLS_PER_TICK  = 3,
    KOVA_COOP_BUDGET_INIT         = 128,
    KOVA_DRIVER_CHECK_INTERVAL_NS = 150000ULL,
    KOVA_GLOBAL_POLL_MIN          = 16u,
    KOVA_GLOBAL_POLL_MAX          = 128u,
    KOVA_GLOBAL_POLL_INIT         = 61u,
    KOVA_GLOBAL_POLL_TARGET_NS    = 200000ULL,
};

enum {
    KOVA_IDLE_PACKED_MAX_WORKERS = 32u,
    KOVA_IDLE_HIER_WORDS         = 4u,
    KOVA_IDLE_HIER_MAX_WORKERS   = KOVA_IDLE_HIER_WORDS * 64u,
    KOVA_IDLE_SEARCH_SHIFT       = 32u,
    KOVA_IDLE_SLEEP_SHIFT        = 48u,
};
#define KOVA_IDLE_MASK_BITS   0xFFFFFFFFULL
#define KOVA_IDLE_COUNT_MASK  0xFFFFULL
#define KOVA_IDLE_SEARCH_ONE  (1ULL << KOVA_IDLE_SEARCH_SHIFT)
#define KOVA_IDLE_SLEEP_ONE   (1ULL << KOVA_IDLE_SLEEP_SHIFT)
#define KOVA_IDLE_SEARCHING(s) (((s) >> KOVA_IDLE_SEARCH_SHIFT) & KOVA_IDLE_COUNT_MASK)
#define KOVA_IDLE_SLEEPING(s)  (((s) >> KOVA_IDLE_SLEEP_SHIFT) & KOVA_IDLE_COUNT_MASK)
#define KOVA_IDLE_SLEEP_MASK(s) ((uint32_t)((s) & KOVA_IDLE_MASK_BITS))

enum {
    KOVA_TW_SLOTS                = 256u,
    KOVA_TW_TICK_NS              = 1000000ULL,
    KOVA_TW_HORIZON_NS           = KOVA_TW_SLOTS * KOVA_TW_TICK_NS,
    KOVA_TW_WAKE_BATCH_CAP       = 32u,
    KOVA_TW_MAX_BATCHES_PER_TICK = 4u,
};

enum {
    KOVA_TW_STATE_IDLE     = 0u,
    KOVA_TW_STATE_ARMED    = 1u,
    KOVA_TW_STATE_CANCELED = 2u,
    KOVA_TW_STATE_FIRED    = 3u,
};

typedef struct kova_tw_entry kova_tw_entry_t;

/* Timer side tables leave the intrusive wheel entry unchanged. */
typedef struct {
    uint64_t deadline_ns;
    uint64_t sequence;
    kova_tw_entry_t *entry;
} kova_precise_item_t;
KOVA_RT_LAYOUT(kova_precise_item_t, 24, 8);
KOVA_RT_OFFSET(kova_precise_item_t, deadline_ns, 0);
KOVA_RT_OFFSET(kova_precise_item_t, sequence, 8);
KOVA_RT_OFFSET(kova_precise_item_t, entry, 16);

typedef struct {
    KOVA_RT_CACHELINE kova_precise_item_t *items;
    uint32_t count;
    uint32_t capacity;
    uint64_t sequence;
    KOVA_RT_ATOMIC(uint64_t) next_ns;
    uint64_t rejected;
    uint64_t promoted;
    uint64_t late_promotions;
} kova_precise_queue_t;
KOVA_RT_LAYOUT(kova_precise_queue_t, 64, 64);
KOVA_RT_OFFSET(kova_precise_queue_t, items, 0);
KOVA_RT_OFFSET(kova_precise_queue_t, count, 8);
KOVA_RT_OFFSET(kova_precise_queue_t, capacity, 12);
KOVA_RT_OFFSET(kova_precise_queue_t, sequence, 16);
KOVA_RT_OFFSET(kova_precise_queue_t, next_ns, 24);
KOVA_RT_OFFSET(kova_precise_queue_t, rejected, 32);
KOVA_RT_OFFSET(kova_precise_queue_t, promoted, 40);
KOVA_RT_OFFSET(kova_precise_queue_t, late_promotions, 48);

typedef struct {
    uint32_t heap_index;
    uint16_t owner_worker;
    uint8_t location;
    uint8_t flags;
    uint64_t raw_deadline_ns;
    uint64_t timer_generation;
} kova_precise_meta_t;
KOVA_RT_LAYOUT(kova_precise_meta_t, 24, 8);
KOVA_RT_OFFSET(kova_precise_meta_t, heap_index, 0);
KOVA_RT_OFFSET(kova_precise_meta_t, owner_worker, 4);
KOVA_RT_OFFSET(kova_precise_meta_t, location, 6);
KOVA_RT_OFFSET(kova_precise_meta_t, flags, 7);
KOVA_RT_OFFSET(kova_precise_meta_t, raw_deadline_ns, 8);
KOVA_RT_OFFSET(kova_precise_meta_t, timer_generation, 16);

typedef struct kova_tpc_group kova_tpc_group_t;
uint64_t kova_sl_local_next_deadline(void *handle);

uint64_t kova_vthread_next_deadline(int64_t manager);

bool kova_sl_local_bind_wake(
    void *handle,
    void (*wake)(void *),
    void *owner);

void kova_sl_local_unbind_wake(void *handle);

int32_t kova_tpc_send_lane(
    kova_tpc_group_t *group,
    uint32_t shard,
    uint32_t lane,
    keel_coro_fn_t run,
    keel_coro_fn_t discard,
    void *payload);

typedef void (*kova_tw_cb_t)(kova_tw_entry_t* entry, void* arg);
typedef void (*kova_tw_batch_cb_t)(kova_tw_entry_t** entries, size_t count);

struct kova_tw_entry {
    keel_timer_node_t overflow_node; /* Must remain at offset +0 for radix heap casts. */
    kova_tw_entry_t* next;
    kova_tw_entry_t* prev;
    _Atomic(kova_tw_entry_t*) remote_next;
    uint64_t deadline_ns;
    kova_tw_cb_t on_fire;
    kova_tw_cb_t on_reclaim;
    void* arg;
    _Atomic uint32_t state;
    uint16_t slot;
    uint8_t in_overflow;
    uint8_t in_wheel;
};
KOVA_RT_OFFSET(kova_tw_entry_t, overflow_node, 0);

typedef struct {
    kova_tw_entry_t* head;
    kova_tw_entry_t* tail;
    uint64_t min_ns;
} kova_tw_slot_t;

typedef struct kova_timer_wheel {
    kova_tw_slot_t slots[KOVA_TW_SLOTS];
    uint64_t occupied[4];
    uint64_t slot_dirty[4];
    uint64_t current_tick;
    uint64_t wheel_min_ns;
    size_t count;
    keel_deadline_queue_t overflow;
    size_t overflow_count;
    _Alignas(64) _Atomic(kova_tw_entry_t*) remote_head;
    _Atomic uint64_t remote_min_ns;
    _Atomic uint64_t next_deadline_ns;
    kova_tw_batch_cb_t on_fire_batch;
    bool initialized;
    bool more_due;
    bool wheel_min_dirty;
    uint64_t owner_inserts;
    uint64_t remote_inserts;
    uint64_t overflow_inserts;
    uint64_t fired_count;
    uint64_t canceled_reclaimed;
    uint64_t drain_reclaimed;
    uint64_t min_recompute_calls;
    uint64_t min_scan_visits;
} kova_timer_wheel_t;
_Static_assert(_Alignof(kova_timer_wheel_t) == 64, "timer wheel cacheline alignment");

typedef struct {
    uint64_t steal_batch_calls;
    uint64_t steal_batch_items;
    uint64_t steal_batch_max;
    uint64_t mail_drain_calls;
    uint64_t mail_drain_items;
    uint64_t mail_drain_max;
    uint64_t poll_epochs;
} kova_ws_batch_metrics_t;

typedef struct ws_worker {
    ready_sched_t* sched;
    size_t index;
    keel_os_thread_t thread;
    uint64_t deque_incarnation;
    _Alignas(KEEL_TASK_ENVELOPE_BYTES) kova_sched_deque_t deque;
    /* Only the owner consumes pinned work. External submissions and
     * deque overflow are stealable even while the target is busy. */
    keel_lightlock_t inbox_gate;
    _Atomic bool has_mail[2];
    keel_sl_task_layout_t *head[2], *tail[2];
    keel_sl_task_layout_t* pinned_buf[KOVA_MAIL_BATCH_MAX];
    uint8_t pinned_head, pinned_count;
    keel_ws_worker_stats_t stats;
    _Atomic uint64_t dispatch_count;
    _Atomic uint64_t idle_wait_count;
    _Atomic uint64_t steal_batch_calls;
    _Atomic uint64_t steal_batch_items;
    _Atomic uint64_t steal_batch_max;
    _Atomic uint64_t mail_drain_calls;
    _Atomic uint64_t mail_drain_items;
    _Atomic uint64_t mail_drain_max;
    uint64_t poll_epoch;
    _Atomic bool sleeping;
    /* One L1-hot handoff slot. Only the owning worker publishes into it;
     * thieves may claim it with an exchange when the deque is empty. */
    _Atomic(ready_task_t*) run_next;
    uint32_t pops, run_next_streak;
    /* Owner-local bounded inline LIFO slot (worker-exclusive, non-atomic). */
    ready_task_t* lifo_slot;
    uint32_t lifo_streak;
    bool lifo_enabled;
    bool inline_handoff;
    uint8_t inline_budget;
    uint64_t lifo_inline_dispatches;
    uint64_t next_driver_check_ns;
    /* EWMA adaptive global-queue poll interval (owner-exclusive, [16, 128]). */
    uint32_t global_poll_interval;
    uint32_t global_poll_countdown;
    uint64_t ewma_dispatch_ns;
    uint64_t poll_window_start_ns;
    uint32_t poll_window_dispatches;
    bool dispatching; /* Owner-only: true strictly while inside kova_sched_dispatch_task. */
    uint64_t local_publish_elided;
    keel_sched_mail_t* mail;
    keel_sched_idle_t* idle;
    kova_timer_wheel_t* timer_wheel;
    keel_sched_obs_worker_t obs;
    /* The physical worker owns all three ages, including while native
     * injection is temporarily ineligible. */
    uint8_t ingress_cursor;
    uint8_t injection_age;
    uint8_t stealable_mail_age;
    uint8_t pinned_mail_age;
    bool deque_due;
    uint64_t last_ingress_service_ns;
    kova_completion_inbox_t completion_inbox;
    kova_precise_queue_t precise;
} ws_worker_t;
/* The OS lock in obs is pointer-sized on Windows. Anchor the extension
 * after obs so its offsets account for the platform's lock alignment. */
#define KOVA_INGRESS_OFFSET (offsetof(ws_worker_t, obs) + sizeof(keel_sched_obs_worker_t))
KOVA_RT_OFFSET(ws_worker_t, ingress_cursor, KOVA_INGRESS_OFFSET);
KOVA_RT_OFFSET(ws_worker_t, injection_age, KOVA_INGRESS_OFFSET + 1);
KOVA_RT_OFFSET(ws_worker_t, stealable_mail_age, KOVA_INGRESS_OFFSET + 2);
KOVA_RT_OFFSET(ws_worker_t, pinned_mail_age, KOVA_INGRESS_OFFSET + 3);
KOVA_RT_OFFSET(ws_worker_t, last_ingress_service_ns, KOVA_INGRESS_OFFSET + 8);
KOVA_RT_OFFSET(ws_worker_t, completion_inbox, (KOVA_INGRESS_OFFSET + 16 + 63) & ~(size_t)63);
#undef KOVA_INGRESS_OFFSET
KOVA_RT_OFFSET(ws_worker_t, precise, offsetof(ws_worker_t, completion_inbox) + 128);
KOVA_RT_LAYOUT(ws_worker_t, offsetof(ws_worker_t, precise) + 64, 64);

struct ready_sched {
    admission_t admission;
    /* Both lists are protected by admission.gate. Active includes permits. */
    ready_task_t *active, *free_tasks;
    size_t cached_tasks;
    kova_sched_park_t park;
    /* Destroy waits for active tasks and the tail of each wake callback. */
    _Atomic size_t in_flight_wakes;
    void* stackless;
    _Atomic(void (*)(void*)) poll; // dispatch reads outside admission.gate
    uint64_t (*tick)(void*, uint64_t);
    _Atomic size_t inject_cursor;
    _Atomic uint64_t next_timer_ns;
    _Atomic bool sl_attached;
    _Atomic uint64_t sl_timer_epoch;
    _Atomic uint64_t sl_timer_synced_epoch;
    _Atomic uint64_t sl_timer_next_ns;
    /* Cache-line isolated packed 64-bit Idle state machine (W <= 32):
     *   bits  0..31: sleeping worker bitmap (1 = PROBING or PARKED)
     *   bits 32..47: num_searching
     *   bits 48..63: num_sleeping (popcount(sleeping_mask))
     * Separate padding avoids raising _Alignof(ready_sched_t) above calloc. */
    unsigned char idle_pad_pre[64];
    _Atomic uint64_t idle_state;
    _Atomic uint64_t idle_hier_summary;
    _Atomic uint64_t idle_hier_words[KOVA_IDLE_HIER_WORDS];
    _Atomic uint64_t wakeup_gen;
    keel_lightlock_t idle_sleep_gate;
    _Atomic uint64_t idle_linear_scans;
    unsigned char idle_pad_post[64];
    ready_queue_t injection, cleanup;
    keel_sim_chaos_t* chaos;
    ws_worker_t* workers;
    keel_sched_obs_worker_t* local_obs;
    _Atomic uint32_t obs_query_epoch;
    _Atomic uint64_t obs_request_tag;
    uint64_t obs_wait_key[2];
    bool obs_wait_key_ready;
    size_t num_workers, started;
    _Atomic size_t native_workers;
    _Atomic bool stopped;
    bool startup_failed;
    bool local_budget_turn;
    int32_t (*local_step)(void*);
    _Atomic(void*) local_peer;
    uint8_t local_cleanup_streak;
    keel_sched_tpc_t* tpc;
    keel_sched_edf_t* edf;
    const keel_sched_policy_t* policy;
    keel_sched_sysmon_t* sysmon;
};

struct keel_ws_sched { ready_sched_t ready; };
struct keel_local_sched {
    ready_sched_t ready;
    keel_sched_obs_worker_t obs;
    keel_os_thread_id_t owner;
    bool draining, owner_only;
};
struct keel_os_sched { admission_t admission; };

/* Each optional rt_sched_<provider>.c replaces one complete group of
 * defaults in rt_sched_extensions.c. Mail is single-consumer per lane.
 * Only the physical owner may take pinned mail or access deque bottom. */
enum { KEEL_MAIL_STEALABLE, KEEL_MAIL_PINNED };
ready_task_t* kova_fair_pick_now(ws_worker_t*, bool* stolen);
#ifdef KOVA_RT_TEST_HOOKS
size_t kova_fair_storage(ws_worker_t*, size_t* locals);
uint64_t kova_sched_test_tick_worker(ws_worker_t*);
#endif

bool kova_sched_mail_init(ws_worker_t* worker);
void kova_sched_mail_push(ws_worker_t* worker, unsigned lane, keel_sl_task_layout_t* task);
keel_sl_task_layout_t* kova_sched_mail_try_pop(ws_worker_t* worker, unsigned lane);
void kova_sched_mail_destroy(ws_worker_t* worker);

/* Register before the final queue check. Cancel once, even after waiting.
 * A null target denotes undirected work or a pool-wide notification. */
bool kova_sched_idle_init(ws_worker_t* worker);
uint32_t kova_sched_idle_prepare(ws_worker_t* worker);
void kova_sched_idle_publish(ready_sched_t* sched, ws_worker_t* target, bool broadcast);
void kova_sched_idle_wait(ws_worker_t* worker, uint32_t epoch, uint64_t deadline_ns);
void kova_sched_idle_cancel(ws_worker_t* worker);
bool kova_sched_idle_cancel_for_loop(ws_worker_t* worker);
bool kova_sched_idle_try_search(ws_worker_t* worker);
void kova_sched_idle_stop_searching(ws_worker_t* worker);
void kova_sched_idle_leave_search_for_work(ws_worker_t* worker);
bool kova_sched_idle_take_was_last_searcher(ws_worker_t* worker);
uint64_t kova_sched_idle_state_load(const ready_sched_t* sched);
uint64_t kova_sched_idle_linear_scans(const ready_sched_t* sched);
bool kova_sched_idle_hier_is_sleeping(const ready_sched_t* sched, size_t index);
void kova_sched_idle_destroy(ws_worker_t* worker);

/* The shard owner drives and closes the endpoint. Rejection leaves the
 * argument with the caller. No work stealing across shard endpoints. */
keel_sched_tpc_t* kova_sched_shard_create(keel_local_sched_t* owner, uint32_t shard);
bool kova_sched_shard_submit(keel_sched_tpc_t* shard, keel_coro_fn_t entry, void* arg);
int32_t kova_sched_shard_drive(keel_sched_tpc_t* shard, uint64_t deadline_ns);
void kova_sched_shard_close(keel_sched_tpc_t* shard);

keel_ws_sched_t* kova_ws_create_with_options(size_t workers, size_t max_tasks,
                                             const keel_sched_options_t* options);
/* Policy owns EDF. Enqueue returns true only on transfer of queue membership.
 * A pinned task bypasses both policy and EDF. */
bool kova_sched_policy_init(ready_sched_t* sched, const keel_sched_options_t* options);
void kova_sched_policy_destroy(ready_sched_t* sched);
uint32_t kova_sched_policy_choose_target(ready_sched_t* sched, const keel_sched_submit_view_t* view);
uint32_t kova_sched_policy_choose_victim(ready_sched_t* sched, const keel_sched_steal_view_t* view);
uint32_t kova_sched_policy_batch(ready_sched_t* sched, const keel_sched_batch_view_t* view);
bool kova_sched_edf_enqueue(ws_worker_t* worker, keel_sl_task_layout_t* task);
keel_sl_task_layout_t* kova_sched_edf_try_take(ws_worker_t* worker);
keel_sl_task_layout_t* kova_sched_edf_try_steal(ws_worker_t* victim);
bool kova_sched_edf_remove(ws_worker_t* worker, keel_sl_task_layout_t* task);

/* Stop must drain compensators before any worker storage is reclaimed. */
bool kova_sched_sysmon_register(ready_sched_t* sched, uint32_t limit);
void kova_sched_sysmon_progress(ws_worker_t* worker, bool running);
void kova_sched_sysmon_stop(ready_sched_t* sched);
void kova_ws_flush_lifo_slot(void);

/* Native callbacks and stackless continuations use the same deque.
 * Tag opaque queue values only. Untag before accessing either payload. */
#define SL_TAG ((uintptr_t)1)
static inline ready_task_t* sl_item(keel_sl_task_layout_t* task) {
    return (ready_task_t*)((uintptr_t)task | SL_TAG);
}

/* Shared by the scheduler translation units only. Dispatch owns the TLS
 * binding and restores it after nested calls. */
extern KEEL_THREAD_LOCAL keel_sched_obs_worker_t* kova_sched_obs_running;
void kova_sched_consume_op(void);

void kova_sched_retire_locked(admission_t* admission, uint8_t lane, bool completed);
void kova_sched_ready_push(ready_queue_t* queue, ready_task_t* task, bool at_head);
ready_task_t* kova_sched_ready_pop(ready_queue_t* queue, bool at_head);
size_t kova_sched_ready_pop_batch(ready_queue_t* queue, ready_task_t** out,
                                  size_t max_items, size_t num_workers);
bool kova_sched_wait_wakes(ready_sched_t* sched, uint64_t deadline_ns);
void kova_sched_park_locked(ready_sched_t* sched, uint32_t epoch, uint64_t deadline_ns);
void kova_sched_publish_work_fast(ready_sched_t* sched, bool broadcast);

ws_worker_t* kova_sched_active_worker(void);
bool kova_ws_runs_here(keel_ws_sched_t* sched);
bool kova_ws_has_sysmon(const keel_ws_sched_t* pool);
uint64_t keel_local_sched_next_deadline_ns(const keel_local_sched_t* manager);
uint64_t keel_local_sched_wakeup_gen(const keel_local_sched_t* manager);
int64_t kova_ws_physical_worker_index(keel_ws_sched_t* sched);
void kova_ws_set_next_timer(keel_ws_sched_t* pool, uint64_t deadline_ns);
void kova_sched_queue_task(ready_sched_t* sched, ready_task_t* task);
void kova_sched_worker_main(void* arg);

ready_task_t* kova_sched_local_take(ready_sched_t* sched);

bool kova_sched_obs_init(keel_sched_obs_worker_t* worker, ready_sched_t* sched, uint32_t id);
void kova_sched_obs_destroy(keel_sched_obs_worker_t* worker);
void kova_sched_obs_publish(ready_task_t* task);
void kova_sched_obs_retire(ready_task_t* task);
bool kova_sched_obs_read_cell(keel_sched_obs_worker_t*, size_t, uint64_t, uint64_t, keel_obs_entity_snap_t*);
void kova_sched_obs_register(keel_sched_obs_worker_t* worker, ready_task_t* task);
void kova_sched_obs_boundary(keel_sched_obs_worker_t* worker);
void kova_sched_phase_locked(ready_task_t* task, uint8_t phase);
uint64_t kova_sched_obs_wait_deadline(keel_sched_obs_worker_t* obs, uint64_t deadline);

ready_task_t* kova_sched_current_ready_task(void);
void kova_sched_finish_handoff_locked(ready_task_t* task);
void kova_sched_dispatch_task(ready_sched_t* sched, keel_sched_obs_worker_t* running, ready_task_t* task);

/* VT-Perf Lane C1: Owner-local hashed timer wheel, batch metrics, and
 * clock-free ordinary poll toggle.
 * Cancellation is strictly logical (CAS ARMED -> CANCELED; FIRED/IDLE are
 * never overwritten). Entry storage MUST remain valid until the owning
 * wheel invokes entry->on_reclaim during tick or shutdown drain. */
bool kova_timer_wheel_init(kova_timer_wheel_t* tw, uint64_t now_ns);
void kova_timer_wheel_destroy(kova_timer_wheel_t* tw);
void kova_timer_wheel_insert_owner(kova_timer_wheel_t* tw, kova_tw_entry_t* entry,
                                   uint64_t deadline_ns, uint64_t now_ns);
void kova_timer_wheel_insert_remote(kova_timer_wheel_t* tw, kova_tw_entry_t* entry,
                                    uint64_t deadline_ns);
bool kova_timer_wheel_cancel(kova_tw_entry_t* entry);
size_t kova_timer_wheel_tick(kova_timer_wheel_t* tw, uint64_t now_ns);
size_t kova_timer_wheel_tick_budgeted(kova_timer_wheel_t* tw, uint64_t now_ns,
                                      size_t max_batches, bool* out_more_due);
size_t kova_timer_wheel_drain(kova_timer_wheel_t* tw);
void kova_ws_submit_batch(keel_ws_sched_t* pool, keel_sl_task_layout_t** tasks, size_t count);
uint64_t kova_timer_wheel_next_deadline(const kova_timer_wheel_t* tw);
kova_timer_wheel_t* kova_ws_worker_timer_wheel(keel_ws_sched_t* pool, size_t index);
void kova_ws_timer_wheel_schedule_remote(keel_ws_sched_t* pool, size_t index,
                                         kova_tw_entry_t* entry, uint64_t deadline_ns);
void kova_ws_get_batch_metrics(keel_ws_sched_t* pool, kova_ws_batch_metrics_t* out);
bool kova_sl_poll_needs_clock(void);
void kova_sl_set_stall_warn(bool enabled);
void kova_sl_refresh_stall_env(void);
bool kova_heartbeat_clock_required(void);
void kova_heartbeat_set_flight_active(bool active);
bool kova_sl_task_tw_arm(void* sched, void* task, uint64_t deadline_ns);
bool kova_sl_task_tw_has_entry(void* task);
bool kova_sl_task_tw_detach_locked(void* task);
uintptr_t kova_sl_task_tw_take_locked(void* task);
void kova_sl_task_tw_finish_detach(uintptr_t pending);
void kova_sl_tw_stats_read(uint64_t* armed, uint64_t* fired, uint64_t* canceled);
void kova_sl_tw_stats_reset(void);

#ifdef KOVA_CREDIT_TICKET_LVALUE
#define resource_ticket admission_ticket[0]
#endif
