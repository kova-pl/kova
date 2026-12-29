#include "carrier_heartbeat.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_stackless.h"
#include "rt_sched_deque.h"
#include "rt_sched_park.h"
#include "rt_stackless_internal.h"
#include "task_envelope.h"

#include <errno.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <sched.h>
#include <unistd.h>
#endif

/* Ready work is intrusive and needs no allocation on wake or yield. A task
 * owns exactly one queue entry from publication until the next dispatch. */
extern bool kova_obs_active(void);
extern void kova_obs_wait_edge(uint32_t task, uint64_t arg, uint64_t gen, bool waking, uint8_t reason);
extern void kova_obs_lock_edge(uint16_t kind, uint32_t task, uint32_t loc, uintptr_t lock, uint64_t gen);
extern uint64_t keel_carrier_current_owner_id(void);

typedef struct ready_sched ready_sched_t;
typedef struct obs_slot obs_slot_t;
typedef struct ready_task {
    struct ready_task *prev, *next;
    ready_sched_t* sched;
    keel_exec_rec_t* rec;
    uint64_t sim_id, task_id;
    struct ready_task *active_next, **active_link;
    uint8_t admission_lane, ops, phase;
    uint16_t resource_wait;
    uintptr_t resource_addr;
    uint64_t obs_wait_gen;
    bool park_committed, owner_only;
    bool* handoff; /* Protected by admission.gate until the first boundary. */
    keel_sched_obs_worker_t* obs_owner;
    obs_slot_t* obs_slot;
    uint64_t request_tag;
    keel_obs_entity_snap_t progress;
} ready_task_t;

enum { READY_TASK_CACHE_CAPACITY = 64 };

struct obs_slot {
    ready_task_t* task;
    obs_slot_t* next_free;
    uint64_t id, birth;
    uint32_t generation;
};

typedef struct obs_slots {
    struct obs_slots* next;
    obs_slot_t entries[KEEL_OBS_CURSOR_SLOTS];
} obs_slots_t;

struct keel_sched_obs_worker {
    ready_sched_t* sched;
    uint32_t worker_id;
    /* Protects live records, slot reuse and the registry links. A scan uses
     * trylock so a suspended publisher cannot hold up a scheduler boundary. */
    keel_os_mutex_t gate;
    obs_slots_t *first, *last;
    obs_slot_t* free;
    uint64_t births, phases[KEEL_OBS_WAIT_CHANNEL + 1];
    size_t slots;
    /* Owner-thread cursor. Its high-water mark and lifetime cutoff are set
     * once per epoch. No slot or live-frame pointer leaves the worker. */
    uint32_t scan_epoch;
    uint64_t scan_request_tag;
    obs_slots_t* scan_block;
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
    keel_os_mutex_t gate;
    atomic_bool has_tasks;
    ready_task_t *head, *tail;
} ready_queue_t;

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t drained;
    keel_task_stats_t stats;
    _Atomic uint64_t steal_count;
    uint64_t overload_rejections;
    keel_cleanup_reserve_t slots;
    bool closing;
} admission_t;

typedef struct {
    ready_sched_t* sched;
    size_t index;
    keel_os_thread_t thread;
    _Alignas(KEEL_TASK_ENVELOPE_BYTES) kova_sched_deque_t deque;
    /* Only the owner consumes pinned work. External submissions and
     * deque overflow are stealable even while the target is busy. */
    keel_os_mutex_t inbox_gate;
    _Atomic bool has_mail[2];
    keel_sl_task_layout_t *head[2], *tail[2];
    keel_ws_worker_stats_t stats;
    _Atomic uint64_t dispatch_count;
    _Atomic uint64_t idle_wait_count;
    _Atomic bool sleeping;
    /* One L1-hot handoff slot. Only the owning worker publishes into it;
     * thieves may claim it with an exchange when the deque is empty. */
    _Atomic(ready_task_t*) run_next;
    uint32_t pops, run_next_streak;
    keel_sched_obs_worker_t obs;
} ws_worker_t;
_Static_assert(_Alignof(ws_worker_t) == 64, "worker array alignment");

struct ready_sched {
    admission_t admission;
    /* Both lists are protected by admission.gate. Active includes permits. */
    ready_task_t *active, *free_tasks;
    size_t cached_tasks;
    kova_sched_park_t park;
    /* Destroy waits for active tasks and the tail of each wake callback. */
    _Atomic size_t in_flight_wakes;
    void* stackless;
    void (*poll)(void*);
    uint64_t (*tick)(void*, uint64_t);
    size_t inject_cursor;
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
    bool startup_failed, stopped;
    bool local_budget_turn;
    int32_t (*local_step)(void*);
    _Atomic(void*) local_peer;
    uint8_t local_cleanup_streak;
};

struct keel_ws_sched { ready_sched_t ready; };
struct keel_local_sched {
    ready_sched_t ready;
    keel_sched_obs_worker_t obs;
    keel_os_thread_id_t owner;
    bool draining, owner_only;
};
struct keel_os_sched { admission_t admission; };

static KEEL_THREAD_LOCAL ws_worker_t* current_worker;
static KEEL_THREAD_LOCAL keel_os_sched_t* current_os_mgr;
static KEEL_THREAD_LOCAL ready_task_t* obs_task;
static KEEL_THREAD_LOCAL keel_sched_obs_worker_t* obs_running;
static keel_cleanup_reserve_t foreign_cleanup_slots = {.lanes = {
    [KEEL_CLEANUP_CANCEL_PROPAGATION] = {.limit = 1},
    [KEEL_CLEANUP_IO_DRAIN] = {.limit = 1},
    [KEEL_CLEANUP_RESOURCE_RELEASE] = {.limit = 1},
}};

static bool obs_init(keel_sched_obs_worker_t* worker, ready_sched_t* sched, uint32_t id) {
    worker->sched = sched;
    worker->worker_id = id;
    atomic_init(&worker->running_since_mono_ns, 0);
    atomic_init(&worker->last_site_id, 0);
    atomic_init(&worker->in_systemstack, false);
    atomic_init(&worker->ack_epoch, 0);
    atomic_init(&worker->missed_slots, 0);
    atomic_init(&worker->page_ready, false);
    return keel_os_mutex_init(&worker->gate);
}

static void obs_destroy(keel_sched_obs_worker_t* worker) {
    obs_slots_t* block = worker->first;
    while (block) {
        obs_slots_t* next = block->next;
        free(block);
        block = next;
    }
    keel_os_mutex_destroy(&worker->gate);
}

static void obs_register(keel_sched_obs_worker_t* worker, ready_task_t* task) {
    static _Atomic uint64_t next_entity_id = 1;
    keel_os_mutex_lock(&worker->gate);
    task->obs_owner = worker;
    ++worker->phases[KEEL_OBS_WAIT_READY];
    obs_slot_t* slot = worker->free;
    if (slot) {
        worker->free = slot->next_free;
    } else {
        size_t index = worker->slots % KEEL_OBS_CURSOR_SLOTS;
        if (!index) {
            obs_slots_t* block = calloc(1, sizeof(*block));
            if (!block) {
                /* Pressure accounting survives a missing cursor slot. */
                atomic_fetch_add_explicit(&worker->missed_slots, 1, memory_order_relaxed);
                keel_os_mutex_unlock(&worker->gate);
                return;
            }
            if (worker->last) worker->last->next = block;
            else worker->first = block;
            worker->last = block;
        }
        slot = &worker->last->entries[index];
        slot->id = atomic_fetch_add_explicit(&next_entity_id, 1, memory_order_relaxed);
        ++worker->slots;
    }
    ++slot->generation;
    slot->birth = ++worker->births;
    slot->task = task;
    task->obs_slot = slot;
    task->progress = (keel_obs_entity_snap_t){
        .entity_id = slot->id,
        .generation = slot->generation,
        .since_mono_ns = keel_monotonic_now_ns(),
        .wait_kind = KEEL_OBS_WAIT_PARKED,
        .entity_kind = KEEL_OBS_ENTITY_TASK,
        .worker_id = worker->worker_id,
    };
    keel_os_mutex_unlock(&worker->gate);
}

static uint32_t obs_epoch(const keel_sched_obs_worker_t* worker) {
    return atomic_load_explicit(&worker->sched->obs_query_epoch, memory_order_acquire);
}

static bool obs_needs_tick(const keel_sched_obs_worker_t* worker) {
    uint32_t epoch = obs_epoch(worker);
    return epoch && (epoch != worker->scan_epoch || !worker->scan_complete) &&
           !atomic_load_explicit(&worker->page_ready, memory_order_acquire);
}

