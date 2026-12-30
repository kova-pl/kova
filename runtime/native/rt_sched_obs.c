#include "rt_sched_internal.h"

#include <stdlib.h>
#include <string.h>

extern bool kova_obs_active(void);
extern void kova_obs_wait_edge(uint32_t task, uint64_t arg, uint64_t gen, bool waking, uint8_t reason);
extern void kova_obs_lock_edge(uint16_t kind, uint32_t task, uint32_t loc, uintptr_t lock, uint64_t gen);

bool kova_sched_obs_init(keel_sched_obs_worker_t* worker, ready_sched_t* sched, uint32_t id) {
    worker->sched = sched;
    worker->worker_id = id;
    atomic_init(&worker->running_since_mono_ns, 0);
    atomic_init(&worker->last_site_id, 0);
    atomic_init(&worker->in_systemstack, false);
    atomic_init(&worker->ack_epoch, 0);
    atomic_init(&worker->missed_slots, 0);
    atomic_init(&worker->page_ready, false);
    keel_lightlock_init(&worker->gate);
    return true;
}

void kova_sched_obs_destroy(keel_sched_obs_worker_t* worker) {
    obs_slots_t* block = worker->first;
    while (block) {
        obs_slots_t* next = block->next;
        free(block);
        block = next;
    }
    keel_lightlock_destroy(&worker->gate);
}

void kova_sched_obs_register(keel_sched_obs_worker_t* worker, ready_task_t* task) {
    static _Atomic uint64_t next_entity_id = 1;
    keel_lightlock_lock(&worker->gate);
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
                keel_lightlock_unlock(&worker->gate);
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
    keel_lightlock_unlock(&worker->gate);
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
    if (!keel_lightlock_trylock(&worker->gate)) return page;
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
    keel_lightlock_unlock(&worker->gate);
    return page;
}

void kova_sched_obs_boundary(keel_sched_obs_worker_t* worker) {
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
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return false;
    bool keyed = task->sched->obs_wait_key_ready && resource;
    uint64_t id = keyed ? obs_wait_id(task->sched->obs_wait_key, resource) : 0;
    keel_lightlock_lock(&task->obs_owner->gate);
    task->resource_wait = wait_kind;
    task->resource_addr = (uintptr_t)resource;
    task->progress.wait_kind = keyed ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = keyed && !id ? 1 : id; /* Zero denotes no target. */
    task->progress.wait_target_gen = 0;
    keel_lightlock_unlock(&task->obs_owner->gate);
    (void)keel_sched_obs_run_resource_wait_hook_for_test();
    return true;
}

void keel_sched_obs_end_resource_wait(void) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return;
    keel_lightlock_lock(&task->obs_owner->gate);
    obs_clear_wait_target(task);
    keel_lightlock_unlock(&task->obs_owner->gate);
}

static keel_sched_obs_worker_t* current_obs_running(void) {
    return kova_sched_obs_running;
}

