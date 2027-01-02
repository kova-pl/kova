#include "rt_sched_internal.h"

#include <stdlib.h>
#include <string.h>

extern bool kova_obs_active(void);
#include "obs_runtime_hooks.h"
#if defined(__linux__)
#include "flight_recorder.h"
#endif

enum { CURSOR_WORDS = OBS_CURSOR_CAPACITY / 64 };
_Static_assert(CURSOR_WORDS * 64 == OBS_CURSOR_CAPACITY, "whole cursor words");
typedef struct {
    obs_slot_t cells[OBS_CURSOR_CAPACITY];
    _Atomic uint64_t available[CURSOR_WORDS];
} cursor_storage_t;

static unsigned first_available(uint64_t bits) {
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctzll(bits);
#else
    unsigned n = 0;
    while (!(bits & 1)) { bits >>= 1; ++n; }
    return n;
#endif
}

bool kova_sched_obs_init(keel_sched_obs_worker_t* worker, ready_sched_t* sched, uint32_t id) {
    worker->sched = sched;
    worker->worker_id = id;
    atomic_init(&worker->running_since_mono_ns, 0);
    atomic_init(&worker->last_site_id, 0);
    atomic_init(&worker->in_systemstack, false);
    atomic_init(&worker->ack_epoch, 0);
    atomic_init(&worker->missed_slots, 0);
    atomic_init(&worker->page_ready, false);
    cursor_storage_t* storage = calloc(1, sizeof(*storage));
    if (storage) {
        for (unsigned i = 0; i < CURSOR_WORDS; ++i)
            atomic_init(&storage->available[i], UINT64_MAX);
    }
    worker->cells = storage ? storage->cells : NULL;
    if (!worker->cells) atomic_store(&worker->missed_slots, 1);
    worker->pressure.timestamp_ns = keel_monotonic_now_ns();
    return true;
}

void kova_sched_obs_destroy(keel_sched_obs_worker_t* worker) {
    free(worker->cells);
    worker->cells = NULL;
}

/* One execution owner writes a cell. The admission owner can reuse it only
 * after the previous owner clears occupied. No remote read borrows the task. */
void kova_sched_obs_publish(ready_task_t* task) {
    obs_slot_t* c = task->obs_slot;
    if (!c) return;
    const keel_obs_entity_snap_t* p = &task->progress;
    bool waiting = task->phase >= KEEL_OBS_WAIT_PARKED;
    ++c->version;
    c->entity_id = p->entity_id;
    c->generation = p->generation;
    c->request_tag = task->request_tag;
    c->since_ns = p->since_mono_ns;
    c->worker_id = p->worker_id;
    c->last_site = p->last_site_id;
    c->phase = waiting ? p->wait_kind : task->phase;
    c->target_id = waiting ? p->wait_target_id : 0;
    c->target_generation = waiting ? p->wait_target_gen : 0;
    c->async_depth = waiting ? p->async_depth : 0;
    for (unsigned i = 0; i < 4; ++i) c->async_sites[i] = waiting ? p->async_sites[i] : 0;
    c->occupied = 1;
    ++c->version;
}

void kova_sched_obs_retire(ready_task_t* task) {
    --task->obs_owner->phases[task->phase];
    obs_slot_t* c = task->obs_slot;
    if (!c) return;
    ++c->version;
    c->entity_id = 0;
    ++c->version;
    atomic_store_explicit(&c->occupied, 0, memory_order_release);
    task->obs_slot = NULL;
    if (c->generation != UINT32_MAX) {
        cursor_storage_t* storage = (cursor_storage_t*)task->obs_owner->cells;
        size_t i = (size_t)(c - storage->cells);
        atomic_fetch_or_explicit(&storage->available[i / 64], UINT64_C(1) << (i % 64),
                                 memory_order_release);
    }
}