keel_sched_obs_page_t keel_sched_obs_cursor_tick(keel_sched_obs_worker_t* worker,
                                                size_t max_slots, keel_obs_entity_snap_t* out,
                                                size_t out_cap) {
    keel_sched_obs_page_t page = {0};
    if (!worker || !out || !out_cap || !max_slots) return page;
    uint32_t epoch = obs_epoch(worker);
    if (!epoch || (epoch == worker->scan_epoch && worker->scan_complete)) return page;
    atomic_store_explicit(&worker->ack_epoch, epoch, memory_order_release);
    if (!keel_os_mutex_trylock(&worker->gate)) return page;
    if (epoch != worker->scan_epoch) {
        worker->scan_epoch = epoch;
        worker->scan_request_tag = atomic_load_explicit(&worker->sched->obs_request_tag, memory_order_relaxed);
        worker->scan_block = worker->first;
        worker->scan_pos = 0;
        worker->scan_end = worker->slots;
        worker->scan_birth = worker->births;
    }
    if (max_slots > KEEL_OBS_CURSOR_SLOTS) max_slots = KEEL_OBS_CURSOR_SLOTS;
    page.epoch = epoch;
    while (worker->scan_pos < worker->scan_end &&
           page.slots_scanned < max_slots && page.count < out_cap) {
        size_t index = worker->scan_pos % KEEL_OBS_CURSOR_SLOTS;
        obs_slot_t* slot = &worker->scan_block->entries[index];
        ++worker->scan_pos;
        ++page.slots_scanned;
        if (index + 1 == KEEL_OBS_CURSOR_SLOTS) worker->scan_block = worker->scan_block->next;
        /* Read the slot and the generation together on every page. A task
         * born after the scan started cannot replace an earlier lifetime. */
        if (!slot->task || slot->birth > worker->scan_birth ||
            slot->generation != slot->task->progress.generation) continue;
        if (worker->scan_request_tag && slot->task->request_tag != worker->scan_request_tag) continue;
        keel_obs_entity_snap_t snap = slot->task->progress;
        snap.epoch = epoch;
        if (slot->task->phase < KEEL_OBS_WAIT_PARKED) {
            snap.wait_kind = slot->task->phase;
            snap.wait_target_id = 0;
            snap.wait_target_gen = 0;
            snap.async_depth = 0;
            memset(snap.async_sites, 0, sizeof(snap.async_sites));
        }
        out[page.count++] = snap;
    }
    page.complete = worker->scan_complete = worker->scan_pos == worker->scan_end;
    keel_os_mutex_unlock(&worker->gate);
    return page;
}

static void obs_boundary(keel_sched_obs_worker_t* worker) {
    uint32_t epoch = obs_epoch(worker);
    if (epoch && atomic_load_explicit(&worker->ack_epoch, memory_order_relaxed) != epoch) {
        atomic_store_explicit(&worker->ack_epoch, epoch, memory_order_release);
    }
    if (!obs_needs_tick(worker)) return;
    worker->page = keel_sched_obs_cursor_tick(worker, KEEL_OBS_CURSOR_SLOTS, worker->records,
                                             KEEL_OBS_CURSOR_SLOTS);
    if (worker->page.epoch) atomic_store_explicit(&worker->page_ready, true, memory_order_release);
}

keel_sched_obs_summary_t keel_sched_obs_summary(const keel_sched_obs_worker_t* worker,
                                               uint32_t epoch, uint64_t deadline_ns,
                                               uint64_t now_ns) {
    keel_sched_obs_summary_t summary = {0};
    if (!worker) return summary;
    summary.ack_epoch = atomic_load_explicit(&worker->ack_epoch, memory_order_acquire);
    summary.running_since_mono_ns =
        atomic_load_explicit(&worker->running_since_mono_ns, memory_order_acquire);
    summary.last_site_id = atomic_load_explicit(&worker->last_site_id, memory_order_relaxed);
    summary.in_systemstack = atomic_load_explicit(&worker->in_systemstack, memory_order_relaxed);
    summary.stale = epoch && summary.ack_epoch < epoch && deadline_ns && now_ns >= deadline_ns;
    summary.missed_slots = atomic_load_explicit(&worker->missed_slots, memory_order_relaxed);
    return summary;
}

static ready_task_t* current_ready_task(void) {
    ready_task_t* task = obs_task;
    return task && keel_task_current_exec() == task->rec ? task : NULL;
}

/* Charge before taking locks or publishing borrowed state. The counter
 * travels with the task and is replenished on each actual dispatch. */
void kova_sched_consume_op(void) {
    ready_task_t* task = current_ready_task();
    if (!task || --task->ops) return;
    if (!keel_carrier_on_coro_stack() || keel_trap_policy_active()) { task->ops = 1; return; }
    task->ops = 128;
    if (obs_running && task->sched->local_obs) task->sched->local_budget_turn = true;
    keel_coro_yield();
}

static uint64_t obs_rotl(uint64_t x, unsigned shift) { return (x << shift) | (x >> (64 - shift)); }

static void obs_sip_round(uint64_t v[4]) {
    v[0] += v[1];
    v[1] = obs_rotl(v[1], 13) ^ v[0];
    v[0] = obs_rotl(v[0], 32);
    v[2] += v[3];
    v[3] = obs_rotl(v[3], 16) ^ v[2];
    v[0] += v[3];
    v[3] = obs_rotl(v[3], 21) ^ v[0];
    v[2] += v[1];
    v[1] = obs_rotl(v[1], 17) ^ v[2];
    v[2] = obs_rotl(v[2], 32);
}

/* SipHash-2-4 specialized for one 64-bit resource address. */
static uint64_t obs_wait_id(const uint64_t key[2], const void* resource) {
    const uint64_t blocks[] = {(uint64_t)(uintptr_t)resource, UINT64_C(8) << 56};
    uint64_t v[] = {
        key[0] ^ UINT64_C(0x736f6d6570736575), key[1] ^ UINT64_C(0x646f72616e646f6d),
        key[0] ^ UINT64_C(0x6c7967656e657261), key[1] ^ UINT64_C(0x7465646279746573),
    };
    for (size_t i = 0; i < 2; ++i) {
        v[3] ^= blocks[i];
        obs_sip_round(v);
        obs_sip_round(v);
        v[0] ^= blocks[i];
    }
    v[2] ^= 0xff;
    for (unsigned i = 0; i < 4; ++i) obs_sip_round(v);
    return v[0] ^ v[1] ^ v[2] ^ v[3];
}

static void obs_clear_wait_target(ready_task_t* task) {
    task->resource_wait = 0;
    task->resource_addr = 0;
    task->progress.wait_kind = KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = 0;
    task->progress.wait_target_gen = 0;
}

static KEEL_THREAD_LOCAL struct {
    void (*fn)(void*);
    void* arg;
    bool fired;
} resource_wait_test_hook;

/* One-shot hook installed by a test task immediately before a resource wait. */
void keel_sched_obs_set_resource_wait_hook_for_test(void (*fn)(void*), void* arg) {
    resource_wait_test_hook.fn = fn;
    resource_wait_test_hook.arg = arg;
    resource_wait_test_hook.fired = false;
}

bool keel_sched_obs_resource_wait_hook_fired_for_test(void) {
    bool fired = resource_wait_test_hook.fired;
    resource_wait_test_hook.fired = false;
    return fired;
}

bool keel_sched_obs_run_resource_wait_hook_for_test(void) {
    void (*hook)(void*) = resource_wait_test_hook.fn;
    if (!hook) return false;
    void* arg = resource_wait_test_hook.arg;
    resource_wait_test_hook.fn = NULL;
    resource_wait_test_hook.arg = NULL;
    resource_wait_test_hook.fired = true;
    hook(arg);
    return true;
}

bool keel_sched_obs_begin_resource_wait(uint16_t wait_kind, const void* resource) {
    ready_task_t* task = current_ready_task();
    if (!task) return false;
    bool keyed = task->sched->obs_wait_key_ready && resource;
    uint64_t id = keyed ? obs_wait_id(task->sched->obs_wait_key, resource) : 0;
    keel_os_mutex_lock(&task->obs_owner->gate);
    task->resource_wait = wait_kind;
    task->resource_addr = (uintptr_t)resource;
    task->progress.wait_kind = keyed ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = keyed && !id ? 1 : id; /* Zero denotes no target. */
    task->progress.wait_target_gen = 0;
    keel_os_mutex_unlock(&task->obs_owner->gate);
    (void)keel_sched_obs_run_resource_wait_hook_for_test();
    return true;
}

void keel_sched_obs_end_resource_wait(void) {
    ready_task_t* task = current_ready_task();
    if (!task) return;
    keel_os_mutex_lock(&task->obs_owner->gate);
    obs_clear_wait_target(task);
    keel_os_mutex_unlock(&task->obs_owner->gate);
}

static keel_sched_obs_worker_t* current_obs_running(void) {
    return obs_running;
}

void keel_sched_obs_note_wait(uint16_t wait_kind, uint64_t wait_target_id,
                              uint32_t wait_target_gen, uint32_t last_site_id,
                              uint64_t request_tag, const keel_async_frame_hdr_t* frame) {
    ready_task_t* task = current_ready_task();
    if (!task) return;
    keel_sched_obs_worker_t* running = current_obs_running();
    if (running) atomic_store_explicit(&running->last_site_id, last_site_id, memory_order_relaxed);
    keel_sched_obs_worker_t* owner = task->obs_owner;
    if (!owner) return;
    uint32_t sites[KEEL_OBS_ASYNC_SITES] = {0};
    uint32_t depth = 0;
    while (frame && depth < KEEL_OBS_ASYNC_SITES) {
        sites[depth++] = frame->suspend_point;
        frame = frame->parent;
    }
    keel_heartbeat_sites(last_site_id, sites);
    keel_os_mutex_lock(&owner->gate);
    task->request_tag = request_tag;
    task->progress.wait_kind = wait_kind >= KEEL_OBS_WAIT_PARKED ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = wait_target_id;
    task->progress.wait_target_gen = wait_target_gen;
    task->progress.last_site_id = last_site_id;
    task->progress.async_depth = depth;
    memcpy(task->progress.async_sites, sites, sizeof(sites));
    keel_os_mutex_unlock(&owner->gate);
}

typedef struct {
    keel_sched_obs_worker_t* worker;
    void* (*fn)(void*);
    void* arg;
} obs_systemstack_t;