void keel_sched_obs_note_wait(uint16_t wait_kind, uint64_t wait_target_id,
                              uint32_t wait_target_gen, uint32_t last_site_id,
                              uint64_t request_tag, const keel_async_frame_hdr_t* frame) {
    ready_task_t* task = kova_sched_current_ready_task();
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
    keel_lightlock_lock(&owner->gate);
    task->request_tag = request_tag;
    task->progress.wait_kind = wait_kind >= KEEL_OBS_WAIT_PARKED ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = wait_target_id;
    task->progress.wait_target_gen = wait_target_gen;
    task->progress.last_site_id = last_site_id;
    task->progress.async_depth = depth;
    memcpy(task->progress.async_sites, sites, sizeof(sites));
    keel_lightlock_unlock(&owner->gate);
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

static bool obs_query(ready_sched_t* sched, uint32_t epoch, uint64_t request_tag) {
    keel_os_mutex_lock(&sched->admission.gate);
    bool advanced = epoch > atomic_load_explicit(&sched->obs_query_epoch, memory_order_relaxed);
    if (advanced) {
        atomic_store_explicit(&sched->obs_request_tag, request_tag, memory_order_relaxed);
        atomic_store_explicit(&sched->obs_query_epoch, epoch, memory_order_release);
        kova_sched_publish_work_fast(sched, true);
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
    if (!page->complete || page->epoch != obs_epoch(worker)) kova_sched_publish_work_fast(worker->sched, true);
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

/* Each task stays on its registration shard across steals. */
void kova_sched_phase_locked(ready_task_t* task, uint8_t phase) {
    --task->obs_owner->phases[task->phase];
    task->phase = phase;
    ++task->obs_owner->phases[phase];
}

static void ready_task_parked(void* owner) {
    ready_task_t* task = owner;
    keel_lightlock_lock(&task->obs_owner->gate);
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
    kova_sched_phase_locked(task, kind == KEEL_OBS_WAIT_IO || kind == KEEL_OBS_WAIT_CHANNEL ? kind : KEEL_OBS_WAIT_PARKED);
    task->progress.since_mono_ns = keel_monotonic_now_ns();
    keel_lightlock_unlock(&task->obs_owner->gate);
    if (kova_obs_active() && task_id > 0 && task_id <= UINT32_MAX) {
        if (obs_kind == KEEL_OBS_WAIT_LOCK && resource_addr) {
            kova_obs_lock_edge(0x1009u, (uint32_t)task_id, 0u, resource_addr, wait_gen);
        }
        kova_obs_wait_edge((uint32_t)task_id, target_id ? target_id : (uint64_t)resource_addr,
                           wait_gen, false, (uint8_t)obs_kind);
    }
}

void kova_sched_blocked(bool blocked, uint64_t waker_id) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return;
    if (blocked) {
        ready_task_parked(task);
        return;
    }
    keel_sched_obs_worker_t* obs = task->obs_owner;
    keel_lightlock_lock(&obs->gate);
    bool was_parked = task->park_committed;
    uint64_t wait_gen = task->obs_wait_gen;
    uint16_t obs_kind = task->resource_wait ? task->resource_wait : (uint16_t)KEEL_OBS_WAIT_PARKED;
    uint64_t task_id = task->task_id;
    task->park_committed = false;
    kova_sched_phase_locked(task, KEEL_OBS_WAIT_RUNNING);
    task->progress.since_mono_ns = keel_monotonic_now_ns();
    obs_clear_wait_target(task);
    task->progress.async_depth = 0;
    memset(task->progress.async_sites, 0, sizeof(task->progress.async_sites));
    keel_lightlock_unlock(&obs->gate);
    if (was_parked && kova_obs_active() && task_id > 0 && task_id <= UINT32_MAX) {
        kova_obs_wait_edge((uint32_t)task_id, waker_id,
                           wait_gen, true, (uint8_t)obs_kind);
    }
}

/* Retry a contended observation registry without committing to an
 * indefinite sleep after a page was drained. */
uint64_t kova_sched_obs_wait_deadline(keel_sched_obs_worker_t* obs, uint64_t deadline) {
    if (!obs_needs_tick(obs)) return deadline;
    uint64_t retry = keel_monotonic_now_ns() + 1000000;
    return !deadline || retry < deadline ? retry : deadline;
}

_Static_assert(sizeof(RuntimePressureVector) == 64 && _Alignof(RuntimePressureVector) == 64, "pressure ABI");
static bool sample_pressure(keel_ws_sched_t* ws, KovaRuntimePressureRawV1* out, KovaPressureMetaV1* meta) {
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
        keel_lightlock_lock(&worker->obs.gate);
        const uint64_t* counts = worker->obs.phases;
        v.runqueue_depth += counts[KEEL_OBS_WAIT_READY];
        running += counts[KEEL_OBS_WAIT_RUNNING];
        v.io_waiters += counts[KEEL_OBS_WAIT_IO];
        v.channel_waiters += counts[KEEL_OBS_WAIT_CHANNEL];
        keel_lightlock_unlock(&worker->obs.gate);
    }
    if (meta) {
        static _Atomic uint64_t generation;
        uint32_t unknown = v.active_tasks ? 0 : KOVA_PRESSURE_RUNNABLE;
        /* The admission gate protects attachment. Stackless tasks share workers
         * and cleanup slots but track activity, waits and rejections separately. */
        if (ws->ready.stackless) {
            unknown |= KOVA_PRESSURE_ACTIVE_TASKS | KOVA_PRESSURE_RUNQUEUE_DEPTH |
                       KOVA_PRESSURE_IO_WAITERS | KOVA_PRESSURE_CHANNEL_WAITERS |
                       KOVA_PRESSURE_OVERLOAD_REJECTIONS | KOVA_PRESSURE_RUNNABLE;
        }
        *meta = (KovaPressureMetaV1){
            .generation = atomic_fetch_add_explicit(&generation, 1, memory_order_relaxed) + 1,
            .timestamp_ns = keel_monotonic_now_ns(),
            .coverage_flags = KOVA_PRESSURE_ALL & ~unknown,
            .unknown_flags = unknown,
        };
    }
    keel_os_mutex_unlock(&a->gate);
    if (v.active_tasks) v.runnable_ppm = (uint32_t)((running + v.runqueue_depth) * 1000000 / v.active_tasks);
    *out = v;
    return true;
}

bool keel_ws_sched_pressure(keel_ws_sched_t* ws, RuntimePressureVector* out) {
    return sample_pressure(ws, out, NULL);
}

bool keel_ws_sched_pressure_v1(keel_ws_sched_t* ws, KovaRuntimePressureRawV1* out, KovaPressureMetaV1* meta) {
    return meta && sample_pressure(ws, out, meta);
}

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