void kova_sched_obs_register(keel_sched_obs_worker_t* worker, ready_task_t* task) {
    static _Atomic uint64_t next_entity_id = 1;
    task->obs_owner = worker;
    task->obs_slot = NULL;
    task->phase = KEEL_OBS_WAIT_READY;
    ++worker->phases[KEEL_OBS_WAIT_READY];
    // Admission is serialized. Remote retirees only set bits, so a selected
    // bit stays available and fetch_and preserves concurrent returns.
    cursor_storage_t* storage = (cursor_storage_t*)worker->cells;
    for (unsigned word = 0; storage && word < CURSOR_WORDS; ++word) {
        uint64_t bits = atomic_load_explicit(&storage->available[word], memory_order_relaxed);
        if (!bits) continue;
        unsigned bit = first_available(bits);
        atomic_fetch_and_explicit(&storage->available[word], ~(UINT64_C(1) << bit),
                                  memory_order_acquire);
        size_t i = word * 64 + bit;
        obs_slot_t* c = &worker->cells[i];
        task->obs_slot = c;
        if (!c->generation) c->id = atomic_fetch_add(&next_entity_id, 1);
        c->lifetime = ++worker->births;
        task->progress = (keel_obs_entity_snap_t){
            .entity_id = c->id, .generation = c->generation + 1,
            .since_mono_ns = keel_monotonic_now_ns(), .wait_kind = KEEL_OBS_WAIT_PARKED,
            .entity_kind = KEEL_OBS_ENTITY_TASK, .worker_id = worker->worker_id,
        };
        kova_sched_obs_publish(task);
        if (worker->slots <= i) worker->slots = i + 1;
        return;
    }
    atomic_fetch_add(&worker->missed_slots, 1);
}

bool kova_sched_obs_read_cell(keel_sched_obs_worker_t* worker, size_t index, uint64_t cutoff,
                               uint64_t tag, keel_obs_entity_snap_t* out) {
    if (!worker->cells || index >= OBS_CURSOR_CAPACITY) return false;
    obs_slot_t* c = &worker->cells[index];
    uint64_t v = c->version;
    if (!(v & 1)) {
        if (!c->occupied || c->lifetime > cutoff || (tag && tag != c->request_tag)) return false;
        keel_obs_entity_snap_t snap = {
            .entity_id=c->entity_id, .generation=c->generation, .entity_kind=KEEL_OBS_ENTITY_TASK,
            .worker_id=c->worker_id, .since_mono_ns=c->since_ns, .last_site_id=c->last_site,
            .wait_kind=c->phase, .wait_target_id=c->target_id, .wait_target_gen=c->target_generation,
            .async_depth=c->async_depth,
        };
        for (unsigned i = 0; i < 4; ++i) snap.async_sites[i] = c->async_sites[i];
        if (v == c->version && snap.entity_id) {
            *out = snap;
            return true;
        }
    }
    atomic_fetch_add(&worker->skipped_busy_cells, 1);
    return false;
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
    if (epoch != worker->scan_epoch) {
        worker->scan_epoch = epoch;
        worker->scan_request_tag = atomic_load_explicit(&worker->sched->obs_request_tag, memory_order_relaxed);
        worker->scan_pos = 0;
        worker->scan_end = worker->slots;
        worker->scan_birth = worker->query_birth;
    }
    if (max_slots > KEEL_OBS_CURSOR_SLOTS) max_slots = KEEL_OBS_CURSOR_SLOTS;
    page.epoch = epoch;
    while (worker->scan_pos < worker->scan_end &&
           page.slots_scanned < max_slots && page.count < out_cap) {
        size_t index = worker->scan_pos++;
        ++page.slots_scanned;
        keel_obs_entity_snap_t snap;
        if (!kova_sched_obs_read_cell(worker, index, worker->scan_birth, worker->scan_request_tag, &snap)) continue;
        snap.epoch = epoch;
        out[page.count++] = snap;
    }
    page.complete = worker->scan_complete = worker->scan_pos == worker->scan_end;
    return page;
}

/* Admission and migration can update a registration shard concurrently.
 * Keep these gauges atomic, separate from physical-worker activity. */