static void* obs_systemstack_enter(void* arg) {
    obs_systemstack_t* call = arg;
    bool previous = atomic_exchange_explicit(&call->worker->in_systemstack, true,
                                             memory_order_relaxed);
    void* result = call->fn(call->arg);
    atomic_store_explicit(&call->worker->in_systemstack, previous, memory_order_relaxed);
    return result;
}

void* keel_sched_obs_systemstack_call(void* (*fn)(void*), void* arg) {
    keel_sched_obs_worker_t* running = current_obs_running();
    if (!running) return keel_systemstack_call(fn, arg);
    obs_systemstack_t call = {running, fn, arg};
    return keel_systemstack_call(obs_systemstack_enter, &call);
}

void keel_sim_chaos_checkpoint(unsigned points) {
    ready_task_t* task = current_ready_task();
    if (!task || !task->sim_id) return;
    keel_sim_chaos_t* chaos = task->sched->chaos;
    uint64_t id = task->sim_id;
    if ((points & KEEL_SIM_CHAOS_YIELD_POINT) &&
        keel_sim_chaos_chance(chaos, chaos->yield_jitter_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_YIELD, id, 0);
        keel_coro_yield();
    }
    if ((points & KEEL_SIM_CHAOS_LOCK_POINT) &&
        keel_sim_chaos_chance(chaos, chaos->lock_contention_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_LOCK, id, 0);
        keel_coro_yield();
    }
    if ((points & KEEL_SIM_CHAOS_CANCEL_POINT) && !keel_task_exec_canceled(task->rec) &&
        keel_sim_chaos_chance(chaos, chaos->cancel_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_CANCEL, id, 0);
        keel_task_cancel_current();
    }
    if (!(points & KEEL_SIM_CHAOS_QUOTA_POINT)) return;
    if (keel_sim_chaos_chance(chaos, chaos->quota_trap_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_QUOTA, id, 0);
        keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "simulation quota exceeded");
    }
    if (keel_sim_chaos_chance(chaos, chaos->budget_trap_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_BUDGET, id, 0);
        keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "simulation budget exhausted");
    }
}

static ws_worker_t* active_worker(void) {
    /* Compensation carriers share a logical worker, never its deque bottom. */
    ready_task_t* task = current_ready_task();
    if (task && !obs_running && !task->sched->local_obs)
        return &task->sched->workers[task->obs_owner->worker_id];
    return current_worker;
}

int64_t keel_vthread_worker_index(void) {
    ws_worker_t* w = active_worker();
    return w ? (int64_t)w->index : -1;
}

bool kova_sched_admission_init(admission_t* admission, size_t max_tasks) {
    admission->slots.lanes[KEEL_ADMISSION_NORMAL].limit = max_tasks ? max_tasks : KEEL_SCHED_DEFAULT_MAX_TASKS;
    for (unsigned i = 1; i < KEEL_ADMISSION_LANES; ++i) admission->slots.lanes[i].limit = 1;
    atomic_init(&admission->steal_count, 0);
    if (!keel_os_mutex_init(&admission->gate)) return false;
    if (keel_os_cond_init(&admission->drained)) return true;
    keel_os_mutex_destroy(&admission->gate);
    return false;
}

void kova_sched_admission_destroy(admission_t* admission) {
    keel_os_cond_destroy(&admission->drained);
    keel_os_mutex_destroy(&admission->gate);
}

keel_spawn_err_t kova_sched_admission_acquire(admission_t* admission, uint8_t lane) {
    if (admission->closing) return KEEL_SPAWN_SHUTTING_DOWN;
    return keel_wait_cleanup_reserve_acquire(&admission->slots, lane) == KEEL_ADMIT_OVERLOADED
        ? KEEL_SPAWN_OVERLOADED : KEEL_SPAWN_OK;
}

void kova_sched_admission_release(admission_t* admission, uint8_t lane) {
    if (!keel_wait_cleanup_reserve_release(&admission->slots, lane))
        keel_rt_fatal_trap("scheduler admission release without a slot");
}

keel_cleanup_reserve_t* kova_sched_cleanup_reserve(void) {
    ready_task_t* task = current_ready_task();
    if (task) return &task->sched->admission.slots;
    if (current_os_mgr) return &current_os_mgr->admission.slots;
    return &foreign_cleanup_slots;
}

void keel_sched_run_cleanup_inline(uint8_t lane, keel_coro_fn_t fn, void* arg) {
    keel_cleanup_reserve_t* slots = kova_sched_cleanup_reserve();

    /* A live task holds its scheduler through the callback. Backend threads
     * have no task owner and use the process ledger. Cleanup must finish even
     * when the scheduler is closing or another callback holds this lane. */
    bool reserved = lane != KEEL_ADMISSION_NORMAL &&
        keel_wait_cleanup_reserve_acquire(slots, lane) == KEEL_ADMIT_CLEANUP_RESERVE;
    fn(arg);
    if (reserved && !keel_wait_cleanup_reserve_release(slots, lane))
        keel_rt_fatal_trap("scheduler cleanup release without a slot");
}

void kova_sched_admission_accept(admission_t* admission) {
    ++admission->stats.spawned_total;
    ++admission->stats.active_tasks;
}

static void retire_locked(admission_t* admission, uint8_t lane, bool completed) {
    kova_sched_admission_release(admission, lane);
    if (completed) ++admission->stats.completed_total;
    if (--admission->stats.active_tasks == 0) keel_os_cond_broadcast(&admission->drained);
}

void kova_sched_admission_complete_locked(admission_t* admission, uint8_t lane) {
    retire_locked(admission, lane, true);
}

bool kova_sched_admission_wait(admission_t* admission, uint64_t deadline_ns) {
    keel_os_mutex_lock(&admission->gate);
    while (admission->stats.active_tasks &&
           keel_os_cond_wait(&admission->drained, &admission->gate, deadline_ns)) {
        /* Completion and timeouts both recheck the drain predicate. */
    }
    bool idle = admission->stats.active_tasks == 0;
    keel_os_mutex_unlock(&admission->gate);
    return idle;
}

void kova_sched_admission_close(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    admission->closing = true;
    keel_os_mutex_unlock(&admission->gate);
}

void keel_ws_sched_begin_drain(keel_ws_sched_t* ws) { if (ws) kova_sched_admission_close(&ws->ready.admission); }
void keel_local_sched_begin_drain(keel_local_sched_t* s) { if (s) kova_sched_admission_close(&s->ready.admission); }

/* Once closed, a wake must already hold a live task. Both counts at zero
 * therefore define a terminal state without a second flag racing the waker. */
static keel_quiescence_t why_not_quiescent(ready_sched_t* s, uint64_t* ids, size_t cap) {
    keel_os_mutex_lock(&s->admission.gate);
    keel_quiescence_t q = {.active_tasks = s->admission.stats.active_tasks,
        .in_flight_wakes = atomic_load_explicit(&s->in_flight_wakes, memory_order_acquire)};
    if (s->admission.closing)
        q.state = q.active_tasks || q.in_flight_wakes ? KEEL_SCHED_DRAINING : KEEL_SCHED_QUIESCENT;
    for (ready_task_t* t = s->active; t && ids && cap; t = t->active_next, --cap) *ids++ = t->task_id;
    keel_os_mutex_unlock(&s->admission.gate);
    return q;
}

keel_quiescence_t keel_ws_sched_why_not_quiescent(keel_ws_sched_t* ws, uint64_t* ids, size_t cap) {
    return why_not_quiescent(&ws->ready, ids, cap);
}
keel_quiescence_t keel_local_sched_why_not_quiescent(keel_local_sched_t* s, uint64_t* ids, size_t cap) {
    return why_not_quiescent(&s->ready, ids, cap);
}

static keel_task_stats_t admission_stats(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    keel_task_stats_t result = admission->stats;
    result.steal_count = atomic_load_explicit(&admission->steal_count, memory_order_relaxed);
    keel_os_mutex_unlock(&admission->gate);
    return result;
}

static bool ready_queue_init(ready_queue_t* queue) {
    atomic_init(&queue->has_tasks, false);
    return keel_os_mutex_init(&queue->gate);
}

static void ready_push(ready_queue_t* queue, ready_task_t* task, bool at_head) {
    keel_os_mutex_lock(&queue->gate);
    bool was_empty = !queue->head;
    task->prev = at_head ? NULL : queue->tail;
    task->next = at_head ? queue->head : NULL;
    if (task->prev) task->prev->next = task;
    else queue->head = task;
    if (task->next) task->next->prev = task;
    else queue->tail = task;
    if (was_empty) atomic_store_explicit(&queue->has_tasks, true, memory_order_relaxed);
    keel_os_mutex_unlock(&queue->gate);
}

static ready_task_t* ready_pop(ready_queue_t* queue, bool at_head) {
    /* Empty victims are common when readiness wakes go to the injection
     * queue. Skip locking empty queues, while keeping all link accesses
     * under the gate. A push sets the flag before publishing its work epoch. */
    if (!atomic_load_explicit(&queue->has_tasks, memory_order_relaxed)) return NULL;
    keel_os_mutex_lock(&queue->gate);
    ready_task_t* task = at_head ? queue->head : queue->tail;
    if (task) {
        if (task->prev) task->prev->next = task->next;
        else queue->head = task->next;
        if (task->next) task->next->prev = task->prev;
        else queue->tail = task->prev;
        task->prev = task->next = NULL;
        if (!queue->head) atomic_store_explicit(&queue->has_tasks, false, memory_order_relaxed);
    }
    keel_os_mutex_unlock(&queue->gate);
    return task;
}

static bool ready_sched_init(ready_sched_t* sched, size_t max_tasks) {
    if (!kova_sched_admission_init(&sched->admission, max_tasks)) return false;
    ready_queue_t* queues[] = {&sched->injection, &sched->cleanup};
    size_t initialized = 0;
    for (; initialized < sizeof(queues) / sizeof(*queues); ++initialized)
        if (!ready_queue_init(queues[initialized])) goto fail;
    atomic_init(&sched->local_peer, NULL);
    atomic_init(&sched->native_workers, 0);
    atomic_init(&sched->park.epoch, 0);
    atomic_init(&sched->park.sleepers, 0);
    atomic_init(&sched->in_flight_wakes, 0);
    atomic_init(&sched->obs_query_epoch, 0);
    atomic_init(&sched->obs_request_tag, 0);
    /* Failed entropy disables resource edges for this scheduler. */
    sched->obs_wait_key_ready = keel_crypto_random_bytes((uint8_t*)sched->obs_wait_key,
                                                         sizeof(sched->obs_wait_key)) == 0;
    return true;

fail:
    while (initialized) keel_os_mutex_destroy(&queues[--initialized]->gate);
    kova_sched_admission_destroy(&sched->admission);
    return false;
}

/* Destroy may race a waker that published the last task but has not yet
 * returned. Spin only across that tiny tail, after active_tasks is already
 * zero, so the retry cannot observe a task that could publish more work. */
static bool ready_sched_wait_wakes(ready_sched_t* sched, uint64_t deadline_ns) {
    while (atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire) != 0) {
        if (deadline_ns && keel_monotonic_now_ns() >= deadline_ns) return false;
        keel_wait_spin_yield();
    }
    return true;
}

static void ready_sched_destroy(ready_sched_t* sched) {
    (void)ready_sched_wait_wakes(sched, 0);
    while (sched->free_tasks) {
        ready_task_t* task = sched->free_tasks;
        sched->free_tasks = task->next;
        free(task);
    }
    keel_os_mutex_destroy(&sched->cleanup.gate);
    keel_os_mutex_destroy(&sched->injection.gate);
    kova_sched_admission_destroy(&sched->admission);
}

static void park_locked(ready_sched_t* sched, uint32_t epoch, uint64_t deadline_ns) {
    keel_os_mutex_unlock(&sched->admission.gate);
    kova_sched_park_wait(&sched->park, epoch, deadline_ns);
    keel_os_mutex_lock(&sched->admission.gate);
}

static void publish_work_fast(ready_sched_t* sched, bool broadcast) {
    kova_sched_park_publish(&sched->park, broadcast ? SIZE_MAX : 1);
}

static bool obs_query(ready_sched_t* sched, uint32_t epoch, uint64_t request_tag) {
    keel_os_mutex_lock(&sched->admission.gate);
    bool advanced = epoch > atomic_load_explicit(&sched->obs_query_epoch, memory_order_relaxed);
    if (advanced) {
        atomic_store_explicit(&sched->obs_request_tag, request_tag, memory_order_relaxed);
        atomic_store_explicit(&sched->obs_query_epoch, epoch, memory_order_release);
        publish_work_fast(sched, true);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return advanced;
}

bool keel_ws_sched_obs_query(keel_ws_sched_t* sched, uint32_t epoch) {
    return sched && obs_query(&sched->ready, epoch, 0);
}

bool keel_local_sched_obs_query(keel_local_sched_t* sched, uint32_t epoch) {
    return sched && obs_query(&sched->ready, epoch, 0);
}

keel_sched_obs_worker_t* keel_ws_sched_obs_worker(keel_ws_sched_t* sched, size_t index) {
    return sched && index < sched->ready.num_workers ? &sched->ready.workers[index].obs : NULL;
}

keel_sched_obs_worker_t* keel_local_sched_obs_worker(keel_local_sched_t* sched) { return sched ? &sched->obs : NULL; }

bool keel_sched_obs_poll(keel_sched_obs_worker_t* worker, keel_sched_obs_page_t* page,
                         keel_obs_entity_snap_t* out, size_t out_cap) {
    if (!worker || !page || !atomic_load_explicit(&worker->page_ready, memory_order_acquire)) {
        return false;
    }
    if (worker->page.count && (!out || worker->page.count > out_cap)) return false;
    *page = worker->page;
    if (page->count) memcpy(out, worker->records, page->count * sizeof(*out));
    atomic_store_explicit(&worker->page_ready, false, memory_order_release);
    if (!page->complete || page->epoch != obs_epoch(worker)) publish_work_fast(worker->sched, true);
    return true;
}

keel_obs_status_t keel_ws_sched_obs_snapshot(void* ctx, uint16_t opcode, uint64_t entity_or_tag,
    uint32_t generation, const uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES], uint8_t* out, uint32_t* length) {
    keel_ws_sched_t* scheduler = ctx;
    *length = 0;
    if (!scheduler) return KEEL_OBS_UNAVAILABLE;
    ready_sched_t* sched = &scheduler->ready;
    const bool drill = opcode == KEEL_OBS_OP_DRILL_DOWN;
    const bool causal = opcode == KEEL_OBS_OP_CAUSAL_SLICE;
    const uint32_t epoch = atomic_load_explicit(&sched->obs_query_epoch, memory_order_acquire) + 1;
    const uint64_t start = keel_monotonic_now_ns(), deadline = start + UINT64_C(10000000);
    if (!epoch || !obs_query(sched, epoch, causal ? entity_or_tag : 0)) return KEEL_OBS_UNAVAILABLE;

    _Static_assert(sizeof(keel_obs_evidence_header_t) == 32, "snapshot header size");
    _Static_assert(sizeof(keel_obs_shard_wire_t) == 24, "snapshot shard size");
    uint16_t workers = sched->num_workers > KEEL_OBS_SNAPSHOT_WORKERS ?
        KEEL_OBS_SNAPSHOT_WORKERS : (uint16_t)sched->num_workers;
    keel_obs_evidence_header_t header = { .start_mono_ns = start, .shards = workers,
        .build_id_bytes = 2 * KEEL_OBS_BUILD_ID_BYTES };
    bool partial = causal || workers < sched->num_workers;
    const char* hex = "0123456789abcdef";
    uint8_t* text_id = out + sizeof(header);
    for (size_t byte = 0; byte < KEEL_OBS_BUILD_ID_BYTES; ++byte) {
        text_id[2 * byte] = (uint8_t)hex[build_id[byte] >> 4];
        text_id[2 * byte + 1] = (uint8_t)hex[build_id[byte] & 15];
    }
    uint8_t* shards = text_id + header.build_id_bytes;
    uint8_t* next = shards + workers * sizeof(keel_obs_shard_wire_t);
    for (uint16_t index = 0; index < workers; ++index) {
        keel_sched_obs_worker_t* worker = &sched->workers[index].obs;
        bool complete = false;
        for (unsigned pages = 0; pages < KEEL_OBS_SNAPSHOT_PAGES && !complete;) {
            if (keel_monotonic_now_ns() >= deadline || (drill && header.entities)) break;
            keel_sched_obs_page_t page;
            keel_obs_entity_snap_t records[KEEL_OBS_CURSOR_SLOTS];
            if (!keel_sched_obs_poll(worker, &page, records, KEEL_OBS_CURSOR_SLOTS)) {
                keel_wait_spin_yield();
                continue;
            }
            ++pages;
            if (page.epoch != epoch) continue;
            complete = page.complete;
            for (size_t i = 0; i < page.count; ++i) {
                const keel_obs_entity_snap_t* record = &records[i];
                if (drill && (record->entity_id != entity_or_tag || record->generation != generation)) continue;
                if (header.entities == KEEL_OBS_PAGE_MAX) {
                    partial = true;
                    break;
                }
                memcpy(next, record, KEEL_OBS_ENTITY_WIRE_BYTES);
                next += KEEL_OBS_ENTITY_WIRE_BYTES;
                ++header.entities;
                if (drill) break;
            }
        }
        if (!complete && !(drill && header.entities)) partial = true;
        const keel_sched_obs_summary_t summary = keel_sched_obs_summary(worker, epoch, deadline, keel_monotonic_now_ns());
        if (summary.missed_slots) partial = true;
        const keel_obs_shard_wire_t shard = {index, summary.ack_epoch, summary.running_since_mono_ns,
            summary.last_site_id, (summary.in_systemstack ? KEEL_OBS_SHARD_IN_SYSTEMSTACK : 0u) |
                (summary.stale ? KEEL_OBS_SHARD_STALE : 0u) |
                (summary.missed_slots ? KEEL_OBS_SHARD_MISSED_SLOTS : 0u)};
        memcpy(shards + index * sizeof(shard), &shard, sizeof(shard));
    }
    header.end_mono_ns = keel_monotonic_now_ns();
    memcpy(out, &header, sizeof(header));
    *length = (uint32_t)(next - out);
    return partial ? KEEL_OBS_PARTIAL : KEEL_OBS_OK;
}

static void queue_task(ready_sched_t* sched, ready_task_t* task) {
    ws_worker_t* worker = current_worker;
    if (worker && worker->sched == sched &&
        kova_sched_deque_push(&worker->deque, (uintptr_t)task)) return;
    ready_push(&sched->injection, task, false);
}

/* Each task stays on its registration shard across steals. */
static void phase_locked(ready_task_t* task, uint8_t phase) {
    --task->obs_owner->phases[task->phase];
    task->phase = phase;
    ++task->obs_owner->phases[phase];
}