static void publish_pressure(keel_sched_obs_worker_t* w) {
    if (w->sched->local_obs || !w->sched->workers) return;
    ws_worker_t* worker = &w->sched->workers[w->worker_id];
    obs_pressure_shard_t* p = &w->pressure;
    uint64_t now = keel_monotonic_now_ns();
    uint64_t dispatches = atomic_load_explicit(&worker->dispatch_count, memory_order_relaxed);
    if (now - p->timestamp_ns < 1000000 && dispatches - p->dispatches < 256) return;
    uint64_t v = p->generation;
    if ((v & 1) || !atomic_compare_exchange_strong(&p->generation, &v, v + 1)) return;
    p->timestamp_ns = now;
    p->dispatches = dispatches;
    p->parks = worker->idle_wait_count;
    p->ready = w->phases[KEEL_OBS_WAIT_READY];
    p->running = w->phases[KEEL_OBS_WAIT_RUNNING];
    p->parked = w->phases[KEEL_OBS_WAIT_PARKED];
    p->io_waiters = w->phases[KEEL_OBS_WAIT_IO];
    p->channel_waiters = w->phases[KEEL_OBS_WAIT_CHANNEL];
    p->generation = v + 2;
}

void kova_sched_obs_boundary(keel_sched_obs_worker_t* worker) {
    publish_pressure(worker);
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
    summary.missed_slots = worker->missed_slots + worker->skipped_busy_cells;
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
    task->resource_wait = wait_kind;
    task->resource_addr = (uintptr_t)resource;
    task->progress.wait_kind = keyed ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = keyed && !id ? 1 : id; /* Zero denotes no target. */
    task->progress.wait_target_gen = 0;
    kova_sched_obs_publish(task);
    (void)keel_sched_obs_run_resource_wait_hook_for_test();
    return true;
}

void keel_sched_obs_end_resource_wait(void) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return;
    obs_clear_wait_target(task);
    kova_sched_obs_publish(task);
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
    task->request_tag = request_tag;
    task->progress.wait_kind = wait_kind >= KEEL_OBS_WAIT_PARKED ? wait_kind : KEEL_OBS_WAIT_PARKED;
    task->progress.wait_target_id = wait_target_id;
    task->progress.wait_target_gen = wait_target_gen;
    task->progress.last_site_id = last_site_id;
    task->progress.async_depth = depth;
    memcpy(task->progress.async_sites, sites, sizeof(sites));
    kova_sched_obs_publish(task);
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
        if (sched->local_obs) sched->local_obs->query_birth = sched->local_obs->births;
        else for (size_t i = 0; i < sched->num_workers; ++i) {
            keel_sched_obs_worker_t* w = &sched->workers[i].obs;
            w->query_birth = w->births;
        }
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
        for (unsigned pages = 0; pages < OBS_CURSOR_CAPACITY / KEEL_OBS_CURSOR_SLOTS && !complete;) {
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
    kova_sched_obs_publish(task);
#if defined(__linux__)
    if (obs_kind == KEEL_OBS_WAIT_LOCK && resource_addr && keel_obs_flight_lock_tracking())
        keel_obs_flight_comutex((const void*)resource_addr, task_id, KEEL_FLIGHT_MUTEX_PARK);
#endif
    if (kova_obs_active() && task_id) {
        if (obs_kind == KEEL_OBS_WAIT_LOCK && resource_addr) {
            obs_mutex(resource_addr, task_id, 0, 0, 1, wait_gen);
        }
        obs_runtime_event(0x1003, task_id, 0, target_id, wait_gen, obs_kind);
    }
}

void kova_sched_blocked(bool blocked, uint64_t waker_id) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return;
    if (blocked) {
        ready_task_parked(task);
        return;
    }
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
    kova_sched_obs_publish(task);
    if (was_parked && kova_obs_active() && task_id) {
        obs_runtime_event(0x1004, task_id, 0, waker_id, wait_gen, obs_kind);
    }
}

/* Retry a contended observation registry without committing to an
 * indefinite sleep after a page was drained. */