static void ready_task_parked(void* owner) {
    ready_task_t* task = owner;
    keel_os_mutex_lock(&task->obs_owner->gate);
    uint16_t kind = task->resource_wait;
    uint64_t wait_gen = ++task->obs_wait_gen;
    if (!wait_gen) wait_gen = ++task->obs_wait_gen;
    uint32_t wait_gen32 = (uint32_t)wait_gen;
    if (!wait_gen32) wait_gen32 = 1u;
    if (task->progress.wait_target_id != 0 && task->progress.wait_target_gen == 0) {
        task->progress.wait_target_gen = wait_gen32;
    }
    task->park_committed = true;
    uint64_t target_id = task->progress.wait_target_id;
    uintptr_t resource_addr = task->resource_addr;
    uint64_t task_id = task->task_id;
    uint16_t obs_kind = kind ? kind : (uint16_t)KEEL_OBS_WAIT_PARKED;
    phase_locked(task, kind == KEEL_OBS_WAIT_IO || kind == KEEL_OBS_WAIT_CHANNEL ? kind : KEEL_OBS_WAIT_PARKED);
    task->progress.since_mono_ns = keel_monotonic_now_ns();
    keel_os_mutex_unlock(&task->obs_owner->gate);
    if (kova_obs_active() && task_id > 0 && task_id <= UINT32_MAX) {
        if (obs_kind == KEEL_OBS_WAIT_LOCK && resource_addr) {
            kova_obs_lock_edge(0x1009u, (uint32_t)task_id, 0u, resource_addr, wait_gen);
        }
        kova_obs_wait_edge((uint32_t)task_id, target_id ? target_id : (uint64_t)resource_addr,
                           wait_gen, false, (uint8_t)obs_kind);
    }
}

void kova_sched_blocked(bool blocked, uint64_t waker_id) {
    ready_task_t* task = current_ready_task();
    if (!task) return;
    if (blocked) {
        ready_task_parked(task);
        return;
    }
    keel_sched_obs_worker_t* obs = task->obs_owner;
    keel_os_mutex_lock(&obs->gate);
    bool was_parked = task->park_committed;
    uint64_t wait_gen = task->obs_wait_gen;
    uint16_t obs_kind = task->resource_wait ? task->resource_wait : (uint16_t)KEEL_OBS_WAIT_PARKED;
    uint64_t task_id = task->task_id;
    task->park_committed = false;
    phase_locked(task, KEEL_OBS_WAIT_RUNNING);
    task->progress.since_mono_ns = keel_monotonic_now_ns();
    obs_clear_wait_target(task);
    task->progress.async_depth = 0;
    memset(task->progress.async_sites, 0, sizeof(task->progress.async_sites));
    keel_os_mutex_unlock(&obs->gate);
    if (was_parked && kova_obs_active() && task_id > 0 && task_id <= UINT32_MAX) {
        kova_obs_wait_edge((uint32_t)task_id, waker_id,
                           wait_gen, true, (uint8_t)obs_kind);
    }
}

static keel_spawn_err_t ready_sched_prepare_locked(ready_sched_t* sched, keel_coro_fn_t fn, void* arg,
                                                   uint8_t lane,
                                                   ready_task_t** out) {
    admission_t* admission = &sched->admission;
    keel_spawn_err_t status = kova_sched_admission_acquire(admission, lane);
    if (status != KEEL_SPAWN_OK) return status;

    ready_task_t* task = sched->free_tasks;
    if (task) {
        sched->free_tasks = task->next;
        --sched->cached_tasks;
        *task = (ready_task_t){0};
    } else {
        task = calloc(1, sizeof(*task));
    }
    if (task) task->rec = keel_exec_create(fn, arg);
    if (!task || !task->rec) {
        free(task);
        kova_sched_admission_release(admission, lane);
        return KEEL_SPAWN_OVERLOADED;
    }
    task->sched = sched;
    task->admission_lane = lane;
    task->task_id = keel_exec_owner_id(task->rec);
    task->active_link = &sched->active;
    task->active_next = sched->active;
    if (sched->active) sched->active->active_link = &task->active_next;
    sched->active = task;
    ++admission->stats.active_tasks;
    *out = task;
    return KEEL_SPAWN_OK;
}

static void ready_sched_commit_locked(ready_task_t* task) {
    ready_sched_t* sched = task->sched;
    keel_sched_obs_worker_t* obs = sched->local_obs;
    if (!obs) obs = &sched->workers[sched->admission.stats.spawned_total % sched->num_workers].obs;
    obs_register(obs, task);
    ++sched->admission.stats.spawned_total;
    if (sched->chaos) {
        task->sim_id = sched->admission.stats.spawned_total;
        ++sched->chaos->leaked_tasks;
        keel_sim_chaos_trace(sched->chaos, KEEL_CHAOS_SPAWN, task->sim_id, 0);
    }
    if (task->admission_lane) ready_push(&sched->cleanup, task, false);
    else queue_task(sched, task);
    publish_work_fast(sched, false);
}

static keel_spawn_err_t ready_sched_spawn(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                         keel_coro_fn_t fn, void* arg, uint8_t lane, void** reservation) {
    if (!ws && !local) return KEEL_SPAWN_SHUTTING_DOWN;
    if (!lane) kova_sched_consume_op();
    ready_sched_t* sched = ws ? &ws->ready : &local->ready;
    keel_os_mutex_lock(&sched->admission.gate);
    ready_task_t* task;
    keel_spawn_err_t status = ready_sched_prepare_locked(sched, fn, arg, lane, &task);
    if (status == KEEL_SPAWN_OVERLOADED && !lane) ++sched->admission.overload_rejections;
    if (status == KEEL_SPAWN_OK) {
        /* Only raw local C peers can use a compensation carrier. Managed
         * callbacks, including direct native spawns, may be non-Send. */
        task->owner_only = local && (local->owner_only || reservation || lane || sched->chaos);
        if (reservation) *reservation = task;
        else ready_sched_commit_locked(task);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return status;
}

/* The manager destroys its stackless scheduler before this ledger's owner. */
keel_cleanup_reserve_t* kova_sched_admission_slots(void* scheduler, bool isolated) {
    ready_sched_t* ready = isolated ? &((keel_ws_sched_t*)scheduler)->ready
                                    : &((keel_local_sched_t*)scheduler)->ready;
    return &ready->admission.slots;
}

keel_spawn_err_t keel_sched_prepare_spawn(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                          keel_coro_fn_t fn, void* arg, void** reservation) {
    return ready_sched_spawn(ws, local, fn, arg, KEEL_ADMISSION_NORMAL, reservation);
}

void keel_sched_commit_spawn(void* reservation) {
    ready_task_t* task = reservation;
    ready_sched_t* sched = task->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    ready_sched_commit_locked(task);
    keel_os_mutex_unlock(&sched->admission.gate);
}

static void finish_handoff_locked(ready_task_t* task) {
    if (!task->handoff) return;
    *task->handoff = true;
    task->handoff = NULL;
    keel_os_cond_broadcast(&task->sched->admission.drained);
}

static void ready_task_retire(ready_task_t* task, bool completed) {
    ready_sched_t* sched = task->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    finish_handoff_locked(task);
    *task->active_link = task->active_next;
    if (task->active_next) task->active_next->active_link = task->active_link;
    retire_locked(&sched->admission, task->admission_lane, completed);
    if ((!completed || sched->local_obs) && !sched->admission.stats.active_tasks) publish_work_fast(sched, false);
    if (sched->cached_tasks < READY_TASK_CACHE_CAPACITY) {
        task->next = sched->free_tasks;
        sched->free_tasks = task;
        ++sched->cached_tasks;
        task = NULL;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    free(task);
}

void keel_sched_abort_spawn(void* reservation) {
    ready_task_t* task = reservation;
    keel_exec_dispose(task->rec);
    ready_task_retire(task, false);
}

/* Native callbacks and stackless continuations use the same deque.
 * Tag opaque queue values only. Untag before accessing either payload. */
#define SL_TAG ((uintptr_t)1)
static ready_task_t* sl_item(keel_sl_task_layout_t* task) {
    return (ready_task_t*)((uintptr_t)task | SL_TAG);
}

void kova_ws_attach(keel_ws_sched_t* pool, void* sl, void (*poll)(void*),
                    uint64_t (*tick)(void*, uint64_t)) {
    ready_sched_t* sched = &pool->ready;
    /* Lifetime barrier for timer polling. Detach follows the last active
     * poll. Queue publication never acquires the admission gate. */
    keel_os_mutex_lock(&sched->admission.gate);
    sched->stackless = sl;
    sched->poll = poll;
    sched->tick = tick;
    keel_os_mutex_unlock(&sched->admission.gate);
}

void kova_ws_detach(keel_ws_sched_t* pool) {
    kova_ws_attach(pool, NULL, NULL, NULL);
}

void kova_ws_timer_changed(keel_ws_sched_t* pool) {
    publish_work_fast(&pool->ready, false);
}

uintptr_t kova_ws_owner(void) { return (uintptr_t)current_worker; }

/* The stackless registration gate serializes producers and inject_cursor.
 * Only the worker touches its deque bottom. Full rings fall back to mail. */
void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake) {
    ready_sched_t* sched = &pool->ready;
    ws_worker_t* owner = (ws_worker_t*)(uintptr_t)task->run.pin;
    unsigned lane = owner != NULL;
    ws_worker_t* w = current_worker;
    if (owner) w = owner;
    else if (!w || w->sched != sched)
        w = &sched->workers[sched->inject_cursor++ % sched->num_workers];
    else {
        ready_task_t* empty = NULL;
        if ((wake && atomic_compare_exchange_strong_explicit(&w->run_next, &empty, sl_item(task),
                                                              memory_order_release, memory_order_relaxed)) ||
            kova_sched_deque_push(&w->deque, (uintptr_t)sl_item(task))) {
            publish_work_fast(sched, false);
            return;
        }
    }
    keel_os_mutex_lock(&w->inbox_gate);
    task->run.next_ready = 0;
    if (w->tail[lane]) w->tail[lane]->run.next_ready = (uintptr_t)task;
    else w->head[lane] = task;
    w->tail[lane] = task;
    atomic_store_explicit(&w->has_mail[lane], true, memory_order_release);
    keel_os_mutex_unlock(&w->inbox_gate);
    /* A shared epoch cannot select a specific sleeper. */
    publish_work_fast(sched, owner != NULL);
}

static ready_task_t* take_mail(ws_worker_t* w, unsigned lane) {
    if (!atomic_load_explicit(&w->has_mail[lane], memory_order_acquire)) return NULL;
    keel_os_mutex_lock(&w->inbox_gate);
    keel_sl_task_layout_t* task = w->head[lane];
    if (task) {
        w->head[lane] = (void*)(uintptr_t)task->run.next_ready;
        if (!w->head[lane]) {
            w->tail[lane] = NULL;
            atomic_store_explicit(&w->has_mail[lane], false, memory_order_release);
        }
        task->run.next_ready = 0;
    }
    keel_os_mutex_unlock(&w->inbox_gate);
    return task ? sl_item(task) : NULL;
}

static void dispatch_task(ready_sched_t* sched, keel_sched_obs_worker_t* running, ready_task_t* task) {
    if ((uintptr_t)task & SL_TAG) {
        sched->poll((void*)((uintptr_t)task & ~SL_TAG));
        return;
    }
    keel_exec_rec_t* rec = task->rec;
    keel_sim_chaos_t* chaos = sched->chaos;
    const uint64_t sim_id = task->sim_id;
    task->ops = 128;
    if (chaos) {
        ++chaos->dispatches;
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_DISPATCH, sim_id, keel_task_exec_canceled(rec));
    }
    keel_sched_obs_worker_t* owner = task->obs_owner;
    obs_slot_t* slot = task->obs_slot;
    const uint64_t now = keel_monotonic_now_ns();
    uint32_t sites[KEEL_OBS_ASYNC_SITES];
    keel_os_mutex_lock(&owner->gate);
    phase_locked(task, KEEL_OBS_WAIT_RUNNING);
    task->progress.since_mono_ns = now;
    task->progress.worker_id = running ? running->worker_id : owner->worker_id;
    uint32_t site = task->progress.last_site_id;
    memcpy(sites, task->progress.async_sites, sizeof(sites));
    keel_os_mutex_unlock(&owner->gate);
    ready_task_t* previous_obs_task = obs_task;
    keel_sched_obs_worker_t* previous_obs_running = obs_running;
    obs_task = task;
    obs_running = running;
    if (running) {
        atomic_store_explicit(&running->last_site_id, site, memory_order_relaxed);
        atomic_store_explicit(&running->running_since_mono_ns, now, memory_order_release);
    }
    keel_heartbeat_snapshot_t previous = keel_heartbeat_enter(now, site, sites);
    keel_sched_carrier_hb128_step(keel_carrier_hb128_current(), site);
    bool finished = keel_exec_dispatch(rec);
    keel_heartbeat_leave(previous);
    if (running) atomic_store_explicit(&running->running_since_mono_ns, 0, memory_order_release);
    keel_carrier_warn_stall(now);
    obs_task = previous_obs_task;
    obs_running = previous_obs_running;
    /* A suspended task may already have finished on another worker. */
    if (finished) {
        keel_os_mutex_lock(&owner->gate);
        --owner->phases[KEEL_OBS_WAIT_RUNNING];
        if (slot) slot->task = NULL;
        if (slot && slot->generation != UINT32_MAX) {
            slot->next_free = owner->free;
            owner->free = slot;
        }
        keel_os_mutex_unlock(&owner->gate);
    }
    if (chaos) {
        keel_sim_chaos_trace(chaos, finished ? KEEL_CHAOS_COMPLETE : KEEL_CHAOS_SUSPEND,
                             sim_id, 0);
        if (finished) {
            --chaos->leaked_tasks;
            if (*keel_carrier_cleanup_slot(rec)) {
                keel_sim_chaos_observe(chaos, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, sim_id, 0);
            }
        }
    }
    if (finished) {
        keel_exec_dispose(rec);
        ready_task_retire(task, true);
    }
}

static ready_task_t* worker_take_run_next(ws_worker_t* worker) {
    if (!atomic_load_explicit(&worker->run_next, memory_order_relaxed)) return NULL;
    return atomic_exchange_explicit(&worker->run_next, NULL, memory_order_acq_rel);
}

/* Leave native peers for available workers without letting a native
 * deque entry hide a continuation. Never publish to a foreign bottom. */
static ready_task_t* take_deque(ws_worker_t* worker, bool steal, bool native) {
    ready_task_t* task = (ready_task_t*)(steal ? kova_sched_deque_steal(&worker->deque)
                                               : kova_sched_deque_pop(&worker->deque));
    if (task && !native && !((uintptr_t)task & SL_TAG)) {
        ready_push(&worker->sched->injection, task, false);
        publish_work_fast(worker->sched, false);
        return NULL;
    }
    return task;
}

static ready_task_t* worker_take(ws_worker_t* worker, bool* stolen, bool native) {
    ready_sched_t* sched = worker->sched;
    ++worker->pops;
    ready_task_t* cleanup = native ? ready_pop(&sched->cleanup, true) : NULL;
    if (cleanup) return cleanup;
    /* Bypass the direct slot periodically so injected, queued, and
     * expired work cannot be starved by a wake-handoff ping-pong. */
    bool fair = worker->run_next_streak >= 15;
    if (fair) worker->run_next_streak = 0;
    if (!fair) {
        ready_task_t* direct = worker_take_run_next(worker);
        if (direct) {
            ++worker->run_next_streak;
            return direct;
        }
        worker->run_next_streak = 0;
    }
    ready_task_t* task = NULL;
    if ((worker->pops & 1) != 0) task = take_mail(worker, 1);
    if (!task && (fair || (worker->pops & 15) == 0)) {
        task = native ? ready_pop(&sched->injection, true) : NULL;
        if (!task) task = take_mail(worker, 0);
    }
    /* Periodically take the oldest item so one self-yielding continuation
     * cannot monopolize the bottom of a single-worker deque. */
    if (!task && (worker->pops & 15) == 0)
        task = take_deque(worker, true, native);
    if (!task) task = take_deque(worker, false, native);
    if (!task) task = take_mail(worker, 1);
    if (!task) task = take_mail(worker, 0);
    if (!task) task = native ? ready_pop(&sched->injection, true) : NULL;
    if (task) return task;
    /* The fair turn skipped the direct slot above; drain it before sleep. */
    task = worker_take_run_next(worker);
    if (task) return task;

    size_t victim = worker->index;
    for (size_t i = 1; i < sched->num_workers; ++i) {
        if (++victim == sched->num_workers) victim = 0;
        ws_worker_t* target = &sched->workers[victim];
        task = take_deque(target, true, native);
        if (!task) task = take_mail(target, 0);
        if (!task) task = worker_take_run_next(target);
        if (task) {
            if ((uintptr_t)task & SL_TAG) kova_record_sl_steal();
            *stolen = true;
            return task;
        }
    }
    return NULL;
}

/* Retry a contended observation registry without committing to an
 * indefinite sleep after a page was drained. */
static uint64_t obs_wait_deadline(keel_sched_obs_worker_t* obs, uint64_t deadline) {
    if (!obs_needs_tick(obs)) return deadline;
    uint64_t retry = keel_monotonic_now_ns() + 1000000;
    return !deadline || retry < deadline ? retry : deadline;
}

static void worker_count_dispatch(ws_worker_t* worker, bool stolen) {
    atomic_fetch_add_explicit(&worker->dispatch_count, 1, memory_order_relaxed);
    if (stolen) atomic_fetch_add_explicit(&worker->sched->admission.steal_count, 1,
                                          memory_order_relaxed);
}

/* admission.gate pins the attached scheduler through timer promotion. */
static uint64_t tick_stackless_locked(ready_sched_t* sched) {
    return sched->stackless ? sched->tick(sched->stackless, keel_monotonic_now_ns()) : 0;
}

static ready_task_t* worker_wait_for_work(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    bool stolen = false;
    for (;;) {
        if ((worker->pops & 15) != 0) {
            ready_task_t* fast = worker_take(worker, &stolen, true);
            if (fast) {
                worker_count_dispatch(worker, stolen);
                return fast;
            }
        }
        obs_boundary(&worker->obs);
        keel_os_mutex_lock(&sched->admission.gate);
        if (sched->stopped) {
            keel_os_mutex_unlock(&sched->admission.gate);
            return NULL;
        }
        /* Register before checking both timer and queue publications. */
        uint32_t epoch = kova_sched_park_begin(&sched->park);
        uint64_t deadline = tick_stackless_locked(sched);
        keel_os_mutex_unlock(&sched->admission.gate);
        ready_task_t* task = worker_take(worker, &stolen, true);
        if (!task) {
            atomic_fetch_add_explicit(&worker->idle_wait_count, 1, memory_order_relaxed);
            atomic_store_explicit(&worker->sleeping, true, memory_order_relaxed);
            kova_sched_park_wait(&sched->park, epoch, obs_wait_deadline(&worker->obs, deadline));
            atomic_store_explicit(&worker->sleeping, false, memory_order_relaxed);
        }
        kova_sched_park_end(&sched->park);
        if (task) {
            worker_count_dispatch(worker, stolen);
            return task;
        }
    }
}