uint64_t kova_sched_obs_wait_deadline(keel_sched_obs_worker_t* obs, uint64_t deadline) {
    if (!obs->sched->local_obs && obs->sched->workers)
        deadline = kova_sl_worker_idle(&obs->sched->workers[obs->worker_id], deadline);
    if (!obs_needs_tick(obs)) return deadline;
    uint64_t retry = keel_monotonic_now_ns() + 1000000;
    return !deadline || retry < deadline ? retry : deadline;
}

_Static_assert(sizeof(RuntimePressureVector) == 64 && _Alignof(RuntimePressureVector) == 64, "pressure ABI");
static bool sample_pressure(keel_ws_sched_t* ws, KovaRuntimePressureRawV1* out, KovaPressureMetaV1* meta) {
    if (!ws || !out) return false;
    admission_t* a = &ws->ready.admission;
    const uint64_t now = keel_monotonic_now_ns();
    bool incomplete = false;
    uint64_t parked = 0;
    RuntimePressureVector v = {.active_tasks = a->active_mirror, .overload_rejections = a->overload_rejections,
                               .steals = atomic_load_explicit(&a->steal_count, memory_order_relaxed)};
    for (unsigned i = 1; i < KEEL_ADMISSION_LANES; ++i)
        v.cleanup_in_use += (uint32_t)atomic_load_explicit(&a->slots.lanes[i].inflight, memory_order_relaxed);
    uint64_t running = 0;
    for (size_t i = 0; i < ws->ready.num_workers; ++i) {
        ws_worker_t* worker = &ws->ready.workers[i];
        obs_pressure_shard_t* p = &worker->obs.pressure;
        uint64_t g = p->generation;
        uint64_t stamp = p->timestamp_ns, parks = p->parks;
        uint64_t ready = p->ready, executing = p->running, asleep = p->parked;
        uint64_t io = p->io_waiters, channels = p->channel_waiters;
        if ((g & 1) || g != p->generation || stamp > now || now - stamp > 20000000) {
            incomplete = true;
            if (meta) continue;
        }
        v.parks += parks;
        if (meta) {
            v.runqueue_depth += ready;
            running += executing;
            parked += asleep;
            v.io_waiters += io;
            v.channel_waiters += channels;
            continue;
        }
        // The synchronous V1 ABI has no coverage mask. Live gauges cover admissions between dispatch publications (in
        // particular while a worker is pinned inside a long-running task).
        const _Atomic uint64_t* counts = worker->obs.phases;
        v.runqueue_depth += counts[KEEL_OBS_WAIT_READY];
        running += counts[KEEL_OBS_WAIT_RUNNING];
        v.io_waiters += counts[KEEL_OBS_WAIT_IO];
        v.channel_waiters += counts[KEEL_OBS_WAIT_CHANNEL];
    }
    bool compatible = v.active_tasks && v.active_tasks == a->active_mirror &&
                      running + v.runqueue_depth + v.io_waiters + v.channel_waiters <= v.active_tasks;
    if (meta) {
        if (running + parked + v.runqueue_depth + v.io_waiters + v.channel_waiters != v.active_tasks)
            incomplete = true;
        static _Atomic uint64_t generation;
        uint32_t unknown = compatible ? 0 : KOVA_PRESSURE_RUNNABLE;
        if (incomplete) unknown |= KOVA_PRESSURE_RUNQUEUE_DEPTH | KOVA_PRESSURE_IO_WAITERS |
            KOVA_PRESSURE_CHANNEL_WAITERS | KOVA_PRESSURE_RUNNABLE | (1u << 2);
        /* The admission gate protects attachment. Stackless tasks share workers
         * and cleanup slots but track activity, waits and rejections separately. */
        if (atomic_load_explicit(&ws->ready.sl_attached, memory_order_acquire)) {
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
    if (compatible && (!meta || !(meta->unknown_flags & KOVA_PRESSURE_RUNNABLE))) v.runnable_ppm = (uint32_t)((running + v.runqueue_depth) * 1000000 / v.active_tasks);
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