static void worker_main(void* arg) {
    ws_worker_t* worker = arg;
    ready_sched_t* sched = worker->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    ++sched->started;
    publish_work_fast(sched, true);
    keel_os_mutex_unlock(&sched->admission.gate);

    keel_heartbeat_attach();
    current_worker = worker;
    for (;;) {
        obs_boundary(&worker->obs);
        ready_task_t* task = worker_wait_for_work(worker);
        if (!task) break;
        /* Count occupied worker stacks, never queued jobs or reservations. */
        bool native = !((uintptr_t)task & SL_TAG);
        if (native) atomic_fetch_add_explicit(&sched->native_workers, 1, memory_order_relaxed);
        dispatch_task(sched, &worker->obs, task);
        if (native) atomic_fetch_sub_explicit(&sched->native_workers, 1, memory_order_relaxed);
    }
    current_worker = NULL;
    keel_heartbeat_detach();
}

static void workers_stop(ready_sched_t* sched, size_t started) {
    keel_os_mutex_lock(&sched->admission.gate);
    sched->stopped = true;
    publish_work_fast(sched, true);
    keel_os_mutex_unlock(&sched->admission.gate);
    for (size_t i = 0; i < started; ++i) keel_os_thread_join(sched->workers[i].thread);
}

static size_t default_workers(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    long count = (long)info.dwNumberOfProcessors;
#else
    long count = sysconf(_SC_NPROCESSORS_ONLN);
#endif
    if (count < 2) return 2;
    return count <= 32 ? (size_t)count : 32;
}

static bool worker_init(ws_worker_t* worker, ready_sched_t* sched, size_t index, size_t max_tasks) {
    worker->sched = sched;
    worker->index = index;
    atomic_init(&worker->dispatch_count, 0);
    atomic_init(&worker->idle_wait_count, 0);
    atomic_init(&worker->sleeping, false);
    atomic_init(&worker->run_next, NULL);
    size_t capacity = 32;
    while (capacity < 4096 && (!max_tasks || capacity < max_tasks)) capacity *= 2;
    worker->deque.slots = calloc(capacity, sizeof(*worker->deque.slots));
    if (!worker->deque.slots) return false;
    worker->deque.mask = capacity - 1;
    atomic_init(&worker->has_mail[0], false);
    atomic_init(&worker->has_mail[1], false);
    if (!keel_os_mutex_init(&worker->inbox_gate)) goto fail_deque;
    if (obs_init(&worker->obs, sched, (uint32_t)index)) return true;

    keel_os_mutex_destroy(&worker->inbox_gate);
fail_deque:
    free(worker->deque.slots);
    return false;
}

static void workers_destroy(ready_sched_t* sched, size_t count) {
    for (size_t i = 0; i < count; ++i) {
        ws_worker_t* worker = &sched->workers[i];
        obs_destroy(&worker->obs);
        free(worker->deque.slots);
        keel_os_mutex_destroy(&worker->inbox_gate);
    }
    keel_task_aligned_free(sched->workers);
}

keel_ws_sched_t* keel_ws_sched_create(size_t num_workers, size_t max_tasks) {
    keel_ws_sched_t* manager = calloc(1, sizeof(*manager));
    if (!manager) return NULL;
    ready_sched_t* sched = &manager->ready;
    if (!ready_sched_init(sched, max_tasks)) {
        free(manager);
        return NULL;
    }
    sched->num_workers = num_workers ? num_workers : default_workers();
    size_t initialized = 0, started = 0;
    if (sched->num_workers > UINT32_MAX || sched->num_workers > SIZE_MAX / sizeof(ws_worker_t)) goto fail;
    size_t bytes = sched->num_workers * sizeof(ws_worker_t);
    sched->workers = keel_task_aligned_alloc(bytes);
    if (!sched->workers) goto fail;
    memset(sched->workers, 0, bytes);
    for (; initialized < sched->num_workers; ++initialized) {
        if (!worker_init(&sched->workers[initialized], sched, initialized, max_tasks)) goto fail;
    }
    for (; started < sched->num_workers; ++started) {
        ws_worker_t* worker = &sched->workers[started];
        if (!keel_os_worker_start(&worker->thread, worker_main, worker)) goto fail;
    }
    keel_os_mutex_lock(&sched->admission.gate);
    while (sched->started != started) {
        uint32_t epoch = kova_sched_park_begin(&sched->park);
        park_locked(sched, epoch, 0);
        kova_sched_park_end(&sched->park);
    }
    bool failed = sched->startup_failed;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!failed) return manager;

fail:
    if (started) workers_stop(sched, started);
    workers_destroy(sched, initialized);
    ready_sched_destroy(sched);
    free(manager);
    return NULL;
}

keel_spawn_err_t keel_ws_sched_spawn(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn(sched, NULL, fn, arg, KEEL_ADMISSION_NORMAL, NULL);
}

void keel_ws_sched_run_cleanup(keel_ws_sched_t* sched, uint8_t lane, keel_coro_fn_t fn, void* arg) {
    if (lane == KEEL_ADMISSION_NORMAL || ready_sched_spawn(sched, NULL, fn, arg, lane, NULL) != KEEL_SPAWN_OK)
        fn(arg);
}

bool kova_ws_runs_here(keel_ws_sched_t* sched) {
    ws_worker_t* cw = active_worker();
    return sched && cw && cw->sched == &sched->ready;
}

bool keel_ws_sched_wait_idle(keel_ws_sched_t* sched, uint64_t deadline_ns) {
    ws_worker_t* cw = active_worker();
    if (!sched || (cw && cw->sched == &sched->ready)) return false;
    return kova_sched_admission_wait(&sched->ready.admission, deadline_ns) &&
           ready_sched_wait_wakes(&sched->ready, deadline_ns);
}

void keel_ws_sched_destroy(keel_ws_sched_t* sched) {
    if (!sched) return;
    keel_ws_sched_begin_drain(sched);
    if (!keel_ws_sched_wait_idle(sched, 0)) abort();
    workers_stop(&sched->ready, sched->ready.num_workers);
    workers_destroy(&sched->ready, sched->ready.num_workers);
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_ws_sched_stats(keel_ws_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

_Static_assert(sizeof(RuntimePressureVector) == 64 && _Alignof(RuntimePressureVector) == 64, "pressure ABI");
bool keel_ws_sched_pressure(keel_ws_sched_t* ws, RuntimePressureVector* out) {
    if (!ws || !out) return false;
    admission_t* a = &ws->ready.admission;
    keel_os_mutex_lock(&a->gate);
    RuntimePressureVector v = {.active_tasks = a->stats.active_tasks, .overload_rejections = a->overload_rejections,
                               .steals = atomic_load_explicit(&a->steal_count, memory_order_relaxed)};
    for (unsigned i = 1; i < KEEL_ADMISSION_LANES; ++i)
        v.cleanup_in_use += (uint32_t)atomic_load_explicit(&a->slots.lanes[i].inflight, memory_order_relaxed);
    uint64_t running = 0;
    for (size_t i = 0; i < ws->ready.num_workers; ++i) {
        ws_worker_t* worker = &ws->ready.workers[i];
        v.parks += atomic_load_explicit(&worker->idle_wait_count, memory_order_relaxed);
        keel_os_mutex_lock(&worker->obs.gate);
        const uint64_t* counts = worker->obs.phases;
        v.runqueue_depth += counts[KEEL_OBS_WAIT_READY];
        running += counts[KEEL_OBS_WAIT_RUNNING];
        v.io_waiters += counts[KEEL_OBS_WAIT_IO];
        v.channel_waiters += counts[KEEL_OBS_WAIT_CHANNEL];
        keel_os_mutex_unlock(&worker->obs.gate);
    }
    keel_os_mutex_unlock(&a->gate);
    if (v.active_tasks) v.runnable_ppm = (uint32_t)((running + v.runqueue_depth) * 1000000 / v.active_tasks);
    *out = v;
    return true;
}

size_t keel_ws_sched_num_workers(const keel_ws_sched_t* sched) { return sched ? sched->ready.num_workers : 0; }

bool keel_ws_sched_worker_stats(keel_ws_sched_t* sched, size_t index, keel_ws_worker_stats_t* out) {
    if (!sched || !out || index >= sched->ready.num_workers) return false;
    ws_worker_t* worker = &sched->ready.workers[index];
    keel_os_mutex_lock(&sched->ready.admission.gate);
    *out = worker->stats;
    out->dispatch_count = atomic_load_explicit(&worker->dispatch_count, memory_order_relaxed);
    out->idle_wait_count = atomic_load_explicit(&worker->idle_wait_count, memory_order_relaxed);
    out->sleeping = atomic_load_explicit(&worker->sleeping, memory_order_relaxed);
    keel_os_mutex_unlock(&sched->ready.admission.gate);
    return true;
}

keel_local_sched_t* keel_local_sched_create(size_t max_tasks) {
    keel_local_sched_t* sched = calloc(1, sizeof(*sched));
    if (!sched) return NULL;
    if (!ready_sched_init(&sched->ready, max_tasks)) goto fail;
    if (!obs_init(&sched->obs, &sched->ready, 0)) {
        ready_sched_destroy(&sched->ready);
        goto fail;
    }
    sched->ready.local_obs = &sched->obs;
    sched->owner = keel_os_thread_id();
    return sched;
fail:
    free(sched);
    return NULL;
}

keel_local_sched_t* kova_local_create_for_owner(size_t max_tasks) {
    keel_local_sched_t* local = keel_local_sched_create(max_tasks);
    if (local) local->owner_only = true;
    return local;
}

keel_spawn_err_t keel_local_sched_spawn(keel_local_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn(NULL, sched, fn, arg, KEEL_ADMISSION_NORMAL, NULL);
}

void keel_local_sched_run_cleanup(keel_local_sched_t* sched, uint8_t lane, keel_coro_fn_t fn, void* arg) {
    if (lane == KEEL_ADMISSION_NORMAL || ready_sched_spawn(NULL, sched, fn, arg, lane, NULL) != KEEL_SPAWN_OK)
        fn(arg);
}

bool keel_sim_chaos_attach(keel_local_sched_t* manager, keel_sim_chaos_t* chaos) {
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return false;
    ready_sched_t* sched = &manager->ready;
    keel_os_mutex_lock(&sched->admission.gate);
    bool idle = !sched->admission.stats.active_tasks &&
                !atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire);
    if (idle && (!chaos || !chaos->leaked_tasks)) {
        sched->chaos = chaos;
    } else {
        idle = false;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return idle;
}

static ready_task_t* local_take_normal(ready_sched_t* sched) {
    ready_task_t* task = sched->local_budget_turn ? ready_pop(&sched->injection, true) : NULL;
    sched->local_budget_turn = false;
    if (task) return task;
    keel_sim_chaos_t* chaos = sched->chaos;
    /* A periodic FIFO turn bounds starvation even at 100% jitter. */
    bool jitter = chaos && (chaos->dispatches & 15) != 15 &&
                  keel_sim_chaos_chance(chaos, chaos->yield_jitter_ppm);
    task = ready_pop(&sched->injection, !jitter);
    if (task && jitter) keel_sim_chaos_trace(chaos, KEEL_CHAOS_QUEUE_JITTER, task->sim_id, 0);
    return task;
}

static ready_task_t* local_take(ready_sched_t* sched) {
    /* Yielding cleanup can depend on a runnable peer in either normal queue. */
    if (sched->local_cleanup_streak == 8) {
        sched->local_cleanup_streak = 0;
        ready_task_t* task = local_take_normal(sched);
        if (task) return task;
    }
    ready_task_t* task = ready_pop(&sched->cleanup, true);
    if (task) ++sched->local_cleanup_streak;
    else sched->local_cleanup_streak = 0;
    return task ? task : local_take_normal(sched);
}

void kova_local_attach(keel_local_sched_t* manager, void* peer, int32_t (*step)(void*)) {
    manager->ready.local_step = step;
    atomic_store_explicit(&manager->ready.local_peer, peer, memory_order_release);
}

/* The original admission owns this task until dispatch retires it. The
 * carrier has its own TLS and heartbeat and never drives owner-only queues. */
static void run_native_peer(void* arg) {
    ready_task_t* task = arg;
    keel_heartbeat_attach();
    dispatch_task(task->sched, NULL, task);
    keel_heartbeat_detach();
}

bool kova_os_sched_start(keel_os_thread_fn_t fn, void* arg);

static bool start_native_peer(ready_sched_t* sched, ready_task_t* task) {
    bool handed_off = false;
    task->handoff = &handed_off;
    if (!kova_os_sched_start(run_native_peer, task)) {
        task->handoff = NULL;
        ready_push(task->admission_lane ? &sched->cleanup : &sched->injection, task, true);
        publish_work_fast(sched, false);
        return false;
    }
    /* Give a short callback its turn through return, yield or park. Bound
     * the handoff as foreign blocking calls need not reach a runtime park.
     * Once signalled the task itself may already have been recycled. */
    uint64_t until = keel_monotonic_now_ns() + 1000000;
    keel_os_mutex_lock(&sched->admission.gate);
    while (!handed_off && keel_os_cond_wait(&sched->admission.drained, &sched->admission.gate, until)) {}
    if (!handed_off) task->handoff = NULL;
    keel_os_mutex_unlock(&sched->admission.gate);
    return true;
}

/* Local yields serialize native callbacks. On a work-stealing worker a
 * native peer may park waiting for the yielding callback to resume. */
bool kova_sched_help_one(void) {
    static KEEL_THREAD_LOCAL unsigned depth;
    ready_task_t* caller = current_ready_task();
    if (!caller) return false;
    if (!obs_running) {
        keel_os_mutex_lock(&caller->sched->admission.gate);
        finish_handoff_locked(caller);
        keel_os_mutex_unlock(&caller->sched->admission.gate);
        return false;
    }
    // A synchronous park can keep this worker out of the dispatch loop
    // indefinitely. Service snapshot requests even at the nesting limit.
    obs_boundary(obs_running);
    if (depth >= 16) return false;
    ready_sched_t* sched = caller->sched;
    ws_worker_t* worker = sched->local_obs ? NULL : current_worker;
    if (worker) {
        keel_os_mutex_lock(&sched->admission.gate);
        tick_stackless_locked(sched);
        keel_os_mutex_unlock(&sched->admission.gate);
    }
    bool stolen = false;
    bool saturated = atomic_load_explicit(&sched->native_workers, memory_order_relaxed) == sched->num_workers;
    ready_task_t* task = worker ? worker_take(worker, &stolen, saturated) : local_take(sched);
    if (!task) {
        void* peer = atomic_load_explicit(&sched->local_peer, memory_order_acquire);
        return peer && sched->local_step(peer) > 0;
    }
    if ((worker || caller->park_committed) && !((uintptr_t)task & SL_TAG) && !task->owner_only) {
        if (!start_native_peer(sched, task)) return false;
        if (worker) worker_count_dispatch(worker, stolen);
        return true;
    }
    if (worker) worker_count_dispatch(worker, stolen);
    ++depth;
    dispatch_task(sched, obs_running, task);
    --depth;
    return true;
}

// Single-step mode delivers one deadline or dispatches one ready task.
// It never parks to await a future event or an outstanding wake callback.
static int32_t local_drive(keel_local_sched_t* manager, uint64_t deadline_ns, bool single) {
    bool progressed = false;
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return -1;
    ready_sched_t* sched = &manager->ready;
    manager->draining = true;
    keel_heartbeat_attach();
    keel_os_mutex_lock(&sched->admission.gate);
    for (;;) {
        obs_boundary(&manager->obs);
        if (!sched->admission.stats.active_tasks) break;
        uint64_t now = keel_monotonic_now_ns();
        if (deadline_ns && now >= deadline_ns) break;
        ready_task_t* task = local_take(sched);
        if (!task && single) break;
        if (!task) {
            uint64_t next = deadline_ns;
            uint32_t epoch = kova_sched_park_begin(&sched->park);
            task = local_take(sched);
            if (!task) park_locked(sched, epoch, obs_wait_deadline(&manager->obs, next));
            kova_sched_park_end(&sched->park);
        }
        if (task) {
            keel_os_mutex_unlock(&sched->admission.gate);
            dispatch_task(sched, sched->local_obs, task);
            keel_os_mutex_lock(&sched->admission.gate);
            progressed = true;
            if (single) break;
        }
    }
    bool idle = sched->admission.stats.active_tasks == 0;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!single && idle) idle = ready_sched_wait_wakes(sched, deadline_ns);
    manager->draining = false;
    keel_heartbeat_detach();
    return single ? progressed : idle;
}

bool keel_local_sched_wait_idle(keel_local_sched_t* manager, uint64_t deadline_ns) {
    return local_drive(manager, deadline_ns, false) == 1;
}

int32_t kova_local_sched_step(keel_local_sched_t* manager) {
    return local_drive(manager, 0, true);
}

void keel_local_sched_destroy(keel_local_sched_t* sched) {
    if (!sched) return;
    keel_local_sched_begin_drain(sched);
    if (!keel_local_sched_wait_idle(sched, 0)) abort();
    obs_destroy(&sched->obs);
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_local_sched_stats(keel_local_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

_Static_assert(offsetof(keel_os_sched_t, admission) == 0 && offsetof(admission_t, gate) == 0,
               "Kova thread scheduler admission gate");

size_t kova_os_sched_bytes(void) { return sizeof(keel_os_sched_t); }
keel_os_sched_t* kova_os_sched_current(void) { return current_os_mgr; }
void kova_os_sched_set_current(keel_os_sched_t* sched) { current_os_mgr = sched; }
void kova_os_sched_call(keel_coro_fn_t fn, void* arg) { fn(arg); }

bool kova_os_sched_start(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread;
    if (!keel_os_thread_start(&thread, fn, arg)) return false;
    kova_record_task_thread();
    keel_os_thread_detach(thread);
    return true;
}

keel_task_stats_t keel_os_sched_stats(keel_os_sched_t* sched) {
    return sched ? admission_stats(&sched->admission) : (keel_task_stats_t){0};
}

/* R-Spin (KOV-1315-ext): Work-stealing carrier single-writer 128B heartbeat counter update. */
void keel_sched_carrier_hb128_step(keel_carrier_heartbeat_128b_t* slot, uint32_t site_id) {
    if (!slot) return;
    atomic_store_explicit(&slot->last_site_id, site_id, memory_order_relaxed);
    uint64_t t = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
    atomic_store_explicit(&slot->tasks_polled_total, t + 1u, memory_order_relaxed);
}
