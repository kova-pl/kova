#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif defined(__linux__) && !defined(_DEFAULT_SOURCE)
#define _DEFAULT_SOURCE
#endif
/* The runtime headers declare C11 atomics and alignment as part of the ABI.
 * Keep their definitions intact and check the test code in C99 mode. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "../../runtime/native/rt_mem_internal.h"
#include "kova/runtime/rt_alloc.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_sim.h"
#include "kova/runtime/rt_test.h"
#include "kova/runtime/rt_types.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
/* The test expressions also exercise runtime operations in Release builds. */
#undef NDEBUG
#include <assert.h>
#if defined(__APPLE__)
#include <mach/mach.h>
#endif
#if !defined(_WIN32)
#include <limits.h>
#include <pthread.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
int64_t keel_rt_wall_timespec_to_ns(struct timespec ts);
#endif
void keel_tls_register(void* cell, void (*destroy)(void*));
void* keel_arena_create(int64_t capacity);
void keel_arena_destroy(void* arena);
void* keel_arena_alloc(void* arena, int64_t size);
int64_t keel_arena_used(void* arena);
int64_t keel_arena_live(void* arena);
const char* keel_str_concat(const char* a, const char* b);
const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end);
#define ARRAY_COUNT(items) (sizeof(items) / sizeof((items)[0]))

static void test_runtime_core_native_layout(void) {
    /* Native records accessed by the Kova core are caller-owned C structs. */
    assert(sizeof(keel_budget_ledger_t) == 32);
    assert(offsetof(keel_budget_ledger_t, direct_used) == 16);
    assert(sizeof(keel_domain_t) == 504 && offsetof(keel_domain_t, shutdown_hooks) == 80);
    assert(offsetof(keel_domain_t, capability_ceiling) == 464 && offsetof(keel_domain_t, budget_ledger) == 472);
    assert(sizeof(keel_task_scope_t) == 80 && offsetof(keel_task_scope_t, budget_ledger) == 48);
    assert(offsetof(keel_cleanup_node_t, armed) == 28);
    assert(offsetof(keel_scoped_slot_t, dispose) == 48 && sizeof(keel_cap_scope_t) == 72);
    assert(sizeof(keel_fatal_packet_t) == 416 && offsetof(keel_fatal_packet_t, pcs) == 344);
    assert(offsetof(keel_fatal_packet_t, holding_shared_lock) == 408);
    assert(sizeof(keel_timer_entry_t) == 40 && offsetof(keel_manual_clock_t, timer_count) == 2568);
    assert(sizeof(keel_test_domain_t) == 3168 && offsetof(keel_test_domain_t, domain) == 2632);
    assert(offsetof(keel_test_domain_t, prev_domain) == 3160);
    assert(sizeof(keel_alloc_track_entry_t) == 72 && offsetof(keel_alloc_track_entry_t, create_site_pcs) == 40);
    assert(sizeof(keel_alloc_track_summary_t) == 32);
    assert(sizeof(keel_sim_node_t) == 48 && sizeof(keel_sim_event_t) == 72);
    assert(offsetof(keel_sim_universe_t, nodes) == 32 && offsetof(keel_sim_universe_t, events) == 1064);
    assert(offsetof(keel_sim_universe_t, trace_hash) == 20544 && sizeof(keel_sim_universe_t) == 20560);
    assert(sizeof(keel_sim_file_t) == 131122 && offsetof(keel_sim_storage_t, file_count) == 2097952);
    assert(sizeof(keel_sim_decision_t) == 40 && offsetof(keel_sim_decision_log_t, decisions) == 16);
    assert(sizeof(keel_sim_decision_log_t) == 10256 && sizeof(keel_sim_replay_outcome_t) == 24);
    assert(sizeof(keel_sim_shrink_result_t) == 10296);
    assert(sizeof(keel_ephemeral_probe_hit_t) == 144);
}

static size_t checked_out_chunks(void) { return keel_global_chunk_pool_stats().checked_out; }

static keel_os_thread_t start_thread(keel_os_thread_fn_t fn, void* arg) { keel_os_thread_t thread; assert(keel_os_thread_start(&thread, fn, arg)); return thread; }
static void join_threads(const keel_os_thread_t* threads, size_t count) { for (size_t i = 0; i < count; ++i) keel_os_thread_join(threads[i]); }
typedef struct { keel_os_mutex_t mutex; keel_os_cond_t changed; unsigned participants, pending, phase; } ArenaTestBarrier;
static void barrier_init(ArenaTestBarrier* barrier, unsigned participants) {
    assert(keel_os_mutex_init(&barrier->mutex)); assert(keel_os_cond_init(&barrier->changed));
    barrier->participants = participants; barrier->pending = participants; barrier->phase = 0;
}
static void barrier_wait(ArenaTestBarrier* barrier) {
    keel_os_mutex_lock(&barrier->mutex); const unsigned phase = barrier->phase;
    if (--barrier->pending == 0) {
        barrier->pending = barrier->participants; ++barrier->phase; keel_os_cond_broadcast(&barrier->changed);
    } else {
        while (barrier->phase == phase) { keel_os_cond_wait(&barrier->changed, &barrier->mutex, 0); }
    }
    keel_os_mutex_unlock(&barrier->mutex);
}
static void barrier_destroy(ArenaTestBarrier* barrier) { keel_os_cond_destroy(&barrier->changed); keel_os_mutex_destroy(&barrier->mutex); }
typedef struct { keel_os_mutex_t mutex; keel_os_cond_t changed; bool available; } TestSignal;
static void signal_init(TestSignal* signal) { assert(keel_os_mutex_init(&signal->mutex)); assert(keel_os_cond_init(&signal->changed)); signal->available = false; }
static void signal_release(TestSignal* signal) {
    keel_os_mutex_lock(&signal->mutex);
    signal->available = true;
    keel_os_cond_signal(&signal->changed);
    keel_os_mutex_unlock(&signal->mutex);
}
/* A zero timeout waits indefinitely. */
static bool signal_acquire(TestSignal* signal, uint64_t timeout_ns) {
    const uint64_t deadline = timeout_ns ? keel_monotonic_now_ns() + timeout_ns : 0; keel_os_mutex_lock(&signal->mutex);
    while (!signal->available && keel_os_cond_wait(&signal->changed, &signal->mutex, deadline)) {
    }
    const bool available = signal->available; signal->available = false; keel_os_mutex_unlock(&signal->mutex);
    return available;
}
static void signal_destroy(TestSignal* signal) { keel_os_cond_destroy(&signal->changed); keel_os_mutex_destroy(&signal->mutex); }
typedef struct { keel_task_scope_t* scope; atomic_uint ready, accepted; } BudgetRace;
static void charge_last_byte(void* arg) {
    BudgetRace* race = arg; atomic_fetch_add(&race->ready, 1);
    while (atomic_load(&race->ready) < 4) keel_wait_spin_yield();
    if (keel_task_budget_charge(race->scope, 1)) atomic_fetch_add(&race->accepted, 1);
}

static void test_atomic_budget(void) {
    keel_domain_t domain; keel_domain_boot(&domain, 1, 1, 42); keel_task_scope_t shared_scope;
    keel_task_scope_init(&shared_scope, &domain, 0, 0, 1); BudgetRace race = {.scope = &shared_scope}; keel_os_thread_t workers[4];
    for (size_t i = 0; i < ARRAY_COUNT(workers); ++i) workers[i] = start_thread(charge_last_byte, &race);
    join_threads(workers, ARRAY_COUNT(workers)); assert(atomic_load(&race.accepted) == 1 && keel_domain_budget_used(&domain) == 1 && shared_scope.budget_used == 1);
    assert(!keel_task_budget_charge(&shared_scope, INT64_MAX)); assert(keel_task_budget_release(&shared_scope, 1) && keel_domain_budget_used(&domain) == 0);
    assert(!keel_task_budget_release(&shared_scope, 1)); keel_domain_shutdown(&domain); assert(!keel_task_budget_charge(&shared_scope, 1));
}

static void test_budget_ledger_rolls_back_ancestors(void) {
    keel_budget_ledger_t root, branch, first, second;
    keel_budget_ledger_init(&root, NULL, 10);
    keel_budget_ledger_init(&branch, &root, INT64_MAX);
    keel_budget_ledger_init(&first, &branch, 9);
    keel_budget_ledger_init(&second, &branch, 9);

    assert(keel_budget_ledger_try_charge(&first, 7));
    assert(!keel_budget_ledger_try_charge(&second, 4));
    assert(keel_budget_ledger_used(&second) == 0);
    assert(keel_budget_ledger_used(&branch) == 7 && keel_budget_ledger_used(&root) == 7);
    assert(keel_budget_ledger_remaining(&first) == 2 && keel_budget_ledger_remaining(&second) == 3);
    assert(!keel_budget_ledger_release(&branch, 1) && !keel_budget_ledger_release(&second, 1));
    assert(keel_budget_ledger_try_charge(&second, 3) && keel_budget_ledger_remaining(&branch) == 0);
    assert(keel_budget_ledger_release(&first, 7) && keel_budget_ledger_release(&second, 3));
    assert(keel_budget_ledger_used(&branch) == 0 && keel_budget_ledger_used(&root) == 0);

    keel_budget_ledger_init(&root, NULL, INT64_MAX);
    assert(keel_budget_ledger_try_charge(&root, INT64_MAX));
    assert(!keel_budget_ledger_try_charge(&root, 1));
    assert(keel_budget_ledger_release(&root, INT64_MAX));
    assert(keel_budget_ledger_remaining(&root) == INT64_MAX);
}
typedef struct { keel_task_scope_t* scope; atomic_uint *start, *ready; } FullScopeWorker;
static void charge_full_scope(void* arg) {
    FullScopeWorker* worker = arg; atomic_fetch_add(worker->ready, 1);
    while (!atomic_load(worker->start)) keel_wait_spin_yield();
    for (unsigned trial = 0; trial < 20000; ++trial) assert(!keel_task_budget_charge(worker->scope, 1));
}

static void test_exhausted_scopes_leave_domain_capacity(void) {
    keel_domain_t domain; keel_domain_boot(&domain, 1, 5, 42); keel_task_scope_t full[4];
    keel_os_thread_t workers[ARRAY_COUNT(full)]; FullScopeWorker args[ARRAY_COUNT(full)]; atomic_uint start = 0, ready = 0;
    for (size_t i = 0; i < ARRAY_COUNT(full); ++i) {
        keel_task_scope_init(&full[i], &domain, 0, 0, 1); assert(keel_task_budget_charge(&full[i], 1)); args[i] = (FullScopeWorker){&full[i], &start, &ready}; workers[i] = start_thread(charge_full_scope, &args[i]);
    }
    keel_task_scope_t eligible; keel_task_scope_init(&eligible, &domain, 0, 0, 1);
    while (atomic_load(&ready) < ARRAY_COUNT(workers)) keel_wait_spin_yield();
    atomic_store(&start, 1);
    for (unsigned trial = 0; trial < 20000; ++trial) assert(keel_task_budget_charge(&eligible, 1) && keel_task_budget_release(&eligible, 1));
    join_threads(workers, ARRAY_COUNT(workers));
    for (size_t i = 0; i < ARRAY_COUNT(full); ++i) assert(keel_task_budget_release(&full[i], 1));
    assert(keel_domain_budget_used(&domain) == 0); keel_domain_shutdown(&domain);
}
typedef struct { int values[6]; size_t count; } ShutdownPhases;
static void record_shutdown_phase(keel_domain_t* domain, keel_shutdown_phase_t phase, void* arg) {
    ShutdownPhases* observed = arg; assert(!keel_domain_accepts_tasks(domain)); assert(keel_domain_budget_used(domain) == 20);
    assert(observed->count < ARRAY_COUNT(observed->values)); observed->values[observed->count++] = phase; keel_domain_shutdown(domain);
}

static void test_domain_shutdown(void) {
    keel_domain_t domain; keel_domain_boot(&domain, 9, 20, 42); keel_task_scope_t scope; keel_task_scope_init(&scope, &domain, 0, 0, 0);
    assert(keel_task_budget_charge(&scope, 20)); ShutdownPhases observed = {0}; const keel_shutdown_phase_t phases[] = {5, 3, 1, 4, 2, 2}; const int expected[] = {1, 2, 2, 3, 4, 5};
    for (size_t i = 0; i < ARRAY_COUNT(phases); ++i) assert(keel_domain_on_shutdown(&domain, phases[i], record_shutdown_phase, &observed));
    keel_domain_shutdown(&domain); keel_domain_shutdown(&domain);
    assert(observed.count == ARRAY_COUNT(expected) && memcmp(observed.values, expected, sizeof(expected)) == 0 && domain.shutdown_count == 5 && keel_domain_budget_used(&domain) == 0);
    assert(!keel_domain_on_shutdown(&domain, KEEL_SHUTDOWN_FLUSH_TRACE, record_shutdown_phase, &observed));
}
typedef struct { keel_allocator_t allocator; atomic_uint running; } AuditWorkers;
static void allocate_and_free(void* arg) {
    AuditWorkers* workers = arg; keel_allocator_t allocator = workers->allocator;
    for (unsigned i = 0; i < 2000; ++i) { keel_alloc_err_t err; void* ptr = allocator.alloc(allocator.ctx, (keel_layout_t){32, 8}, &err); assert(ptr); allocator.free(allocator.ctx, ptr, 32, 8); }
    atomic_fetch_sub(&workers->running, 1);
}

static void test_concurrent_allocator_audit(void) {
    keel_test_domain_t domain; keel_test_domain_init(&domain, 42); keel_os_thread_t workers[4]; AuditWorkers args = {.allocator = keel_test_domain_allocator(&domain), .running = ARRAY_COUNT(workers)};
    for (size_t i = 0; i < ARRAY_COUNT(workers); ++i) workers[i] = start_thread(allocate_and_free, &args);
    while (atomic_load(&args.running)) {
        char message[512] = {0};
        if (!keel_test_domain_audit(&domain, message, sizeof(message))) {
            const char* counts = strstr(message, "live_allocations="); size_t allocations = 0, bytes = 0;
            assert(counts && sscanf(counts, "live_allocations=%zu allocated_bytes=%zu", &allocations, &bytes) == 2 && bytes == allocations * 32);
        }
    }
    join_threads(workers, ARRAY_COUNT(workers)); assert(keel_test_domain_audit(&domain, NULL, 0));
}
typedef struct { TestSignal waiting, returned; } FatalEmission;
static void wait_for_fatal_emission(void* arg) {
    FatalEmission* emission = arg; assert(!keel_rt_record_fatal_packet("RuntimeTrap", "second", 1, 0)); keel_rt_mark_fatal_emitted();
    signal_release(&emission->waiting); assert(keel_rt_wait_fatal_emitted()); signal_release(&emission->returned);
}

static void test_fatal_emission(void) {
    keel_rt_reset_fatal_packet_for_test(); assert(keel_rt_record_fatal_packet("RuntimeTrap", "first", 1, 0)); assert(!keel_rt_wait_fatal_emitted());
    FatalEmission emission; signal_init(&emission.waiting); signal_init(&emission.returned); keel_os_thread_t competing = start_thread(wait_for_fatal_emission, &emission);
    assert(signal_acquire(&emission.waiting, UINT64_C(2000000000)) && !signal_acquire(&emission.returned, UINT64_C(20000000))); keel_rt_mark_fatal_emitted();
    assert(signal_acquire(&emission.returned, UINT64_C(2000000000))); keel_os_thread_join(competing); assert(strcmp(keel_rt_get_fatal_packet()->message, "first") == 0);
    keel_rt_reset_fatal_packet_for_test(); signal_destroy(&emission.returned); signal_destroy(&emission.waiting);
}
typedef struct { atomic_uint* winner; unsigned id; } FatalWriter;
static void write_fatal_packet(void* arg) {
    FatalWriter* writer = arg; char message[] = "allocation failed";
    if (keel_rt_record_fatal_packet("OOM", message, 56, writer->id)) assert(atomic_exchange(writer->winner, writer->id) == 0);
    message[0] = 'X';
}

static void test_fatal_packet(void) {
    keel_rt_reset_fatal_packet_for_test();
    assert(!keel_rt_get_fatal_packet()); atomic_uint winner = 0; keel_os_thread_t workers[4]; FatalWriter args[ARRAY_COUNT(workers)];
    for (unsigned i = 0; i < ARRAY_COUNT(workers); ++i) { args[i] = (FatalWriter){&winner, i + 1}; workers[i] = start_thread(write_fatal_packet, &args[i]); }
    join_threads(workers, ARRAY_COUNT(workers)); const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet(); const unsigned winner_id = atomic_load(&winner);
    assert(packet && strcmp(packet->kind, "OOM") == 0 && strcmp(packet->message, "allocation failed") == 0 && packet->domain_id == 56 &&
           packet->task_id == winner_id && winner_id != 0 && packet->thread_id != 0 && packet->timestamp_ns != 0);
    assert(!keel_rt_record_fatal_packet("other", "later trap", 0, 0)); keel_rt_reset_fatal_packet_for_test();
}
typedef struct {
    keel_chunk_pool_t pool; keel_domain_t domain; atomic_uint ready, accepted, next_id;
    keel_task_scope_t scopes[8]; keel_os_mutex_t gate; void* live_chunks[8];
} ChunkRace;
static void race_chunks_and_budget(void* arg) {
    ChunkRace* race = arg; const unsigned id = atomic_fetch_add(&race->next_id, 1); const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(10000000000); atomic_fetch_add(&race->ready, 1);
    while (atomic_load(&race->ready) < 8) { assert(keel_monotonic_now_ns() < deadline); keel_wait_spin_yield(); }
    keel_task_scope_t* scope = &race->scopes[id]; keel_task_scope_init(scope, &race->domain, 0, 0, 1);
    if (keel_task_budget_charge(scope, 1)) atomic_fetch_add(&race->accepted, 1);
    for (unsigned i = 0; i < 512; ++i) {
        unsigned char* raw = keel_chunk_pool_acquire_64k(&race->pool); assert(raw && (uintptr_t)raw % KEEL_CHUNK_SIZE == 0); keel_os_mutex_lock(&race->gate);
        for (size_t slot = 0; slot < ARRAY_COUNT(race->live_chunks); ++slot) assert(race->live_chunks[slot] != raw);
        race->live_chunks[id] = raw; keel_os_mutex_unlock(&race->gate); raw[KEEL_CHUNK_SIZE - 1] = (unsigned char)id;
        if (i % 128 == 0) { keel_chunk_pool_freeze_64k(&race->pool, raw); assert(keel_chunk_pool_is_frozen(&race->pool, raw)); }
        keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, sizeof(unsigned));
        assert(keel_chunk_validate(ref) && keel_borrow_write_begin(ref.ptr)); *(unsigned*)ref.ptr = id; keel_borrow_write_end(ref.ptr);
        keel_chunk_mgr_dispose(arena); assert(!keel_chunk_validate(ref)); assert(raw[KEEL_CHUNK_SIZE - 1] == id); keel_os_mutex_lock(&race->gate);
        race->live_chunks[id] = NULL; keel_os_mutex_unlock(&race->gate); keel_chunk_pool_release_64k(&race->pool, raw, false); keel_coro_yield();
    }
}

static void test_chunk_and_budget_race(void) {
    ChunkRace race = {0}; assert(keel_os_mutex_init(&race.gate)); keel_chunk_pool_init(&race.pool); keel_domain_boot(&race.domain, 44, 1024, 1);
    keel_task_scope_t primed; keel_task_scope_init(&primed, &race.domain, 0, 0, 0); assert(keel_task_budget_charge(&primed, 1023));
    keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats(); keel_ws_sched_t* scheduler = keel_ws_sched_create(4, 8); assert(scheduler && keel_ws_sched_num_workers(scheduler) == 4);
    for (unsigned i = 0; i < 4; ++i) assert(keel_ws_sched_spawn(scheduler, race_chunks_and_budget, &race) == KEEL_SPAWN_OK);
    keel_os_thread_t threads[4];
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) threads[i] = start_thread(race_chunks_and_budget, &race);
    join_threads(threads, ARRAY_COUNT(threads)); assert(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 10000000000));
    keel_task_stats_t tasks = keel_ws_sched_stats(scheduler);
    keel_chunk_pool_stats_t chunks = keel_chunk_pool_stats(&race.pool); assert(atomic_load(&race.accepted) == 1 && keel_domain_budget_used(&race.domain) == 1024);
    for (size_t i = 0; i < ARRAY_COUNT(race.scopes); ++i) { keel_task_scope_t* scope = &race.scopes[i]; if (scope->budget_used) assert(keel_task_budget_release(scope, 1)); }
    assert(keel_task_budget_release(&primed, 1023) && keel_domain_budget_used(&race.domain) == 0);
    assert(tasks.spawned_total == 4 && tasks.completed_total == 4 && tasks.active_tasks == 0); bool no_live_chunks = true;
    for (size_t i = 0; i < ARRAY_COUNT(race.live_chunks); ++i) no_live_chunks = no_live_chunks && !race.live_chunks[i];
    assert(no_live_chunks && chunks.checked_out == 0 && chunks.frozen_chunks == 32 && chunks.total_reused > 0 && checked_out_chunks() == baseline.checked_out);
    keel_ws_sched_destroy(scheduler); keel_chunk_pool_destroy(&race.pool); keel_domain_shutdown(&race.domain); keel_os_mutex_destroy(&race.gate);
}

static void test_chunk_watermark_and_freeze(void) {
    keel_chunk_pool_t pool; keel_chunk_pool_init(&pool); void* chunks[KEEL_CHUNK_POOL_CAP + 4] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(chunks); ++i) { void* chunk = keel_chunk_pool_acquire_64k(&pool); assert(chunk); chunks[i] = chunk; }
    for (size_t i = 0; i < ARRAY_COUNT(chunks); ++i) keel_chunk_pool_release_64k(&pool, chunks[i], false);
    keel_chunk_pool_stats_t stats = keel_chunk_pool_stats(&pool); assert(stats.cached_chunks == KEEL_CHUNK_POOL_CAP && stats.checked_out == 0);
#if defined(__APPLE__)
    assert(stats.lazy_reclaims == KEEL_CHUNK_POOL_CAP - KEEL_CHUNK_POOL_RECLAIM_WATERMARK);
#endif
    for (size_t i = 0; i < ARRAY_COUNT(chunks); ++i) {
        void* chunk = keel_chunk_pool_acquire_64k(&pool); assert(chunk); chunks[i] = chunk;
        keel_chunk_pool_freeze_64k(&pool, chunk); keel_chunk_pool_release_64k(&pool, chunk, true);
    }
    for (size_t i = 0; i < ARRAY_COUNT(chunks); ++i) assert(keel_chunk_pool_is_frozen(&pool, chunks[i]));
    void* another = keel_chunk_pool_acquire_64k(&pool); assert(another && !keel_chunk_pool_is_frozen(&pool, another)); keel_chunk_pool_release_64k(&pool, another, false);
    keel_chunk_pool_destroy(&pool); stats = keel_chunk_pool_stats(&pool); assert(stats.cached_chunks == 0 && stats.checked_out == 0 && stats.frozen_chunks == 0);
    keel_chunk_pool_init(&pool); uint8_t* outstanding = keel_chunk_pool_acquire_64k(&pool); assert(outstanding); keel_chunk_pool_destroy(&pool);
    outstanding[0] = 0xa1; keel_chunk_pool_freeze_64k(&pool, outstanding); assert(!keel_chunk_pool_acquire_64k(&pool) && !keel_chunk_pool_is_frozen(&pool, outstanding) && keel_chunk_pool_stats(&pool).checked_out == 1);
    keel_chunk_pool_release_64k(&pool, outstanding, true); assert(keel_chunk_pool_stats(&pool).checked_out == 0); const uint64_t baseline = checked_out_chunks();
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, 64); assert(keel_borrow_read_begin(ref.ptr));
    keel_chunk_mgr_dispose(arena); assert(!keel_chunk_validate(ref) && !keel_borrow_read_begin(ref.ptr) && checked_out_chunks() == baseline + 1); keel_borrow_read_end(ref.ptr);
    assert(checked_out_chunks() == baseline); keel_chunk_mgr_t* arenas[KEEL_CHUNK_POOL_CAP + 4] = {0}; keel_managed_ref_t retired[ARRAY_COUNT(arenas)] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) { arenas[i] = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); retired[i] = keel_chunk_mgr_alloc(arenas[i], 64); assert(keel_chunk_validate(retired[i])); }
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) keel_chunk_mgr_dispose(arenas[i]);
    for (size_t i = 0; i < ARRAY_COUNT(retired); ++i) assert(!keel_chunk_validate(retired[i]));
    assert(checked_out_chunks() == baseline);
}

static void test_chunk_pool_idle_reclaim(void) {
    keel_chunk_pool_reclaim_idle(); const keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats(); keel_chunk_mgr_t* arenas[12] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) { keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); assert(arena && keel_chunk_mgr_alloc(arena, 64).ptr); arenas[i] = arena; }
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) keel_chunk_mgr_dispose(arenas[i]);
    assert(keel_chunk_pool_cached_count() >= ARRAY_COUNT(arenas)); keel_chunk_pool_reclaim_idle(); assert(keel_chunk_pool_cached_count() == 0); assert(checked_out_chunks() == baseline.checked_out);
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, sizeof(int)); assert(arena && ref.ptr && keel_chunk_validate(ref));
    keel_chunk_mgr_dispose(arena); keel_chunk_pool_reclaim_idle(); assert(keel_chunk_pool_cached_count() == 0 && checked_out_chunks() == baseline.checked_out);
}

#if defined(_WIN32)
static void WINAPI cache_chunk_on_fiber(void* caller) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    assert(arena);
    keel_chunk_mgr_dispose(arena);
    SwitchToFiber(caller);
}

static void test_other_fiber_exit_preserves_cache(void) {
    void* caller = ConvertThreadToFiber(NULL);
    assert(caller);
    keel_chunk_pool_reclaim_idle();
    const size_t baseline = keel_chunk_pool_cached_count();
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    assert(arena);
    keel_chunk_mgr_dispose(arena);

    void* fiber = CreateFiber(0, cache_chunk_on_fiber, caller);
    assert(fiber);
    SwitchToFiber(fiber);
    DeleteFiber(fiber);
    assert(keel_chunk_pool_cached_count() == baseline + 1);
    keel_chunk_pool_reclaim_idle();
    assert(keel_chunk_pool_cached_count() == baseline);
    assert(ConvertFiberToThread());
}
#endif

#if defined(__APPLE__)
static mach_vm_size_t resident_bytes(void) {
    mach_task_basic_info_data_t info = {0}; mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT; assert(task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)(&info), &count) == KERN_SUCCESS);
    return info.resident_size;
}
#elif defined(__linux__)
static uint64_t resident_bytes(void) {
    FILE* statm = fopen("/proc/self/statm", "r"); assert(statm); unsigned long long total = 0, resident = 0;
    const int fields = fscanf(statm, "%llu %llu", &total, &resident); fclose(statm); const long page_size = sysconf(_SC_PAGESIZE); assert(fields == 2 && page_size > 0);
    return resident * (uint64_t)page_size;
}
#endif
static void test_private_arena_reuse(void) {
    keel_chunk_mgr_t* first = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); const keel_managed_ref_t old = keel_chunk_mgr_alloc(first, sizeof(int)); assert(old.ptr);
    keel_chunk_hdr_t* header = keel_chunk_from_ptr(old.ptr); keel_chunk_mgr_destroy(first); assert(!keel_chunk_mgr_alloc(first, 1).ptr && keel_chunk_mgr_stats(first).live_objects == 0 && !keel_chunk_validate(old));
    keel_chunk_mgr_dispose(first); const keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats();
#if defined(__APPLE__)
    const mach_vm_size_t warmed_rss = resident_bytes();
#endif
    for (int cycle = 0; cycle < 100000; ++cycle) {
        keel_chunk_mgr_t* arena = keel_arena_create(KEEL_CHUNK_SIZE); keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, sizeof(int));
        assert(arena == first && ref.ptr == old.ptr && ref.generation != old.generation && (uintptr_t)ref.ptr % 64 == 0);
        assert(header->active_borrows == 0 && !header->destroyed); *(int*)ref.ptr = cycle; keel_arena_destroy(arena);
    }
    const keel_chunk_pool_stats_t after = keel_global_chunk_pool_stats();
    assert(after.total_allocated == baseline.total_allocated && after.total_reused == baseline.total_reused + 100000 && after.checked_out == baseline.checked_out && after.cached_chunks == baseline.cached_chunks);
#if defined(__APPLE__)
    assert(resident_bytes() <= warmed_rss + 2 * 1024 * 1024);
#endif
}

static void test_private_arena_promotion(void) {
    for (int first_use = 0; first_use < 3; ++first_use) {
        const size_t baseline = checked_out_chunks(); keel_chunk_mgr_t* arena = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE); keel_managed_ref_t first = keel_chunk_mgr_alloc(arena, 60 * 1024);
        keel_managed_ref_t second = keel_chunk_mgr_alloc(arena, 60 * 1024); assert(first.ptr && second.ptr); keel_chunk_hdr_t* first_hdr = keel_chunk_from_ptr(first.ptr);
        keel_chunk_hdr_t* second_hdr = keel_chunk_from_ptr(second.ptr); assert(first_hdr != second_hdr); *(int*)second.ptr = 42;
        if (first_use == 0) assert(keel_chunk_validate(second));
        if (first_use == 1) assert(keel_borrow_read_begin(second.ptr));
        if (first_use == 2) assert(keel_borrow_write_begin_ref(second));
        if (first_use == 0) assert(keel_borrow_read_begin_ref(second));
        assert(!keel_borrow_write_begin(second.ptr) && keel_chunk_mgr_stats(arena).active_borrows == 1); keel_chunk_mgr_dispose(arena);
        assert(!keel_chunk_validate(first) && !keel_chunk_validate(second) && !keel_borrow_read_begin_ref(second) && checked_out_chunks() == baseline + 1 && *(int*)second.ptr == 42);
        if (first_use == 2)
            keel_borrow_write_end(second.ptr);
        else
            keel_borrow_read_end(second.ptr);
        assert(checked_out_chunks() == baseline);
    }
}
static void check_os_root_arena(void* warm_cache) {
    if (warm_cache) {
        // Initialize the cache slot before the root-arena slot.
        keel_chunk_mgr_t* arena = keel_chunk_mgr_create(2 * KEEL_CHUNK_SIZE); assert(arena && keel_chunk_mgr_alloc(arena, 60 * 1024).ptr && keel_chunk_mgr_alloc(arena, 60 * 1024).ptr); keel_chunk_mgr_dispose(arena);
    }
    keel_chunk_mgr_t* root = keel_mem_current(); assert(root && (!warm_cache || keel_chunk_mgr_alloc(root, 64).ptr));
}

static void test_thread_exit_with_cached_and_live_arenas(void) {
    const uint64_t baseline = checked_out_chunks(); bool warm_cache = true;
    keel_os_thread_t worker = start_thread(check_os_root_arena, &warm_cache); keel_os_thread_join(worker); assert(checked_out_chunks() == baseline);
}
enum { arena_thread_count = 8, chunks_per_thread = 3, arena_cache_cycles = 4000 };
typedef struct { ArenaTestBarrier* warm; unsigned id; keel_chunk_hdr_t* chunks[chunks_per_thread]; } ArenaCacheWorker;
static void churn_private_arenas(void* arg) {
    ArenaCacheWorker* worker = arg; const unsigned id = worker->id;
    for (unsigned cycle = 0; cycle < arena_cache_cycles; ++cycle) {
        keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(chunks_per_thread * KEEL_CHUNK_SIZE); unsigned* payloads[chunks_per_thread];
        for (unsigned i = 0; i < chunks_per_thread; ++i) {
            keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 60 * 1024); assert(ref.ptr); keel_chunk_hdr_t* header = keel_chunk_from_ptr(ref.ptr);
            if (!cycle)
                worker->chunks[i] = header;
            else { keel_chunk_hdr_t* const* owned = worker->chunks; assert(header == owned[0] || header == owned[1] || header == owned[2]); }
            payloads[i] = ref.ptr; *payloads[i] = (id << 24) | (cycle << 8) | i;
        }
        for (unsigned i = 0; i < chunks_per_thread; ++i) assert(*payloads[i] == ((id << 24) | (cycle << 8) | i));
        keel_chunk_mgr_dispose(mgr);
        if (cycle == 0 || cycle == arena_cache_cycles - 1) { barrier_wait(worker->warm); barrier_wait(worker->warm); }
    }
}

static void test_private_arena_thread_caches(void) {
    ArenaCacheWorker workers[arena_thread_count] = {0}; keel_os_thread_t threads[arena_thread_count]; ArenaTestBarrier warm;
    barrier_init(&warm, arena_thread_count + 1); const keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats();
    for (unsigned id = 0; id < arena_thread_count; ++id) { workers[id].warm = &warm; workers[id].id = id; threads[id] = start_thread(churn_private_arenas, &workers[id]); }
    barrier_wait(&warm); keel_chunk_hdr_t* unique[arena_thread_count * chunks_per_thread]; size_t unique_count = 0;
    for (size_t id = 0; id < ARRAY_COUNT(workers); ++id) {
        for (size_t i = 0; i < chunks_per_thread; ++i) {
            keel_chunk_hdr_t* chunk = workers[id].chunks[i];
            for (size_t seen = 0; seen < unique_count; ++seen) assert(unique[seen] != chunk);
            unique[unique_count++] = chunk;
        }
    }
    const keel_chunk_pool_stats_t warmed = keel_global_chunk_pool_stats(); assert(warmed.checked_out == baseline.checked_out && warmed.cached_chunks >= unique_count);
    barrier_wait(&warm); barrier_wait(&warm); const keel_chunk_pool_stats_t stable = keel_global_chunk_pool_stats();
    assert(stable.total_allocated == warmed.total_allocated && stable.total_reused == warmed.total_reused + arena_thread_count * chunks_per_thread * (arena_cache_cycles - 1));
    barrier_wait(&warm); join_threads(threads, ARRAY_COUNT(threads)); const keel_chunk_pool_stats_t after = keel_global_chunk_pool_stats();
    assert(after.checked_out == baseline.checked_out && after.cached_chunks <= baseline.cached_chunks && after.total_reused == stable.total_reused); barrier_destroy(&warm);
}
enum { arena_sharing_rounds = 1000, shared_allocations = 48 };
typedef struct { ArenaTestBarrier phase; keel_chunk_mgr_t* arena; keel_managed_ref_t seed; keel_managed_ref_t foreign[shared_allocations]; } ArenaSharing;
static void share_foreign_arena(void* arg) {
    ArenaSharing* sharing = arg;
    for (unsigned round = 0; round < arena_sharing_rounds; ++round) {
        barrier_wait(&sharing->phase);
        for (size_t i = 0; i < ARRAY_COUNT(sharing->foreign); ++i) {
            keel_managed_ref_t ref = keel_chunk_mgr_alloc(sharing->arena, sizeof(unsigned)); assert(ref.ptr); *(unsigned*)ref.ptr = round + 1; sharing->foreign[i] = ref;
        }
        assert(keel_chunk_validate(sharing->seed)); barrier_wait(&sharing->phase);
        barrier_wait(&sharing->phase); keel_chunk_mgr_destroy(sharing->arena); barrier_wait(&sharing->phase);
    }
}
static void destroy_foreign_arena(void* arena) { keel_chunk_mgr_destroy(arena); }
static void test_cross_thread_arena_sharing(void) {
    ArenaSharing sharing = {0}; barrier_init(&sharing.phase, 2); keel_managed_ref_t local[shared_allocations] = {0}; keel_os_thread_t other = start_thread(share_foreign_arena, &sharing);
    for (unsigned round = 0; round < arena_sharing_rounds; ++round) {
        keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); sharing.arena = arena;
        sharing.seed = keel_chunk_mgr_alloc(arena, sizeof(unsigned)); assert(sharing.seed.ptr); barrier_wait(&sharing.phase);
        for (size_t i = 0; i < ARRAY_COUNT(local); ++i) { local[i] = keel_chunk_mgr_alloc(arena, sizeof(unsigned)); assert(local[i].ptr); *(unsigned*)local[i].ptr = 0; }
        barrier_wait(&sharing.phase);
        for (unsigned i = 0; i < shared_allocations; ++i) {
            assert(keel_chunk_validate(local[i]) && keel_chunk_validate(sharing.foreign[i]) && *(unsigned*)local[i].ptr == 0 &&
                   *(unsigned*)sharing.foreign[i].ptr == round + 1);
        }
        assert(keel_chunk_mgr_stats(arena).live_objects == 2 * shared_allocations + 1); barrier_wait(&sharing.phase); keel_chunk_mgr_destroy(arena);
        barrier_wait(&sharing.phase); assert(!keel_chunk_validate(sharing.seed) && !keel_chunk_mgr_alloc(arena, 1).ptr); keel_chunk_mgr_dispose(arena);
    }
    keel_os_thread_join(other); keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_managed_ref_t seed = keel_chunk_mgr_alloc(arena, 1);
    keel_os_thread_t destroyer = start_thread(destroy_foreign_arena, arena); keel_os_thread_join(destroyer);
    assert(seed.ptr && !keel_chunk_validate(seed) && !keel_chunk_mgr_alloc(arena, 1).ptr); keel_chunk_mgr_dispose(arena); barrier_destroy(&sharing.phase);
}
enum { retirement_rounds = 10000 };
typedef struct { ArenaTestBarrier phase; keel_managed_ref_t ref; } RetirementRace;
static void borrow_from_retiring_arena(void* arg) {
    RetirementRace* race = arg;
    for (int round = 0; round < retirement_rounds; ++round) {
        barrier_wait(&race->phase); bool borrowed = keel_borrow_read_begin_ref(race->ref); barrier_wait(&race->phase); assert(!keel_chunk_validate(race->ref) && !keel_borrow_write_begin_ref(race->ref));
        if (borrowed) { assert(*(const int*)race->ref.ptr == round); keel_borrow_read_end(race->ref.ptr); }
        barrier_wait(&race->phase);
    }
}

static void test_private_retirement_race(void) {
    RetirementRace race = {0}; barrier_init(&race.phase, 2); keel_os_thread_t borrower = start_thread(borrow_from_retiring_arena, &race);
    for (int round = 0; round < retirement_rounds; ++round) {
        keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); race.ref = keel_chunk_mgr_alloc(arena, sizeof(int)); assert(race.ref.ptr);
        *(int*)race.ref.ptr = round; barrier_wait(&race.phase); keel_chunk_mgr_dispose(arena); keel_chunk_mgr_t* replacement = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        keel_managed_ref_t fresh = keel_chunk_mgr_alloc(replacement, sizeof(int)); assert(fresh.ptr); *(int*)fresh.ptr = -1;
        barrier_wait(&race.phase); barrier_wait(&race.phase); keel_chunk_mgr_dispose(replacement);
    }
    keel_os_thread_join(borrower); barrier_destroy(&race.phase);
}

static void test_scoped_strings(void) {
    const keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats(); assert(!keel_mem_has_scoped_arena());
    char* heap = keel_rt_alloc_cstr(8); assert(heap && !keel_rt_alloc_cstr(SIZE_MAX)); free(heap);
#if defined(__APPLE__)
    mach_vm_size_t warmed_rss = 0;
#endif
    uint64_t warmed_chunks = 0;
    for (int iteration = 0; iteration < 20000; ++iteration) {
        keel_chunk_mgr_t* arena = keel_arena_create(400 * 1024); keel_mem_push(arena); assert(keel_mem_has_scoped_arena());
        const char* joined = keel_str_concat("scoped", " string"); assert(strcmp(joined, "scoped string") == 0 && keel_chunk_validate((keel_managed_ref_t){(char*)joined, arena->generation}));
        for (int i = 0; i < 3; ++i) { keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, 60 * 1024); assert(keel_chunk_validate(ref) && ref.generation == arena->generation); memset(ref.ptr, i, 60 * 1024); }
        keel_managed_ref_t direct = keel_chunk_mgr_alloc(arena, 96 * 1024); assert(keel_chunk_validate(direct)); memset(direct.ptr, 'x', 96 * 1024);
        assert(!keel_rt_alloc_cstr(256 * 1024) && keel_chunk_mgr_stats(arena).live_objects == 5); const bool hold_borrow = iteration == 0;
        if (hold_borrow) { assert(keel_borrow_read_begin_ref(direct) && keel_chunk_mgr_stats(arena).active_borrows == 1); }
        keel_mem_pop(); keel_arena_destroy(arena); assert(!keel_chunk_validate(direct) && !keel_mem_has_scoped_arena());
        if (hold_borrow) { assert(((const char*)direct.ptr)[96 * 1024 - 1] == 'x' && checked_out_chunks() == baseline.checked_out + 1); keel_borrow_read_end(direct.ptr); }
        keel_chunk_pool_stats_t after = keel_global_chunk_pool_stats(); assert(after.checked_out == baseline.checked_out);
        if (iteration == 999) {
            warmed_chunks = after.total_allocated;
#if defined(__APPLE__)
            warmed_rss = resident_bytes();
#endif
        }
        if (iteration >= 1000) assert(after.total_allocated == warmed_chunks);
    }
#if defined(__APPLE__)
    assert(resident_bytes() <= warmed_rss + 4 * 1024 * 1024);
#endif
}
static void coroutine_scope_churn_task(void* arg) {
    (void)arg;
    for (int iteration = 0; iteration < 50000; ++iteration) {
        keel_chunk_mgr_t* outer = keel_arena_create(400 * 1024); keel_chunk_mgr_t* inner = keel_arena_create(200 * 1024); keel_mem_push(outer); assert(keel_mem_has_scoped_arena() && keel_mem_scoped_arena() == outer);
        const char* outer_text = keel_str_concat("outer", " text"); assert(keel_chunk_validate((keel_managed_ref_t){(char*)outer_text, outer->generation})); keel_mem_push(inner);
        const char* inner_text = keel_str_concat("inner", " text"); assert(keel_mem_scoped_arena() == inner && keel_chunk_validate((keel_managed_ref_t){(char*)inner_text, inner->generation}));
        keel_evidence_binding_t binding;
        keel_ctx_evidence_t entry = {(uint64_t)(iteration % 7) + 1, inner_text};
        keel_evidence_ctx_push(&binding.frame, &binding.cleanup, &entry);
        assert(keel_evidence_manager_get(entry.type_id) == inner_text);
        keel_evidence_ctx_pop(&binding.frame, &binding.cleanup);
        assert(keel_evidence_manager_get(entry.type_id) == NULL); keel_mem_pop(); assert(keel_mem_scoped_arena() == outer);
        keel_mem_pop(); assert(!keel_mem_has_scoped_arena()); keel_arena_destroy(inner); keel_arena_destroy(outer);
    }
    // Exercise nested memory scopes after repeated frame reuse.
    keel_chunk_mgr_t* arenas[12] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) { keel_chunk_mgr_t* arena = keel_arena_create(KEEL_CHUNK_SIZE); keel_mem_push(arena); arenas[i] = arena; }
    assert(keel_mem_scoped_arena() == arenas[ARRAY_COUNT(arenas) - 1]);
    for (size_t i = ARRAY_COUNT(arenas); i > 0; --i) { assert(keel_mem_scoped_arena() == arenas[i - 1]); keel_mem_pop(); }
    assert(!keel_mem_has_scoped_arena());
    for (size_t i = 0; i < ARRAY_COUNT(arenas); ++i) keel_arena_destroy(arenas[i]);
}

static void test_coroutine_scoped_arena_churn(void) {
    const keel_chunk_pool_stats_t baseline = keel_global_chunk_pool_stats(); keel_local_sched_t* scheduler = keel_local_sched_create(0); assert(scheduler);
    assert(keel_local_sched_spawn(scheduler, coroutine_scope_churn_task, NULL) == KEEL_SPAWN_OK); assert(keel_local_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 30000000000));
    keel_task_stats_t stats = keel_local_sched_stats(scheduler); assert(stats.spawned_total == 1 && stats.completed_total == 1 && stats.active_tasks == 0);
    keel_local_sched_destroy(scheduler); assert(checked_out_chunks() == baseline.checked_out);
}

static void test_scoped_string_scalar_helpers(void) {
    keel_chunk_mgr_t* arena = keel_arena_create(KEEL_CHUNK_SIZE); keel_mem_push(arena); const char* slice = keel_str_slice_cstr("abcdef", 1, 4);
    assert(strcmp(slice, "bcd") == 0 && keel_chunk_validate((keel_managed_ref_t){(char*)slice, arena->generation}));
    assert(keel_str_byte_at_known("abcdef", 6, 2) == 'c' && keel_str_byte_at_known("abcdef", 6, 6) == -1 && keel_str_byte_at_known("abcdef", -1, 0) == -1);
    int64_t buffer = keel_buf_new(); assert(buffer != 0); keel_buf_push_str(buffer, "taken"); const char* taken = keel_buf_take_str(buffer);
    assert(strcmp(taken, "taken") == 0 && taken != keel_buf_as_str(buffer) && keel_chunk_validate((keel_managed_ref_t){(char*)taken, arena->generation})); const uint64_t generation = arena->generation;
    keel_buf_free(buffer); keel_mem_pop(); keel_arena_destroy(arena); assert(!keel_chunk_validate((keel_managed_ref_t){(char*)slice, generation}) && !keel_chunk_validate((keel_managed_ref_t){(char*)taken, generation}));
    const int64_t wall = keel_wall_now_ns(); assert(wall > 1700000000000000000LL);
}

static void test_scoped_byte_alignment(void) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_mem_push(arena); char* first = keel_rt_alloc_cstr(5);
    char* second = keel_rt_alloc_cstr(6); keel_managed_ref_t object = keel_chunk_mgr_alloc(arena, 5); char* last = keel_rt_alloc_cstr(7);
    assert(first && second && object.ptr && last && (uintptr_t)first % 16 == 0 && second == first + 16 && (uintptr_t)object.ptr % 64 == 0 && last == (char*)object.ptr + 64);
    strcpy(first, "first"); strcpy(second, "second"); strcpy(last, "last"); assert(keel_chunk_validate((keel_managed_ref_t){second, object.generation}) && keel_borrow_write_begin_ref(object));
    memset(object.ptr, 0xab, 5); keel_borrow_write_end(object.ptr); assert(strcmp(first, "first") == 0 && strcmp(second, "second") == 0 && strcmp(last, "last") == 0);
    keel_mem_pop(); keel_chunk_mgr_dispose(arena); assert(!keel_chunk_validate((keel_managed_ref_t){second, object.generation}));
}

static void test_scoped_string_buffers(void) {
    const uint64_t baseline = checked_out_chunks(); char payload[2049]; memset(payload, 'x', sizeof(payload) - 1); payload[sizeof(payload) - 1] = '\0';
    int64_t heap = keel_buf_new(); assert(heap && strcmp(keel_buf_as_str(heap), "") == 0); keel_buf_push_i64(heap, 0); keel_buf_push_byte(heap, ':');
    keel_buf_push_i64(heap, INT64_MAX); assert(strcmp(keel_buf_as_str(heap), "0:9223372036854775807") == 0); keel_buf_reset(heap); keel_buf_push_str(heap, "heap");
    keel_chunk_mgr_t* outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_chunk_mgr_t* inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); keel_mem_push(outer); int64_t scoped = keel_buf_new();
    const char* initial = keel_buf_as_str(scoped); assert(scoped && initial[0] == '\0' && keel_chunk_from_ptr(initial) == outer->chunk && keel_chunk_from_ptr((void*)(uintptr_t)scoped) == outer->chunk);
    keel_buf_push_str(scoped, "prefix"); keel_buf_push_byte(scoped, ':'); keel_buf_push_i64(scoped, INT64_MIN); keel_mem_push(inner);
    keel_chunk_mgr_stats_t inner_before = keel_chunk_mgr_stats(inner); keel_chunk_mgr_stats_t outer_before = keel_chunk_mgr_stats(outer); keel_buf_push_str(scoped, payload);
    keel_buf_push_str(heap, payload); keel_buf_push_str(heap, keel_buf_as_str(heap)); const char* expanded = keel_buf_as_str(scoped);
    const char* heap_text = keel_buf_as_str(heap); char expected_scoped[sizeof("prefix:-9223372036854775808") + sizeof(payload) - 1];
    char expected_heap[2 * (sizeof("heap") + sizeof(payload) - 2) + 1]; (void)snprintf(expected_scoped, sizeof(expected_scoped), "prefix:-9223372036854775808%s", payload);
    (void)snprintf(expected_heap, sizeof(expected_heap), "heap%sheap%s", payload, payload); assert(expanded != initial && strcmp(expanded, expected_scoped) == 0 && strcmp(heap_text, expected_heap) == 0);
    assert(keel_chunk_mgr_stats(inner).used_bytes == inner_before.used_bytes && keel_chunk_mgr_stats(outer).used_bytes > outer_before.used_bytes &&
           keel_chunk_validate((keel_managed_ref_t){(char*)expanded, outer->generation}) && !keel_chunk_validate((keel_managed_ref_t){(char*)heap_text, inner->generation}));
    keel_buf_free(heap); keel_mem_pop(); keel_chunk_mgr_dispose(inner); keel_buf_reset(scoped); assert(expanded[0] == '\0');
    keel_buf_push_str(scoped, "reused"); keel_chunk_mgr_stats_t before_free = keel_chunk_mgr_stats(outer); keel_buf_free(scoped);
    assert(strcmp(expanded, "reused") == 0 && keel_chunk_mgr_stats(outer).used_bytes == before_free.used_bytes); uint64_t generation = outer->generation;
    keel_mem_pop(); keel_chunk_mgr_dispose(outer); assert(!keel_chunk_validate((keel_managed_ref_t){(char*)expanded, generation}) && checked_out_chunks() == baseline);
}
static const uint64_t context_slot = 8;
static const uint64_t worker_timeout_ns = UINT64_C(10000000000);
static bool same_thread(keel_os_thread_id_t a, keel_os_thread_id_t b) {
#if defined(_WIN32)
    return a == b;
#else
    return pthread_equal(a, b) != 0;
#endif
}
typedef struct { TestSignal entered, leave; keel_os_thread_id_t id; } BlockedWorker;
static void blocked_worker_init(BlockedWorker* worker) { signal_init(&worker->entered); signal_init(&worker->leave); }
static void blocked_worker_destroy(BlockedWorker* worker) { signal_destroy(&worker->leave); signal_destroy(&worker->entered); }
static void block_worker(void* arg) {
    BlockedWorker* worker = arg; assert(!keel_evidence_manager_get(context_slot)); worker->id = keel_os_thread_id();
    signal_release(&worker->entered); assert(signal_acquire(&worker->leave, worker_timeout_ns));
}
typedef struct {
    keel_ws_sched_t* scheduler;
    keel_local_sched_t* local;
    BlockedWorker peer;
    TestSignal finished;
    keel_os_thread_id_t from, to;
    bool nested;
} ContextDispatch;

static void nested_context(void* arg) {
    ContextDispatch* test = arg;
    assert(same_thread(test->from, keel_os_thread_id()));
    assert(!keel_evidence_manager_get(context_slot) && !keel_mem_has_scoped_arena());
    test->nested = true;
}

static void dispatch_context(void* arg) {
    ContextDispatch* test = arg; keel_context_frame_t* original_frame = keel_current_frame(); keel_chunk_mgr_t* outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    keel_chunk_mgr_t* inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); assert(outer && inner && !original_frame->mem_mgr && !keel_evidence_manager_get(context_slot)); int first = 1, second = 2;
    keel_evidence_binding_t first_scope, second_scope;
    keel_ctx_evidence_t first_entry = {context_slot, &first}, second_entry = {context_slot, &second};
    keel_mem_push(outer);
    keel_evidence_ctx_push(&first_scope.frame, &first_scope.cleanup, &first_entry);
    keel_mem_push(inner);
    keel_evidence_ctx_push(&second_scope.frame, &second_scope.cleanup, &second_entry);
    test->from = keel_os_thread_id();
    if (test->local) {
        assert(keel_local_sched_spawn(test->local, nested_context, test) == KEEL_SPAWN_OK);
        keel_coro_yield();
        assert(test->nested);
    } else {
        assert(keel_ws_sched_spawn(test->scheduler, block_worker, &test->peer) == KEEL_SPAWN_OK);
        keel_coro_yield();
        assert(signal_acquire(&test->peer.entered, worker_timeout_ns));
        assert(!same_thread(test->from, test->peer.id));
    }
    test->to = keel_os_thread_id(); assert(same_thread(test->from, test->to) && keel_mem_current() == inner && keel_current_frame()->mem_mgr == inner && keel_evidence_manager_get(context_slot) == &second); keel_evidence_ctx_pop(&second_scope.frame, &second_scope.cleanup);
    keel_mem_pop(); assert(keel_mem_current() == outer && keel_evidence_manager_get(context_slot) == &first); keel_mem_pop(); keel_evidence_ctx_pop(&first_scope.frame, &first_scope.cleanup);
    assert(keel_current_frame() == original_frame && !keel_mem_has_scoped_arena() && !keel_evidence_manager_get(context_slot)); keel_chunk_mgr_dispose(inner); keel_chunk_mgr_dispose(outer);
    if (!test->local) signal_release(&test->finished);
}
typedef struct { keel_chunk_mgr_t* arena; int* allocation; } InheritedArena;
static void allocate_in_inherited_arena(void* arg) {
    InheritedArena* state = arg; assert(keel_mem_current() == state->arena); keel_managed_ref_t ref = keel_chunk_mgr_alloc(keel_mem_current(), sizeof(int));
    assert(ref.ptr); state->allocation = ref.ptr; *state->allocation = 42;
}

static void test_os_task_inherited_arena(void) {
    InheritedArena test = {keel_chunk_mgr_create(KEEL_CHUNK_SIZE), NULL}; keel_os_sched_t* scheduler = keel_os_sched_create(1); assert(test.arena && scheduler);
    keel_mem_push(test.arena); assert(keel_os_sched_spawn(scheduler, allocate_in_inherited_arena, &test) == KEEL_SPAWN_OK); keel_mem_pop();
    keel_os_sched_destroy(scheduler); assert(keel_chunk_mgr_stats(test.arena).live_objects == 1 && *test.allocation == 42); keel_chunk_mgr_dispose(test.arena);
}
static void check_virtual_root_arena(void* arg) {
    (void)arg; void* root = keel_mem_current(); assert(root);
    keel_coro_yield(); assert(keel_mem_current() == root);
}

static void test_nested_callback_context(void) {
    uint64_t baseline = checked_out_chunks();
    int value = 1;
    keel_evidence_binding_t scope;
    keel_ctx_evidence_t entry = {context_slot, &value};
    keel_evidence_ctx_push(&scope.frame, &scope.cleanup, &entry);
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    keel_mem_push(arena); keel_ws_sched_t* scheduler = keel_ws_sched_create(2, 4); assert(scheduler && arena && keel_mem_current() == arena && keel_evidence_manager_get(context_slot) == &value);
    // Local yield runs the sibling inline with its own context.
    ContextDispatch local = {.local = keel_local_sched_create(4)};
    assert(local.local && keel_local_sched_spawn(local.local, dispatch_context, &local) == KEEL_SPAWN_OK);
    assert(keel_local_sched_wait_idle(local.local, keel_monotonic_now_ns() + worker_timeout_ns));
    keel_local_sched_destroy(local.local);

    // With both workers occupied, the native peer must run independently
    // so the caller can restore its scopes before the peer is released.
    ContextDispatch dispatch = {.scheduler = scheduler};
    blocked_worker_init(&dispatch.peer);
    signal_init(&dispatch.finished);
    BlockedWorker other_worker;
    blocked_worker_init(&other_worker);
    assert(keel_ws_sched_spawn(scheduler, block_worker, &other_worker) == KEEL_SPAWN_OK);
    assert(signal_acquire(&other_worker.entered, worker_timeout_ns));
    assert(keel_ws_sched_spawn(scheduler, dispatch_context, &dispatch) == KEEL_SPAWN_OK);
    assert(signal_acquire(&dispatch.finished, worker_timeout_ns));
    signal_release(&dispatch.peer.leave);
    assert(!same_thread(dispatch.peer.id, other_worker.id));
    assert(!same_thread(dispatch.to, other_worker.id));
    signal_release(&other_worker.leave);
    keel_ws_sched_destroy(scheduler);
    assert(keel_mem_current() == arena && keel_evidence_manager_get(context_slot) == &value);
    keel_mem_pop();
    keel_evidence_ctx_pop(&scope.frame, &scope.cleanup); keel_chunk_mgr_dispose(arena); keel_os_thread_t raw_thread = start_thread(check_os_root_arena, NULL); keel_os_thread_join(raw_thread);
    assert(checked_out_chunks() == baseline); scheduler = keel_ws_sched_create(2, 4); assert(scheduler && keel_ws_sched_spawn(scheduler, check_virtual_root_arena, NULL) == KEEL_SPAWN_OK);
    keel_ws_sched_destroy(scheduler); assert(checked_out_chunks() == baseline + 1); keel_rt_domain_shutdown(); assert(checked_out_chunks() == baseline);
    signal_destroy(&dispatch.finished); blocked_worker_destroy(&dispatch.peer); blocked_worker_destroy(&other_worker);
}
static const uint8_t shared_utf8[] = "\xcf\x80shared\xf0\x9f\x99\x82" "Keel memory across CPU cores\xe6\xbc\xa2\xe5\xad\x97";
typedef struct { keel_str_t owned; atomic_uint* start; } SharedStringWorker;
static void clone_and_slice_string(void* arg) {
    SharedStringWorker* worker = arg; keel_str_t owned = worker->owned; const size_t len = sizeof(shared_utf8) - 1;
    while (!atomic_load_explicit(worker->start, memory_order_acquire)) keel_wait_spin_yield();
    for (unsigned i = 0; i < 20000; ++i) {
        keel_str_t clone = keel_str_retain(owned); bool sliced = false; keel_str_t large_slice = keel_str_slice(clone, 2, len - 6, &sliced);
        assert(sliced && keel_str_len(large_slice) == len - 8 && keel_str_data(&large_slice) == keel_str_data(&owned) + 2); keel_str_release(clone); keel_str_t short_slice = keel_str_slice(owned, 0, 2, &sliced);
        assert(sliced && keel_str_len(short_slice) == 2 && memcmp(keel_str_data(&short_slice), shared_utf8, 2) == 0 && memcmp(keel_str_data(&large_slice), shared_utf8 + 2, len - 8) == 0);
        keel_str_release(large_slice); keel_str_release(short_slice);
    }
    keel_str_release(owned);
}

static void test_shared_root_string(void) {
    const size_t len = sizeof(shared_utf8) - 1; bool ok = false; keel_str_t shared = keel_str_from_utf8(shared_utf8, len, &ok);
    assert(ok && keel_str_len(shared) == len); keel_os_thread_t workers[4]; SharedStringWorker args[ARRAY_COUNT(workers)]; atomic_uint start = 0;
    for (size_t i = 0; i < ARRAY_COUNT(workers); ++i) { args[i] = (SharedStringWorker){keel_str_retain(shared), &start}; workers[i] = start_thread(clone_and_slice_string, &args[i]); }
    keel_str_release(shared); atomic_store_explicit(&start, 1, memory_order_release); join_threads(workers, ARRAY_COUNT(workers));
}

static void assert_scratch_untouched(const char scratch[24], char sentinel) {
    for (size_t i = 0; i < 24; ++i) assert(scratch[i] == sentinel);
}

static void test_borrowed_string_slice_cstr_boundaries(void) {
    static const char literal[] =
        "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_SUFFIX";
    const size_t lit_len = sizeof(literal) - 1;
    const keel_str_t static_full = keel_str_from_static(literal, lit_len);
    assert(sizeof(keel_str_t) == 24 && KEEL_STR_INLINE_CAP == 23);
    assert(keel_str_is_static(static_full) && keel_str_len(static_full) == lit_len);

    /* Full-length view and terminated tail view must not copy. */
    char scratch[24];
    memset(scratch, 0x5a, sizeof(scratch));
    assert(keel_str_value_cstr(&static_full, scratch) == literal);
    assert(keel_str_value_address(&static_full) == literal);
    assert_scratch_untouched(scratch, 0x5a);

    bool ok = false;
    keel_str_t static_same = keel_str_slice(static_full, 0, lit_len, &ok);
    assert(ok && keel_str_is_static(static_same) && keel_str_data(&static_same) == (const uint8_t*)literal);
    assert(keel_str_value_cstr(&static_same, scratch) == literal);
    assert(keel_str_value_address(&static_same) == literal);

    keel_str_t static_tail = keel_str_slice(static_full, 10, lit_len, &ok);
    assert(ok && keel_str_is_static(static_tail) && keel_str_len(static_tail) == lit_len - 10);
    assert(keel_str_data(&static_tail) == (const uint8_t*)(literal + 10));
    assert(keel_str_value_cstr(&static_tail, scratch) == literal + 10);
    assert(keel_str_value_address(&static_tail) == literal + 10);
    assert_scratch_untouched(scratch, 0x5a);

    /* 23-byte slice stays inline SSO and uses scratch[24]. */
    keel_str_t slice23 = keel_str_slice(static_full, 2, 25, &ok);
    assert(ok && keel_str_is_sso(slice23) && keel_str_len(slice23) == 23);
    const char* cstr23 = keel_str_value_cstr(&slice23, scratch);
    assert(cstr23 == scratch && strlen(cstr23) == 23 && strcmp(cstr23, "23456789abcdefghijklmno") == 0);

    /* 24-byte non-tail STATIC slice shares storage, never mutates source or scratch[24]. */
    keel_str_t slice24 = keel_str_slice(static_full, 0, 24, &ok);
    assert(ok && keel_str_is_static(slice24) && !keel_str_is_sso(slice24));
    assert(keel_str_len(slice24) == 24 && keel_str_data(&slice24) == (const uint8_t*)literal);
    memset(scratch, 0x5a, sizeof(scratch));
    const char* cstr24 = keel_str_value_cstr(&slice24, scratch);
    const char* addr24 = keel_str_value_address(&slice24);
    assert_scratch_untouched(scratch, 0x5a);
    assert(cstr24 != scratch && cstr24 != literal && addr24 != literal);
    assert(strlen(cstr24) == 24 && strcmp(cstr24, "0123456789abcdefghijklmn") == 0);
    assert(strlen(addr24) == 24 && strcmp(addr24, "0123456789abcdefghijklmn") == 0);
    assert(strstr(cstr24, "_SUFFIX") == NULL && strstr(addr24, "_SUFFIX") == NULL);
    assert(literal[24] == 'o' && strcmp(literal,
        "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_SUFFIX") == 0);

    /* Middle slice > 23 bytes excludes surrounding prefix and suffix. */
    keel_str_t mid_static = keel_str_slice(static_full, 5, 33, &ok);
    assert(ok && keel_str_is_static(mid_static) && keel_str_len(mid_static) == 28);
    assert(keel_str_data(&mid_static) == (const uint8_t*)(literal + 5));
    const char* mid_cstr = keel_str_value_cstr(&mid_static, scratch);
    const char* mid_addr = keel_str_value_address(&mid_static);
    assert(strlen(mid_cstr) == 28 && strcmp(mid_cstr, "56789abcdefghijklmnopqrstuvw") == 0);
    assert(strlen(mid_addr) == 28 && strcmp(mid_addr, "56789abcdefghijklmnopqrstuvw") == 0);
    assert(strstr(mid_cstr, "_SUFFIX") == NULL && strstr(mid_addr, "_SUFFIX") == NULL);

    /* Nested large slices inherit the truncated termination boundary. */
    keel_str_t outer_slice = keel_str_slice(static_full, 2, 46, &ok);
    assert(ok && keel_str_is_static(outer_slice) && keel_str_len(outer_slice) == 44);
    keel_str_t nested_tail = keel_str_slice(outer_slice, 4, 44, &ok);
    assert(ok && keel_str_is_static(nested_tail) && keel_str_len(nested_tail) == 40);
    assert(keel_str_data(&nested_tail) == (const uint8_t*)(literal + 6));
    const char* nested_tail_cstr = keel_str_value_cstr(&nested_tail, scratch);
    const char* nested_tail_addr = keel_str_value_address(&nested_tail);
    assert(nested_tail_cstr != literal + 6 && nested_tail_addr != literal + 6);
    assert(strlen(nested_tail_cstr) == 40 && strcmp(nested_tail_cstr, "6789abcdefghijklmnopqrstuvwxyzABCDEFGHIJ") == 0);
    assert(strlen(nested_tail_addr) == 40 && strcmp(nested_tail_addr, "6789abcdefghijklmnopqrstuvwxyzABCDEFGHIJ") == 0);
    assert(strstr(nested_tail_cstr, "_SUFFIX") == NULL && strstr(nested_tail_addr, "_SUFFIX") == NULL);

    keel_str_t nested_mid = keel_str_slice(outer_slice, 4, 34, &ok);
    assert(ok && keel_str_is_static(nested_mid) && keel_str_len(nested_mid) == 30);
    const char* nested_mid_cstr = keel_str_value_cstr(&nested_mid, scratch);
    const char* nested_mid_addr = keel_str_value_address(&nested_mid);
    assert(strlen(nested_mid_cstr) == 30 && strcmp(nested_mid_cstr, "6789abcdefghijklmnopqrstuvwxyz") == 0);
    assert(strlen(nested_mid_addr) == 30 && strcmp(nested_mid_addr, "6789abcdefghijklmnopqrstuvwxyz") == 0);

    /* ISLAND source slice preserves owner_island, pointer sharing, and scoped arena lifetime. */
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    assert(arena);
    keel_mem_push(arena);

    keel_str_t island_full = keel_str_from_utf8((const uint8_t*)literal, lit_len, &ok);
    assert(ok && keel_str_is_island(island_full) && island_full.u.view.owner_island == arena);
    const char* island_raw = (const char*)keel_str_data(&island_full);

    /* Full and terminated tail views of an ISLAND string do not copy. */
    assert(keel_str_value_cstr(&island_full, scratch) == island_raw);
    assert(keel_str_value_address(&island_full) == island_raw);
    keel_str_t island_tail = keel_str_slice(island_full, 12, lit_len, &ok);
    assert(ok && keel_str_is_island(island_tail) && island_tail.u.view.owner_island == arena);
    assert(keel_str_data(&island_tail) == (const uint8_t*)(island_raw + 12));
    assert(keel_str_value_cstr(&island_tail, scratch) == island_raw + 12);
    assert(keel_str_value_address(&island_tail) == island_raw + 12);

    /* Non-tail ISLAND slice preserves owner and materializes across-call addresses in arena. */
    keel_str_t island_mid = keel_str_slice(island_full, 4, 30, &ok);
    assert(ok && keel_str_is_island(island_mid) && island_mid.u.view.owner_island == arena);
    assert(keel_str_len(island_mid) == 26 && keel_str_data(&island_mid) == (const uint8_t*)(island_raw + 4));
    memset(scratch, 0x5a, sizeof(scratch));
    const char* island_cstr = keel_str_value_cstr(&island_mid, scratch);
    const char* island_addr_first = keel_str_value_address(&island_mid);
    assert_scratch_untouched(scratch, 0x5a);
    assert(island_cstr != island_raw + 4 && island_addr_first != island_raw + 4);
    assert(strlen(island_cstr) == 26 && strcmp(island_cstr, "456789abcdefghijklmnopqrst") == 0);
    assert(strlen(island_addr_first) == 26 && strcmp(island_addr_first, "456789abcdefghijklmnopqrst") == 0);
    assert(keel_chunk_validate((keel_managed_ref_t){(char*)island_addr_first, arena->generation}));

    /* Second conversion must not invalidate the earlier address. */
    keel_str_t island_nested = keel_str_slice(island_mid, 1, 26, &ok);
    assert(ok && keel_str_is_island(island_nested) && island_nested.u.view.owner_island == arena);
    const char* island_addr_second = keel_str_value_address(&island_nested);
    assert(island_addr_second != island_raw + 5);
    assert(strlen(island_addr_second) == 25 && strcmp(island_addr_second, "56789abcdefghijklmnopqrst") == 0);
    assert(strcmp(island_addr_first, "456789abcdefghijklmnopqrst") == 0);
    assert(strcmp(island_raw, literal) == 0);

    /* Evacuating an unterminated ISLAND slice produces a terminated view. */
    keel_str_t evacuated = keel_str_evacuate(island_mid, arena);
    assert(keel_str_is_island(evacuated) && keel_str_len(evacuated) == 26);
    assert(keel_str_value_cstr(&evacuated, scratch) == (const char*)keel_str_data(&evacuated));
    assert(strcmp(keel_str_value_address(&evacuated), "456789abcdefghijklmnopqrst") == 0);

    keel_mem_pop();
    keel_chunk_mgr_dispose(arena);
}
typedef struct { int order[5]; int64_t times[5]; size_t count; } TimerLog;
typedef struct TimerRecord { keel_manual_clock_t* clock; int marker; TimerLog* log; struct TimerRecord* chained; } TimerRecord;
static void record_timer(void* arg) {
    TimerRecord* timer = arg; TimerLog* log = timer->log; assert(log->count < ARRAY_COUNT(log->order));
    log->order[log->count] = timer->marker; log->times[log->count++] = keel_manual_clock_now(timer->clock);
    if (timer->chained) assert(keel_manual_clock_schedule(timer->clock, 2, record_timer, timer->chained));
}

static void test_manual_clock_and_audit(void) {
    keel_test_domain_t td; keel_test_domain_init(&td, 19); char err[384] = {0}; assert(keel_test_domain_audit(&td, err, ARRAY_COUNT(err)));
    TimerLog log = {0}; const int expected_order[] = {1, 2, 3, 4, 5}; const int64_t expected_times[] = {5, 5, 7, 10, 10}; TimerRecord chained = {&td.clock, 3, &log, NULL};
    TimerRecord first = {&td.clock, 1, &log, &chained}; TimerRecord second = {&td.clock, 2, &log, NULL}; TimerRecord fourth = {&td.clock, 4, &log, NULL}; TimerRecord fifth = {&td.clock, 5, &log, NULL};
    assert(keel_manual_clock_schedule(&td.clock, 10, record_timer, &fourth) && keel_manual_clock_schedule(&td.clock, 5, record_timer, &first) &&
           keel_manual_clock_schedule(&td.clock, 10, record_timer, &fifth) && keel_manual_clock_schedule(&td.clock, 5, record_timer, &second));
    uint64_t cancelled = keel_manual_clock_schedule_timer(&td.clock, 6, record_timer, &fifth); assert(cancelled && keel_manual_clock_cancel(&td.clock, cancelled) && !keel_manual_clock_cancel(&td.clock, cancelled));
    assert(!keel_test_domain_audit(&td, err, ARRAY_COUNT(err)) && strstr(err, "pending_timers=4"));
    assert(keel_manual_clock_advance(&td.clock, 4) == 0 && keel_manual_clock_advance(&td.clock, 9) == 5 && log.count == ARRAY_COUNT(expected_order) &&
           memcmp(log.order, expected_order, sizeof(expected_order)) == 0 && memcmp(log.times, expected_times, sizeof(expected_times)) == 0 && keel_manual_clock_now(&td.clock) == 13);
    for (int i = 0; i < 128; ++i) { assert(keel_manual_clock_schedule(&td.clock, 1, NULL, NULL) && keel_manual_clock_advance(&td.clock, 1) == 1); }
    keel_allocator_t alloc = keel_test_domain_allocator(&td); keel_alloc_err_t allocation_error;
    void* ptr = alloc.alloc(alloc.ctx, (keel_layout_t){48, 16}, &allocation_error); assert(ptr && allocation_error == KEEL_ALLOC_OK);
    assert(alloc.try_resize(alloc.ctx, ptr, 48, 16, 32)); assert(!alloc.realloc(alloc.ctx, ptr, 32, 16, SIZE_MAX, &allocation_error) && allocation_error == KEEL_ALLOC_OOM);
    assert(!keel_test_domain_audit(&td, err, ARRAY_COUNT(err)) && strstr(err, "live_allocations=1 allocated_bytes=32")); ptr = alloc.realloc(alloc.ctx, ptr, 32, 16, 64, &allocation_error);
    assert(ptr && allocation_error == KEEL_ALLOC_OK); alloc.free(alloc.ctx, ptr, 64, 16); ptr = alloc.realloc(alloc.ctx, NULL, 0, 16, 16, &allocation_error);
    assert(ptr && !alloc.realloc(alloc.ctx, ptr, 16, 16, 0, &allocation_error) && allocation_error == KEEL_ALLOC_OK); keel_task_scope_t scope; keel_task_scope_init(&scope, &td.domain, 0, 0, 32);
    assert(keel_task_budget_charge(&scope, 9) && !keel_test_domain_audit(&td, err, ARRAY_COUNT(err)) && strstr(err, "budget_bytes=9")); assert(keel_task_budget_release(&scope, 9));
    keel_ws_sched_t* scheduler = keel_ws_sched_create(1, 1); assert(scheduler); keel_test_domain_watch_scheduler(&td, scheduler); BlockedWorker outstanding;
    blocked_worker_init(&outstanding); assert(keel_ws_sched_spawn(scheduler, block_worker, &outstanding) == KEEL_SPAWN_OK && signal_acquire(&outstanding.entered, worker_timeout_ns));
    assert(!keel_test_domain_audit(&td, err, ARRAY_COUNT(err)) && strstr(err, "scheduled_tasks=1 live_stacks=0")); char snapshot[1024] = {0};
    keel_test_domain_audit_json(&td, snapshot, ARRAY_COUNT(snapshot)); assert(strstr(snapshot, "\"scheduled_tasks\":1,\"live_stacks\":0")); signal_release(&outstanding.leave);
    assert(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 10000000000)); assert(keel_test_domain_audit(&td, err, ARRAY_COUNT(err)) && err[0] == '\0');
    keel_test_domain_watch_scheduler(&td, NULL); keel_ws_sched_destroy(scheduler); keel_domain_shutdown(&td.domain); blocked_worker_destroy(&outstanding);
}
enum { audit_json_capacity = 16384 };
static void allocation_audit_json(const keel_test_domain_t* td, char json[audit_json_capacity]) {
    const size_t length = keel_test_domain_audit_json(td, json, audit_json_capacity); assert(length > 0 && length < audit_json_capacity && json[length - 1] == '}');
}
static char* save_track_alloc_env(void) {
    const char* original = getenv("KOVA_TRACK_ALLOC");
    if (!original) return NULL;
    const size_t size = strlen(original) + 1; char* saved = malloc(size); assert(saved); memcpy(saved, original, size);
    return saved;
}
enum { resource_site_capacity = sizeof("\"resource_id\":,") + 3 * sizeof(uintptr_t) };
static void format_resource_site(char site[resource_site_capacity], const void* resource) { (void)snprintf(site, resource_site_capacity, "\"resource_id\":%" PRIuPTR ",", (uintptr_t)resource); }
static void set_track_alloc_env(const char* category) {
#if defined(_WIN32)
    assert(_putenv_s("KOVA_TRACK_ALLOC", category ? category : "") == 0);
#else
    assert((category ? setenv("KOVA_TRACK_ALLOC", category, 1) : unsetenv("KOVA_TRACK_ALLOC")) == 0);
#endif
}

/* Leak sanitizers exercise this with no scoped arena, where report strings use malloc. */
#if defined(__has_feature)
#if __has_feature(leak_sanitizer) || (__has_feature(address_sanitizer) && defined(__linux__))
#define KOVA_TEST_LSAN 1
#endif
#endif
#if defined(__SANITIZE_ADDRESS__) && defined(__linux__)
#define KOVA_TEST_LSAN 1
#endif
#if defined(KOVA_TEST_LSAN)
extern int __lsan_do_recoverable_leak_check(void);
#endif
static void test_tracking_only_domain_destroy(void) {
    char* saved = save_track_alloc_env();
    const char* path = getenv("KEEL_TEST_EVIDENCE_OUT");
    char* saved_path = NULL;
    if (path) { saved_path = malloc(strlen(path) + 1); assert(saved_path); strcpy(saved_path, path); }
#if defined(_WIN32)
    assert(_putenv_s("KEEL_TEST_EVIDENCE_OUT", "") == 0);
#else
    assert(unsetenv("KEEL_TEST_EVIDENCE_OUT") == 0);
#endif
    set_track_alloc_env("1");
    for (int i = 0; i < 32; ++i) {
        const int64_t domain = keel_std_test_domain_create(19); assert(domain);
        keel_std_test_domain_destroy(domain);
    }
    keel_alloc_track_disable(); keel_alloc_track_reset(); set_track_alloc_env(saved); free(saved);
#if defined(_WIN32)
    assert(_putenv_s("KEEL_TEST_EVIDENCE_OUT", saved_path ? saved_path : "") == 0);
#else
    assert((saved_path ? setenv("KEEL_TEST_EVIDENCE_OUT", saved_path, 1) : unsetenv("KEEL_TEST_EVIDENCE_OUT")) == 0);
#endif
    free(saved_path);
#if defined(KOVA_TEST_LSAN)
    assert(__lsan_do_recoverable_leak_check() == 0);
#endif
}

static void test_allocation_tracking_environment(void) {
    char* saved = save_track_alloc_env(); keel_test_domain_t td = {0}; set_track_alloc_env("heap"); keel_test_domain_init(&td, 19);
    keel_allocator_t allocator = keel_test_domain_allocator(&td); void* ptr = allocator.alloc(allocator.ctx, (keel_layout_t){16, 8}, NULL); char json[audit_json_capacity]; assert(ptr);
    allocation_audit_json(&td, json); assert(strstr(json, "\"category\":\"heap\",\"bytes\":16")); allocator.free(allocator.ctx, ptr, 16, 8);
    keel_domain_shutdown(&td.domain); set_track_alloc_env("iobuf"); keel_test_domain_init(&td, 19); allocation_audit_json(&td, json);
    assert(strstr(json, "\"status\":\"partial\"") && strstr(json, "\"uninstrumented_iobuf\"") && !strstr(json, "\"uninstrumented_pin\"")); assert(keel_alloc_track_enable("all"));
    keel_alloc_track_disable(); allocation_audit_json(&td, json); assert(strstr(json, "\"status\":\"partial\"") && strstr(json, "\"uninstrumented_iobuf\"") && strstr(json, "\"uninstrumented_pin\""));
    keel_domain_shutdown(&td.domain); keel_alloc_track_reset(); set_track_alloc_env(saved); free(saved);
}
typedef struct { keel_island_t *parent, *child; void* root; } Adoption;
static void adopt_tracked_island(void* arg) { Adoption* adoption = arg; assert(keel_island_adopt(adoption->parent, adoption->child) == adoption->root); }

static void test_domain_resource_tracking(void) {
    keel_test_domain_t td = {0}, other = {0}; keel_test_domain_init(&td, 23); keel_test_domain_init(&other, 23); assert(keel_alloc_track_enable("all"));
    keel_context_frame_t* frame = keel_current_frame(); keel_domain_t* previous_domain = frame->domain; frame->domain = &td.domain;
    keel_island_t* parent = keel_island_create(4 * KEEL_CHUNK_SIZE); keel_island_t* child = keel_island_create(4 * KEEL_CHUNK_SIZE); keel_cold_err_t cold = keel_cold_err_new("tracked", "cold error", 1);
    keel_cold_err_t context = keel_cold_err_context(cold, "context", "more details", 2); assert(parent && child && cold && context); void* root = keel_chunk_mgr_alloc(child->chunk_mgr, KEEL_CHUNK_SIZE).ptr;
    assert(root); keel_island_set_root(child, root); char child_site[resource_site_capacity], parent_site[resource_site_capacity], root_chunk_site[resource_site_capacity];
    char cold_site[resource_site_capacity], context_site[resource_site_capacity]; format_resource_site(child_site, child); format_resource_site(parent_site, parent);
    format_resource_site(root_chunk_site, keel_chunk_from_ptr(root)); format_resource_site(cold_site, (const void*)(uintptr_t)cold); format_resource_site(context_site, (const void*)(uintptr_t)context);
    frame->domain = &other.domain; keel_chunk_mgr_t* cacheable = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); assert(cacheable);
    char cache_site[resource_site_capacity]; format_resource_site(cache_site, cacheable->chunk); char json[audit_json_capacity]; allocation_audit_json(&td, json);
    assert(strstr(json, "\"clean\":false") && strstr(json, child_site) && strstr(json, parent_site) && strstr(json, root_chunk_site) &&
           strstr(json, cold_site) && strstr(json, context_site) && !strstr(json, cache_site) && strstr(json, "\"category\":\"chunk\",\"bytes\":131072") && strstr(json, "\"category\":\"island\"") &&
           strstr(json, "\"category\":\"cold_err\"") && !strstr(json, "\"uninstrumented_chunk\"") && !strstr(json, "\"uninstrumented_island\"") && !strstr(json, "\"uninstrumented_cold_err\""));
    allocation_audit_json(&other, json); assert(strstr(json, cache_site) && !strstr(json, child_site) && !strstr(json, cold_site));
    Adoption adoption = {parent, child, root}; keel_ws_sched_t* scheduler = keel_ws_sched_create(1, 1);
    assert(scheduler && keel_ws_sched_spawn(scheduler, adopt_tracked_island, &adoption) == KEEL_SPAWN_OK && keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + UINT64_C(5000000000)));
    keel_ws_sched_destroy(scheduler); allocation_audit_json(&td, json); assert(!strstr(json, child_site) && strstr(json, root_chunk_site) && strstr(json, "\"transferred\":true"));
    keel_alloc_track_disable(); keel_chunk_mgr_dispose(cacheable); keel_cold_err_free(context); keel_island_release_frozen(keel_island_freeze(parent));
    allocation_audit_json(&td, json); assert(strstr(json, "\"clean\":true")); allocation_audit_json(&other, json); assert(strstr(json, "\"clean\":true"));
    keel_alloc_track_reset(); frame->domain = previous_domain; keel_domain_shutdown(&td.domain); keel_domain_shutdown(&other.domain);
}

static void test_public_test_domain_frame_binding(void) {
    char* saved = save_track_alloc_env(); keel_alloc_track_disable(); keel_alloc_track_reset(); set_track_alloc_env("island");
    keel_context_frame_t* frame = keel_current_frame(); keel_domain_t* previous_domain = frame->domain; const int64_t outer = keel_std_test_domain_create(31);
    keel_test_domain_t* outer_td = (keel_test_domain_t*)(intptr_t)outer; assert(outer && frame->domain == &outer_td->domain); keel_island_t* island = keel_island_create(4 * KEEL_CHUNK_SIZE);
    assert(island); char island_site[resource_site_capacity]; format_resource_site(island_site, island); const char* json = keel_std_test_domain_audit_json(outer);
    assert(strstr(json, "\"clean\":false") && strstr(json, island_site) && strstr(json, "\"category\":\"island\"") && !strstr(json, "\"uninstrumented_island\""));
    const int64_t inner = keel_std_test_domain_create(32); keel_test_domain_t* inner_td = (keel_test_domain_t*)(intptr_t)inner; assert(inner && frame->domain == &inner_td->domain); keel_std_test_domain_destroy(inner);
    assert(frame->domain == &outer_td->domain); keel_island_destroy(island); keel_std_test_domain_destroy(outer); assert(frame->domain == previous_domain);
    keel_alloc_track_disable(); keel_alloc_track_reset(); set_track_alloc_env(saved); free(saved);
}

static void test_allocation_sites_and_audit_json(void) {
    keel_alloc_track_disable(); keel_alloc_track_reset(); keel_test_domain_t td, other; keel_test_domain_init(&td, 42);
    keel_test_domain_init(&other, 42); keel_allocator_t alloc = keel_test_domain_allocator(&td); keel_allocator_t other_alloc = keel_test_domain_allocator(&other);
    void* untracked = alloc.alloc(alloc.ctx, (keel_layout_t){7, 8}, NULL); assert(untracked); keel_alloc_track_entry_t entry = {0};
    keel_alloc_track_summary_t summary = {0}; assert(keel_alloc_track_snapshot(&summary, &entry, 1) == 0 && !summary.enabled_mask); char json[audit_json_capacity];
    allocation_audit_json(&td, json); assert(strstr(json, "\"status\":\"partial\"") && strstr(json, "\"heap_sites\"") && strstr(json, "\"live_allocations\":1,\"allocated_bytes\":7"));
    alloc.free(alloc.ctx, untracked, 7, 8); assert(keel_alloc_track_enable("heap") && !keel_alloc_track_enable("unknown")); keel_alloc_track_record(17, 3, KEEL_ALLOC_TRACK_CHUNK, 65536, 9);
    void* block = alloc.alloc(alloc.ctx, (keel_layout_t){48, 16}, NULL); void* unrelated = other_alloc.alloc(other_alloc.ctx, (keel_layout_t){99, 16}, NULL);
    assert(block && unrelated && keel_alloc_track_snapshot(&summary, NULL, 0) == 0 && summary.live_count == 2 && summary.enabled_mask == KEEL_ALLOC_TRACK_HEAP); td.live_objects = 2; td.open_handles = 3;
    td.active_tasks = 4; keel_task_scope_t scope; keel_task_scope_init(&scope, &td.domain, 0, 0, 32); assert(keel_task_budget_charge(&scope, 9) && keel_manual_clock_schedule(&td.clock, 1, NULL, NULL));
    assert(alloc.try_resize(alloc.ctx, block, 48, 16, 32)); keel_alloc_track_entry_t original[2] = {0}; assert(keel_alloc_track_snapshot(NULL, original, ARRAY_COUNT(original)) == ARRAY_COUNT(original));
    entry = original[original[0].bytes == 32 ? 0 : 1]; assert(entry.resource_id == (uintptr_t)block && entry.generation && entry.create_site_pcs[0]); block = alloc.realloc(alloc.ctx, block, 32, 16, 256, NULL);
    assert(block); keel_alloc_track_entry_t grown[2] = {0}; keel_alloc_track_snapshot(NULL, grown, ARRAY_COUNT(grown)); const keel_alloc_track_entry_t resized = grown[grown[0].bytes == 256 ? 0 : 1];
    assert(resized.resource_id == (uintptr_t)block && resized.generation == entry.generation && resized.create_site_pcs[0] == entry.create_site_pcs[0]); allocation_audit_json(&td, json);
    assert(strstr(json, "\"schema_version\":1") && strstr(json, "\"build_id\":") && strstr(json, "\"coverage\":") && strstr(json, "\"clean\":false,\"metrics\":{\"live_objects\":2,\"open_handles\":3,\"active_tasks\":4,"
                        "\"scheduled_tasks\":0,\"live_stacks\":0,\"live_allocations\":1,"
                        "\"allocated_bytes\":256,\"budget_bytes\":9,\"pending_timers\":1}") && strstr(json, "\"resource_id\":") && strstr(json, "\"generation\":") && strstr(json, "\"category\":\"heap\",\"bytes\":256") &&
           strstr(json, "\"create_site_pcs\":[\"0x") && !strstr(json, "\"bytes\":99"));
    char short_json[12] = {0}; assert(keel_test_domain_audit_json(&td, short_json, ARRAY_COUNT(short_json)) == strlen(json) && short_json[ARRAY_COUNT(short_json) - 1] == '\0'); assert(keel_alloc_track_enable("all"));
    keel_alloc_track_record(17, 3, KEEL_ALLOC_TRACK_ISLAND, 65536, 9); keel_alloc_track_record(17, 4, KEEL_ALLOC_TRACK_PIN, 8, 11); keel_alloc_track_release(17, 2);
    keel_alloc_track_transfer(17, 3, 23); keel_alloc_track_transfer(17, 2, 24); keel_alloc_track_disable(); keel_alloc_track_record(18, 1, KEEL_ALLOC_TRACK_ISLAND, 65536, 9);
    keel_alloc_track_entry_t sites[4] = {0}; assert(keel_alloc_track_snapshot(&summary, sites, ARRAY_COUNT(sites)) == 4 && summary.transferred_count == 1 && !summary.enabled_mask);
    for (size_t i = 0; i < ARRAY_COUNT(sites); ++i) {
        const keel_alloc_track_entry_t* site = &sites[i];
        if (site->resource_id != 17) continue;
        assert(site->generation == 3 ? site->owner_task == 23 && site->create_owner_task == 9 : site->generation == 4 && site->owner_task == 11);
    }
    keel_alloc_track_release(17, 3); keel_alloc_track_release(17, 4); alloc.free(alloc.ctx, block, 256, 16); other_alloc.free(other_alloc.ctx, unrelated, 99, 16);
    keel_alloc_track_snapshot(&summary, NULL, 0); assert(!summary.live_count && !summary.transferred_count); td.live_objects = td.open_handles = td.active_tasks = 0;
    assert(keel_task_budget_release(&scope, 9) && keel_manual_clock_advance(&td.clock, 1) == 1); allocation_audit_json(&td, json); assert(strstr(json, "\"clean\":true")); assert(keel_alloc_track_enable("chunk"));
    for (uint64_t i = 0; i < KEEL_ALLOC_TRACK_CAP; ++i) keel_alloc_track_record(i, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    keel_alloc_track_record(0, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0); keel_alloc_track_record(KEEL_ALLOC_TRACK_CAP, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0); keel_alloc_track_snapshot(&summary, NULL, 0);
    assert(summary.live_count == KEEL_ALLOC_TRACK_CAP && summary.unattributed_count == 1); allocation_audit_json(&td, json); assert(strstr(json, "\"dropped\":1"));
    allocation_audit_json(&td, json); assert(strstr(json, "\"unattributed_count\":1")); keel_alloc_track_release(0, 2); keel_alloc_track_record(KEEL_ALLOC_TRACK_CAP, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    for (uint64_t i = 1; i <= KEEL_ALLOC_TRACK_CAP; ++i) keel_alloc_track_release(i, 2);
    keel_alloc_track_snapshot(&summary, NULL, 0); assert(!summary.live_count && summary.unattributed_count == 1); keel_alloc_track_reset(); keel_alloc_track_snapshot(&summary, NULL, 0);
    assert(!summary.unattributed_count && summary.enabled_mask == KEEL_ALLOC_TRACK_CHUNK); keel_alloc_track_disable(); keel_domain_shutdown(&td.domain); keel_domain_shutdown(&other.domain);
}
typedef struct { int64_t payload, time; } SimDelivery;
typedef struct { uint64_t hash; SimDelivery deliveries[4 + 2 * KEEL_SIM_MAX_EVENTS]; size_t delivery_count; uint64_t drops; } SimReplay;
typedef struct { SimReplay* replay; keel_sim_universe_t* universe; } DeliveryContext;
static void record_delivery(uint32_t src, uint32_t dst, int64_t payload, void* arg) {
    (void)src; (void)dst; DeliveryContext* ctx = arg; SimReplay* replay = ctx->replay;
    assert(replay->delivery_count < ARRAY_COUNT(replay->deliveries)); replay->deliveries[replay->delivery_count++] = (SimDelivery){payload, ctx->universe->now_ns};
}
static void send_sim_packet(DeliveryContext* ctx, uint32_t src, uint32_t dst, int64_t delay, int64_t jitter, int64_t payload) {
    assert(keel_sim_net_send(ctx->universe, src, dst, delay, jitter, payload, record_delivery, ctx));
}
static SimReplay run_sim_replay(uint64_t seed, uint8_t committed_byte) {
    keel_sim_storage_t* storage = calloc(1, sizeof(*storage)); assert(storage); keel_sim_storage_init(storage);
    keel_sim_universe_t universe; keel_sim_universe_init(&universe, seed, 50); uint32_t sender = keel_sim_spawn_node(&universe, NULL).node_id;
    uint32_t disk_node = keel_sim_spawn_node(&universe, storage).node_id; uint32_t peer = keel_sim_spawn_node(&universe, NULL).node_id; SimReplay replay = {0};
    DeliveryContext context = {&replay, &universe}; assert(!keel_sim_net_send(&universe, UINT32_MAX, sender, 0, 0, 0, NULL, NULL)); keel_sim_net_partition(&universe, sender, disk_node, true);
    assert(keel_sim_net_set_drop_rate(&universe, sender, peer, 1000000)); send_sim_packet(&context, sender, disk_node, 1, 0, -100); send_sim_packet(&context, disk_node, sender, 3, 0, 12);
    send_sim_packet(&context, disk_node, sender, 3, 0, 13); send_sim_packet(&context, sender, peer, 4, 0, -200); send_sim_packet(&context, peer, sender, 10, 20, 20);
    assert(keel_sim_run_until_idle(&universe) == 3 && universe.dropped_count == 2 && replay.delivery_count == 3 && replay.deliveries[0].payload == 12 &&
           replay.deliveries[0].time == 3 && replay.deliveries[1].payload == 13 && replay.deliveries[1].time == 3 &&
           replay.deliveries[2].payload == 20 && replay.deliveries[2].time >= 10 && replay.deliveries[2].time < 30);
    keel_sim_net_partition(&universe, sender, disk_node, false); uint8_t committed[KEEL_SIM_PAGE_SIZE], dirty[KEEL_SIM_PAGE_SIZE]; uint8_t observed[KEEL_SIM_PAGE_SIZE] = {0}, zero[KEEL_SIM_PAGE_SIZE] = {0};
    memset(committed, committed_byte, sizeof(committed)); memset(dirty, 0xb7, sizeof(dirty)); int log = keel_sim_storage_create(storage, "wal");
    assert(log >= 0 && keel_sim_storage_write_page(storage, log, 0, committed)); keel_sim_storage_fsync_file(storage, log); keel_sim_storage_fsync_dir(storage);
    assert(keel_sim_storage_write_page(storage, log, 0, dirty) && keel_sim_storage_write_page(storage, log, 1, dirty) &&
           keel_sim_storage_read_page(storage, log, 0, observed) && memcmp(observed, dirty, sizeof(observed)) == 0);
    int temporary = keel_sim_storage_create(storage, "temp"); assert(temporary >= 0 && keel_sim_storage_write_page(storage, temporary, 0, dirty)); keel_sim_storage_fsync_file(storage, temporary);
    send_sim_packet(&context, sender, disk_node, 4, 0, -300); keel_sim_crash_node(&universe, disk_node); send_sim_packet(&context, disk_node, sender, 5, 0, -400); assert(keel_sim_reboot_node(&universe, disk_node));
    assert(keel_sim_storage_file_exists(storage, "wal") && !keel_sim_storage_file_exists(storage, "temp") && keel_sim_storage_read_page(storage, log, 0, observed) && memcmp(observed, committed, sizeof(observed)) == 0 &&
           keel_sim_storage_read_page(storage, log, 1, observed) && memcmp(observed, zero, sizeof(observed)) == 0 && !keel_sim_storage_read_page(storage, temporary, 0, observed));
    send_sim_packet(&context, sender, disk_node, 2, 0, 40);
    assert(keel_sim_run_until_idle(&universe) == 1 && replay.delivery_count > 0 && replay.deliveries[replay.delivery_count - 1].payload == 40 && universe.dropped_count == 4);
    assert(keel_sim_net_set_drop_rate(&universe, peer, sender, 500000));
    for (unsigned round = 0; round < 2; ++round) {
        for (unsigned i = 0; i < KEEL_SIM_MAX_EVENTS; ++i) send_sim_packet(&context, peer, sender, 1, 0, 1000 + i + round * KEEL_SIM_MAX_EVENTS);
        assert(!keel_sim_net_send(&universe, peer, sender, 1, 0, 0, NULL, NULL)); size_t delivered = keel_sim_run_until_idle(&universe);
        assert(delivered > 0 && delivered < KEEL_SIM_MAX_EVENTS && universe.event_count == 0);
    }
    replay.hash = keel_sim_trace_hash(&universe); replay.drops = universe.dropped_count; free(storage);
    return replay;
}
static bool same_deliveries(const SimReplay* a, const SimReplay* b) {
    if (a->delivery_count != b->delivery_count) return false;
    for (size_t i = 0; i < a->delivery_count; ++i) { if (a->deliveries[i].payload != b->deliveries[i].payload || a->deliveries[i].time != b->deliveries[i].time) return false; }
    return true;
}

static void test_deterministic_sim_replay(void) {
    SimReplay first = run_sim_replay(2026, 0x51);
    SimReplay second = run_sim_replay(2026, 0x51);
    assert(first.hash == UINT64_C(15384028677881716744));
    assert(first.drops == 252 && first.delivery_count == 268);
    assert(first.hash == second.hash && first.drops == second.drops && same_deliveries(&first, &second));
    assert(first.hash != run_sim_replay(2027, 0x51).hash); assert(first.hash != run_sim_replay(2026, 0x52).hash);
}

static void test_decision_log_canonical_hash(void) {
    keel_sim_decision_log_t log;
    keel_sim_decision_log_init(&log);
    assert(keel_sim_decision_log_push(&log, (keel_sim_decision_t){KEEL_SIM_STEP_TASK, 0, 42, 4, {0}}));
    assert(keel_sim_decision_log_push(&log, (keel_sim_decision_t){
        KEEL_SIM_PAYLOAD_BYTES, 3, 7, 0, {0, 255, 42, 99},
    }));
    assert(log.decisions[1].payload[3] == 0);
    assert(log.transcript_hash == UINT64_C(15716018144929430051));
    assert(log.transcript_hash == keel_sim_decision_log_hash(&log));
    log.decisions[1].payload_len = KEEL_SIM_DECISION_PAYLOAD_CAP + 1;
    assert(keel_sim_decision_log_hash(&log) == 0);
}

static uint64_t fuzz_replay_hash;
static size_t fuzz_replay_calls;
static bool fuzz_fail_at_four;

static bool fuzz_replay_probe(const uint8_t* bytes, size_t length, keel_test_domain_t* domain) {
    assert(domain->seed == (99 ^ fuzz_replay_calls));
    fuzz_replay_hash = (fuzz_replay_hash ^ length) * UINT64_C(1099511628211);
    for (size_t i = 0; i < length; ++i) {
        fuzz_replay_hash = (fuzz_replay_hash ^ bytes[i]) * UINT64_C(1099511628211);
    }
    return fuzz_replay_calls++ != 4 || !fuzz_fail_at_four;
}

static void test_fuzz_replay_and_bench_percentiles(void) {
    int64_t samples[] = {7, INT64_MAX, 2, -9, 0, INT64_MIN, -4, 3, 2, 1};
    const keel_bench_stats_t stats = keel_bench_compute_percentiles(samples, ARRAY_COUNT(samples));
    assert(stats.iterations == ARRAY_COUNT(samples) && stats.p50_ns == 2);
    assert(stats.p99_ns == INT64_MAX && stats.p999_ns == INT64_MAX);
    assert(samples[0] == INT64_MIN && samples[ARRAY_COUNT(samples) - 1] == INT64_MAX);
    assert(keel_black_box_i64(INT64_MIN) == INT64_MIN);

    uint64_t failed = UINT64_MAX;
    fuzz_replay_hash = UINT64_C(14695981039346656037);
    assert(keel_fuzz_run(99, 32, fuzz_replay_probe, &failed));
    assert(fuzz_replay_calls == 32 && failed == UINT64_MAX);
    assert(fuzz_replay_hash == UINT64_C(8374620358459105130));

    fuzz_replay_calls = 0;
    fuzz_fail_at_four = true;
    assert(!keel_fuzz_run(99, 32, fuzz_replay_probe, &failed));
    assert(fuzz_replay_calls == 5 && failed == 4);
}
typedef struct { int handler_calls; const char *kind, *message; int64_t holding_lock; bool ran_after_trap; } TrapProbe;
static const TrapProbe empty_trap_probe = {.holding_lock = -1};
static int64_t isolate_handler(void* ctx, const char* kind, const char* msg, int64_t holding_lock) {
    TrapProbe* probe = ctx; ++probe->handler_calls;
    probe->kind = kind; probe->message = msg; probe->holding_lock = holding_lock;
    return KEEL_TRAP_ISOLATE_TASK;
}
static int64_t trap_boom(void* arg) { if (arg) ((TrapProbe*)arg)->ran_after_trap = false; keel_trap("boom"); if (arg) ((TrapProbe*)arg)->ran_after_trap = true; return 99; }
static int64_t return_forty_two(void* arg) { (void)arg; return 42; }
typedef struct { keel_chunk_mgr_t *outer, *inner; const int *outer_context, *inner_context; TrapProbe probe; } TrapScene;
static int64_t push_scopes_then_trap(void* arg) {
    TrapScene* scene = arg;
    keel_evidence_binding_t scope;
    keel_ctx_evidence_t entry = {context_slot, scene->inner_context};
    keel_mem_push(scene->inner);
    keel_evidence_ctx_push(&scope.frame, &scope.cleanup, &entry);
    return trap_boom(&scene->probe);
}

static void test_trap_isolation(void) {
    int outer_value = 1, inner_value = 2; TrapScene scene = {.outer_context = &outer_value, .inner_context = &inner_value, .probe = empty_trap_probe};
    scene.outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); scene.inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE); assert(scene.outer && scene.inner); keel_mem_push(scene.outer);
    keel_evidence_binding_t scope;
    keel_ctx_evidence_t entry = {context_slot, scene.outer_context};
    keel_evidence_ctx_push(&scope.frame, &scope.cleanup, &entry);
    int64_t trapped = -1; const int64_t result = keel_rt_trap_try_call(push_scopes_then_trap, &scene, isolate_handler, &scene.probe, &trapped);
    assert(result == 0 && trapped == 1); assert(!scene.probe.ran_after_trap && scene.probe.handler_calls == 1);
    assert(scene.probe.kind && strcmp(scene.probe.kind, "RuntimeTrap") == 0 && scene.probe.message && strcmp(scene.probe.message, "boom") == 0 && scene.probe.holding_lock == 0);
    assert(strcmp(keel_rt_last_trap_message(), "boom") == 0); assert(keel_current_frame()->mem_mgr == scene.outer && keel_mem_current() == scene.outer && keel_evidence_manager_get(context_slot) == scene.outer_context);
    keel_evidence_ctx_pop(&scope.frame, &scope.cleanup); keel_mem_pop(); assert(!keel_mem_has_scoped_arena() && !keel_evidence_manager_get(context_slot));
    trapped = -1; assert(keel_rt_trap_try_call(return_forty_two, NULL, isolate_handler, &scene.probe, &trapped) == 42 && trapped == 0); trapped = -1;
    assert(keel_rt_trap_try_call(trap_boom, NULL, NULL, NULL, &trapped) == 0 && trapped == 1 && strcmp(keel_rt_last_trap_message(), "boom") == 0);
    assert(keel_rt_trap_try_call(trap_boom, NULL, NULL, NULL, NULL) == 0); keel_chunk_mgr_dispose(scene.inner); keel_chunk_mgr_dispose(scene.outer);
}
typedef struct { TrapProbe inner_probe, outer_probe; int64_t inner_result, inner_trapped; } NestScene;
static int64_t nested_boundary(void* arg) { NestScene* nest = arg; nest->inner_result = keel_rt_trap_try_call(trap_boom, NULL, isolate_handler, &nest->inner_probe, &nest->inner_trapped); return 5; }
static int64_t nested_boundary_then_trap(void* arg) { assert(nested_boundary(arg) == 5); keel_trap("outer trap"); return 99; }

static void test_nested_trap_isolation(void) {
    NestScene nest = {empty_trap_probe, empty_trap_probe, -1, -1}; int64_t trapped = -1; const int64_t result = keel_rt_trap_try_call(nested_boundary, &nest, isolate_handler, &nest.outer_probe, &trapped);
    assert(result == 5 && trapped == 0 && nest.inner_result == 0 && nest.inner_trapped == 1); assert(nest.inner_probe.handler_calls == 1 && nest.outer_probe.handler_calls == 0);
    NestScene mixed = {empty_trap_probe, empty_trap_probe, -1, -1}; int64_t results[] = {17, -1, 19}; keel_trap_info_t info = {0};
    assert(!keel_rt_isolate_call(nested_boundary_then_trap, &mixed, NULL, NULL, &results[1], &info) && results[0] == 17 && results[1] == 0 &&
           results[2] == 19 && info.kind == KEEL_TRAP_KIND_RUNTIME && info.message && strcmp(info.message, "outer trap") == 0 &&
           mixed.inner_result == 0 && mixed.inner_trapped == 1 && mixed.inner_probe.handler_calls == 1);
}

typedef struct {
    uintptr_t next_ledger;
    uintptr_t inner_ledger;
    uintptr_t observed_after_inner;
    int64_t return_value;
    int64_t inner_result;
    int64_t inner_trapped;
    bool should_trap;
    TrapProbe inner_probe;
} TrapLedgerScene;

typedef struct {
    uintptr_t prev_ledger;
    uintptr_t expected_active;
    uintptr_t seen_before_restore;
    int calls;
    keel_cleanup_reason_t reason;
} TrapLedgerCleanupState;

static int trap_ledger_retain_calls;
static int trap_ledger_release_calls;
static uintptr_t trap_ledger_last_released;

static void trap_ledger_test_retain(uintptr_t ledger) {
    (void)ledger;
    ++trap_ledger_retain_calls;
}

static void trap_ledger_test_release(uintptr_t ledger) {
    ++trap_ledger_release_calls;
    trap_ledger_last_released = ledger;
}

static int64_t swap_ledger_body(void* arg) {
    TrapLedgerScene* scene = arg;
    (void)keel_mem_ledger_swap(scene->next_ledger);
    assert(keel_mem_ledger_current() == scene->next_ledger);
    if (scene->should_trap) keel_trap("ledger trap");
    return scene->return_value;
}

static int64_t nested_ledger_outer_body(void* arg) {
    TrapLedgerScene* scene = arg;
    (void)keel_mem_ledger_swap(scene->next_ledger);
    assert(keel_mem_ledger_current() == scene->next_ledger);
    TrapLedgerScene inner = {
        .next_ledger = scene->inner_ledger,
        .should_trap = true,
    };
    scene->inner_result = keel_rt_trap_try_call(
        swap_ledger_body, &inner, isolate_handler, &scene->inner_probe, &scene->inner_trapped);
    scene->observed_after_inner = keel_mem_ledger_current();
    assert(scene->inner_result == 0 && scene->inner_trapped == 1);
    assert(scene->observed_after_inner == scene->next_ledger);
    keel_trap("outer ledger trap");
    return 99;
}

static void trap_ledger_restore_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    TrapLedgerCleanupState* state = ctx;
    ++state->calls;
    state->reason = reason;
    state->seen_before_restore = keel_mem_ledger_current();
    (void)keel_mem_ledger_swap(state->prev_ledger);
    keel_mem_ledger_release(state->expected_active);
}

static int64_t cleanup_restores_ledger_then_trap(void* arg) {
    TrapLedgerCleanupState* state = arg;
    keel_cleanup_node_t cleanup;
    state->prev_ledger = keel_mem_ledger_swap(state->expected_active);
    assert(keel_mem_ledger_current() == state->expected_active);
    keel_cleanup_push(&cleanup, KEEL_CLEANUP_KIND_DEFER, trap_ledger_restore_cleanup, state);
    keel_trap("cleanup ledger trap");
    keel_cleanup_pop(&cleanup);
    return 99;
}

static void test_trap_ledger_restoration(void) {
    int sentinel_a = 1, sentinel_b = 2, sentinel_c = 3;
    const uintptr_t ledger_a = (uintptr_t)&sentinel_a;
    const uintptr_t ledger_b = (uintptr_t)&sentinel_b;
    const uintptr_t ledger_c = (uintptr_t)&sentinel_c;
    const uintptr_t initial = keel_mem_ledger_current();
    assert(initial == 0);

    trap_ledger_retain_calls = 0;
    trap_ledger_release_calls = 0;
    trap_ledger_last_released = 0;
    keel_mem_ledger_register_lifecycle(trap_ledger_test_retain, trap_ledger_test_release);

    /* 0 -> B -> trap via keel_rt_trap_try_call and keel_rt_isolate_call */
    TrapLedgerScene zero_scene = {.next_ledger = ledger_b, .should_trap = true};
    TrapProbe probe = empty_trap_probe;
    int64_t trapped = -1;
    assert(keel_rt_trap_try_call(swap_ledger_body, &zero_scene, isolate_handler, &probe, &trapped) == 0);
    assert(trapped == 1 && probe.handler_calls == 1 && keel_mem_ledger_current() == 0);

    int64_t iso_result = -1;
    keel_trap_info_t info = {0};
    assert(!keel_rt_isolate_call(swap_ledger_body, &zero_scene, NULL, NULL, &iso_result, &info));
    assert(iso_result == 0 && info.kind == KEEL_TRAP_KIND_RUNTIME && keel_mem_ledger_current() == 0);

    /* A -> B -> trap via keel_rt_trap_try_call and keel_rt_isolate_call */
    (void)keel_mem_ledger_swap(ledger_a);
    assert(keel_mem_ledger_current() == ledger_a);
    trapped = -1;
    probe = empty_trap_probe;
    assert(keel_rt_trap_try_call(swap_ledger_body, &zero_scene, isolate_handler, &probe, &trapped) == 0);
    assert(trapped == 1 && probe.handler_calls == 1 && keel_mem_ledger_current() == ledger_a);

    iso_result = -1;
    info = (keel_trap_info_t){0};
    assert(!keel_rt_isolate_call(swap_ledger_body, &zero_scene, NULL, NULL, &iso_result, &info));
    assert(iso_result == 0 && info.kind == KEEL_TRAP_KIND_RUNTIME && keel_mem_ledger_current() == ledger_a);
    assert(trap_ledger_retain_calls == 0 && trap_ledger_release_calls == 0);

    /* A -> B -> C -> inner trap restores B, followed by outer trap restoring A */
    TrapLedgerScene nested = {
        .next_ledger = ledger_b,
        .inner_ledger = ledger_c,
        .observed_after_inner = 0,
        .inner_result = -1,
        .inner_trapped = -1,
        .inner_probe = empty_trap_probe,
    };
    iso_result = -1;
    info = (keel_trap_info_t){0};
    assert(!keel_rt_isolate_call(nested_ledger_outer_body, &nested, NULL, NULL, &iso_result, &info));
    assert(iso_result == 0 && info.kind == KEEL_TRAP_KIND_RUNTIME);
    assert(nested.inner_trapped == 1 && nested.inner_probe.handler_calls == 1);
    assert(nested.observed_after_inner == ledger_b);
    assert(keel_mem_ledger_current() == ledger_a);
    assert(trap_ledger_retain_calls == 0 && trap_ledger_release_calls == 0);

    /* Normal return preserves original success-path semantics */
    TrapLedgerScene ok_try = {.next_ledger = ledger_b, .return_value = 42, .should_trap = false};
    trapped = -1;
    probe = empty_trap_probe;
    assert(keel_rt_trap_try_call(swap_ledger_body, &ok_try, isolate_handler, &probe, &trapped) == 42);
    assert(trapped == 0 && probe.handler_calls == 0 && keel_mem_ledger_current() == ledger_b);

    TrapLedgerScene ok_iso = {.next_ledger = ledger_c, .return_value = 77, .should_trap = false};
    iso_result = -1;
    info = (keel_trap_info_t){0};
    assert(keel_rt_isolate_call(swap_ledger_body, &ok_iso, NULL, NULL, &iso_result, &info));
    assert(iso_result == 77 && keel_mem_ledger_current() == ledger_c);

    /* Cleanup restoring ledger itself leaves final state consistent without double release */
    (void)keel_mem_ledger_swap(ledger_a);
    TrapLedgerCleanupState cleanup_state = {.expected_active = ledger_b};
    iso_result = -1;
    info = (keel_trap_info_t){0};
    assert(!keel_rt_isolate_call(cleanup_restores_ledger_then_trap, &cleanup_state, NULL, NULL, &iso_result, &info));
    assert(iso_result == 0 && info.kind == KEEL_TRAP_KIND_RUNTIME);
    assert(cleanup_state.calls == 1 && cleanup_state.reason == KEEL_CLEANUP_TRAP);
    assert(cleanup_state.seen_before_restore == ledger_b);
    assert(keel_mem_ledger_current() == ledger_a);
    assert(trap_ledger_retain_calls == 0 && trap_ledger_release_calls == 1 && trap_ledger_last_released == ledger_b);

    keel_mem_ledger_register_lifecycle(NULL, NULL);
    (void)keel_mem_ledger_swap(initial);
    assert(keel_mem_ledger_current() == initial);
}

static void test_err_mgr_scope(void) {
    TrapProbe pushed = empty_trap_probe, boundary = empty_trap_probe; keel_err_mgr_push(isolate_handler, &pushed); int64_t trapped = -1;
    assert(keel_rt_trap_try_call(trap_boom, NULL, isolate_handler, &boundary, &trapped) == 0 && trapped == 1 && pushed.handler_calls == 1 && boundary.handler_calls == 0);
    keel_err_mgr_pop(); trapped = -1; assert(keel_rt_trap_try_call(trap_boom, NULL, isolate_handler, &boundary, &trapped) == 0 && trapped == 1 && pushed.handler_calls == 1 && boundary.handler_calls == 1);
}
static int nested_err_inner_calls;
static int64_t inner_depth_handler(void* ctx, const char* kind, const char* message, int64_t holding_lock) {
    (void)ctx; (void)kind;
    (void)message; (void)holding_lock; ++nested_err_inner_calls;
    return KEEL_TRAP_ISOLATE_TASK;
}
static int64_t nested_err_depth_body(void* arg) { (void)arg; keel_err_mgr_push(inner_depth_handler, NULL); return trap_boom(NULL); }

static void test_nested_err_depth_restore(void) {
    nested_err_inner_calls = 0; TrapProbe outer_probe = empty_trap_probe, boundary_probe = empty_trap_probe; keel_err_mgr_push(isolate_handler, &outer_probe); int64_t trapped = -1;
    assert(keel_rt_trap_try_call(nested_err_depth_body, NULL, isolate_handler, &boundary_probe, &trapped) == 0 && trapped == 1 &&
           nested_err_inner_calls == 1 && outer_probe.handler_calls == 0 && boundary_probe.handler_calls == 0);
    trapped = -1; assert(keel_rt_trap_try_call(trap_boom, NULL, isolate_handler, &boundary_probe, &trapped) == 0 && trapped == 1 && nested_err_inner_calls == 1 && outer_probe.handler_calls == 1); keel_err_mgr_pop();
}

#if !defined(_WIN32)
static void expect_child_exit(pid_t pid, int code) { int status = 0; assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == code); }
static int lock_probe_fd = -1;
static int64_t lock_probe_handler(void* ctx, const char* kind, const char* message, int64_t holding_lock) {
    const char byte = holding_lock ? 'L' : 'N'; const int64_t action = isolate_handler(ctx, kind, message, holding_lock); (void)!write(lock_probe_fd, &byte, 1);
    return action;
}

static void test_shared_write_lock_forces_abort(void) {
    int fds[2]; assert(pipe(fds) == 0); const pid_t pid = fork(); assert(pid >= 0);
    if (pid == 0) {
        close(fds[0]); lock_probe_fd = fds[1]; TrapProbe probe = empty_trap_probe; keel_rt_enter_shared_write_lock();
        int64_t trapped = 0; keel_rt_trap_try_call(trap_boom, NULL, lock_probe_handler, &probe, &trapped); _exit(0);
    }
    close(fds[1]); char byte = 0; assert(read(fds[0], &byte, 1) == 1 && byte == 'L');
    close(fds[0]); expect_child_exit(pid, 101);
}
static int64_t recursively_trapping_handler(void* ctx, const char* kind, const char* message, int64_t holding_lock) {
    (void)ctx; (void)kind;
    (void)message; (void)holding_lock; keel_trap("handler boom");
    return KEEL_TRAP_ISOLATE_TASK;
}

static void test_recursive_trap_handler_aborts(void) {
    const pid_t pid = fork(); assert(pid >= 0);
    if (pid == 0) { int64_t trapped = 0; keel_rt_trap_try_call(trap_boom, NULL, recursively_trapping_handler, NULL, &trapped); _exit(0); }
    expect_child_exit(pid, 101);
}
#endif
static int64_t yield_inside_isolation(void* arg) { (void)arg; keel_coro_yield(); return 42; }
static void suspend_inside_isolation_task(void* arg) {
    TrapProbe probe = empty_trap_probe; int64_t trapped = -1; assert(keel_rt_trap_try_call(yield_inside_isolation, NULL, isolate_handler, &probe, &trapped) == 42 && trapped == 0 && probe.handler_calls == 0);
    atomic_uint* completed = arg; atomic_store(completed, 1);
}
static void run_suspend_inside_isolation(void) {
    atomic_uint completed = 0; keel_local_sched_t* scheduler = keel_local_sched_create(1); assert(scheduler); assert(keel_local_sched_spawn(scheduler, suspend_inside_isolation_task, &completed) == KEEL_SPAWN_OK);
    assert(keel_local_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 5000000000)); keel_local_sched_destroy(scheduler); assert(atomic_load(&completed));
}

static void test_suspend_inside_isolation_succeeds(void) {
#if !defined(_WIN32)
    const pid_t pid = fork(); assert(pid >= 0);
    if (pid == 0) { run_suspend_inside_isolation(); _exit(0); }
    expect_child_exit(pid, 0);
#else
    run_suspend_inside_isolation();
#endif
}
enum { bump_capacity = 4096, bump_alignment = 64 };
typedef struct { unsigned char storage[bump_capacity + bump_alignment - 1]; int64_t used, limit; int allocs, destroys; } BumpState;
static void* bump_alloc(void* state, int64_t size, int64_t align) {
    BumpState* bump = state;
    if (size <= 0) size = 1;
    if (align <= 0) align = 1;
    const int64_t base = (bump->used + align - 1) / align * align;
    if (base > bump->limit || size > bump->limit - base) return NULL;
    ++bump->allocs; bump->used = base + size; const size_t padding = (bump_alignment - (uintptr_t)bump->storage % bump_alignment) % bump_alignment;
    return bump->storage + padding + base;
}
static void bump_destroy(void* state) { ++((BumpState*)state)->destroys; }
static int64_t bump_used(void* state) { return ((BumpState*)state)->used; }
static int64_t allocate_past_quota(void* arg) { (void)arg; return (int64_t)(uintptr_t)keel_arena_alloc(NULL, 4096); }

static void test_custom_mem_manager(void) {
    BumpState bump = {.limit = bump_capacity}; const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used);
    assert(handle != 0 && (handle & 1) == 1 && keel_custom_mem_mgr_used(handle) == 0); void* active = (void*)(uintptr_t)handle; keel_mem_push(active);
    assert(keel_mem_current() == active && keel_mem_has_scoped_arena()); int* numbers = keel_arena_alloc(NULL, sizeof(int) * 4); *numbers = 7; char* text = keel_rt_alloc_cstr(8);
    keel_stage_mem_trace("custom-manager-test");
    strcpy(text, "custom"); const char* joined = keel_str_concat("cu", "stom!"); assert((uintptr_t)numbers % 16 == 0 && bump.allocs == 3 && *numbers == 7 && strcmp(text, "custom") == 0 && strcmp(joined, "custom!") == 0);
    assert(keel_custom_mem_mgr_used(handle) == bump.used && keel_arena_used(active) == bump.used && keel_arena_live(active) == 0);
    const int64_t remaining = bump.limit - bump.used; assert(!keel_rt_alloc_cstr((size_t)(remaining + 1))); TrapProbe probe = empty_trap_probe; int64_t trapped = -1;
    assert(keel_rt_trap_try_call(allocate_past_quota, NULL, isolate_handler, &probe, &trapped) == 0 && trapped == 1 && probe.handler_calls == 1);
    char expected[160];
    snprintf(expected, sizeof(expected), "MemManager budget exceeded manager=custom requested_bytes=4096 used_bytes=%lld budget_bytes=unknown", (long long)bump.used);
    assert(strncmp(keel_rt_last_trap_message(), expected, strlen(expected)) == 0);
    keel_mem_pop(); assert(!keel_mem_has_scoped_arena() && keel_mem_current() != active); keel_custom_mem_mgr_destroy(handle); assert(bump.destroys == 1 && keel_custom_mem_mgr_used(handle) == -1);
    keel_custom_mem_mgr_destroy(handle); assert(bump.destroys == 1); BumpState routed = {.limit = bump_capacity}; const int64_t arena_handle = keel_custom_mem_mgr_create(&routed, bump_alloc, bump_destroy, bump_used);
    keel_arena_destroy((void*)(uintptr_t)arena_handle); assert(arena_handle != 0 && routed.destroys == 1 && keel_custom_mem_mgr_used(arena_handle) == -1);
}

static void test_custom_mem_collection_routing(void) {
    BumpState bump = {.limit = bump_capacity}; const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used); assert(handle != 0); void* active = (void*)(uintptr_t)handle;
    keel_mem_push(active); const int allocs_before = bump.allocs; int64_t bytes = keel_bytes_create(32); assert(bytes != 0 && bump.allocs > allocs_before && keel_bytes_is_arena_backed(bytes) == 1);
    assert(keel_bytes_append_str(bytes, "custom bytes") == 1 && keel_bytes_len(bytes) == 12 && memcmp(keel_bytes_data(bytes), "custom bytes", 12) == 0);
    const char* bytes_text = keel_bytes_to_str(bytes); assert(bytes_text && strcmp(bytes_text, "custom bytes") == 0); int64_t typed = keel_typed_buf_create(64, 64, 2);
    assert(typed != 0 && keel_typed_buf_is_arena_backed(typed) == 1 && keel_typed_buf_data(typed) % 64 == 0); int64_t* values = (int64_t*)(uintptr_t)keel_typed_buf_data(typed); values[0] = 11; values[1] = 22;
    keel_typed_buf_set_len(typed, 2); assert(keel_typed_buf_reserve(typed, 8) == 1 && ((int64_t*)(uintptr_t)keel_typed_buf_data(typed))[0] == 11 && ((int64_t*)(uintptr_t)keel_typed_buf_data(typed))[1] == 22);
    int64_t buf = keel_buf_new(); assert(buf != 0); keel_buf_push_str(buf, "scoped"); keel_buf_push_i64(buf, 42);
    assert(strcmp(keel_buf_as_str(buf), "scoped42") == 0); keel_buf_free(buf); keel_typed_buf_destroy(typed); keel_bytes_destroy(bytes);
    assert(bump.destroys == 0); keel_mem_pop(); keel_custom_mem_mgr_destroy(handle); assert(keel_custom_mem_mgr_used(handle) == -1);
}

static void test_custom_mem_descriptor_reuse(void) {
    BumpState bump = {.limit = bump_capacity}; const size_t baseline = keel_custom_mem_mgr_live_count();
    for (unsigned iteration = 0; iteration < 20000; ++iteration) {
        const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used); assert(handle != 0 && keel_custom_mem_mgr_live_count() == baseline + 1);
        keel_custom_mem_mgr_destroy(handle); assert(keel_custom_mem_mgr_live_count() == baseline);
    }
    int64_t handles[64];
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) { handles[i] = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used); assert(handles[i] != 0); }
    assert(keel_custom_mem_mgr_live_count() == baseline + ARRAY_COUNT(handles));
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) keel_custom_mem_mgr_destroy(handles[i]);
    assert(keel_custom_mem_mgr_live_count() == baseline);
}
#define ISOLATED_OPERATION(name, operation)                                                                                                            \
    static int64_t name(void* arg) {                                                                                                                   \
        operation;                                                                                                                                     \
        return 0;                                                                                                                                      \
    }
static void check_island_trap(keel_isolated_fn fn, void* arg, const char* message) {
    int64_t trapped = 0; keel_rt_trap_try_call(fn, arg, NULL, NULL, &trapped); assert(trapped == 1 && strcmp(keel_rt_last_trap_message(), message) == 0);
}
typedef char ChunkHeaderFitsCacheLine[(sizeof(keel_chunk_hdr_t) <= 64) ? 1 : -1];
typedef struct { keel_island_t* island; void* root; } RootUpdate;
static int64_t release_missing_foreign_borrow(void* arg) {
    (void)arg;
    keel_foreign_borrow_release(5, 17);
    return 0;
}

typedef struct {
    unsigned char storage[128 + 64];
    int64_t last_size;
    int64_t last_align;
    int calls;
    int destroys;
} RecordingCustomMem;

static void* recording_custom_alloc(void* state, int64_t size, int64_t align) {
    RecordingCustomMem* rec = state;
    ++rec->calls;
    rec->last_size = size;
    rec->last_align = align;
    if (size > 128 || align > 64) return NULL;
    const size_t padding = (64 - ((uintptr_t)rec->storage % 64)) % 64;
    return rec->storage + padding;
}

static void recording_custom_destroy(void* state) { ++((RecordingCustomMem*)state)->destroys; }
static int64_t recording_custom_used(void* state) { (void)state; return 0; }
static int64_t scoped_alloc_non_pow2_align(void* arg) {
    (void)keel_mem_scoped_alloc(arg, 16, 3);
    return 0;
}

static void test_custom_mem_size_and_align_bounds(void) {
    RecordingCustomMem rec = {0};
    const int64_t handle = keel_custom_mem_mgr_create(&rec, recording_custom_alloc,
                                                      recording_custom_destroy, recording_custom_used);
    assert(handle != 0);
    void* active = (void*)(uintptr_t)handle;

    /* Normal valid allocation preserves size and alignment. */
    void* ptr = keel_mem_scoped_alloc(active, 48, 32);
    assert(ptr != NULL && ((uintptr_t)ptr % 32) == 0);
    assert(rec.calls == 1 && rec.last_size == 48 && rec.last_align == 32);

    /* Zero size and zero alignment preserve existing defaults (8B and 16B). */
    ptr = keel_mem_scoped_alloc(active, 0, 32);
    assert(ptr != NULL && ((uintptr_t)ptr % 32) == 0);
    assert(rec.calls == 2 && rec.last_size == 8 && rec.last_align == 32);

    ptr = keel_mem_scoped_alloc(active, 24, 0);
    assert(ptr != NULL && ((uintptr_t)ptr % 16) == 0);
    assert(rec.calls == 3 && rec.last_size == 24 && rec.last_align == 16);

    ptr = keel_mem_scoped_alloc(active, 0, 0);
    assert(ptr != NULL && ((uintptr_t)ptr % 16) == 0);
    assert(rec.calls == 4 && rec.last_size == 8 && rec.last_align == 16);

    /* Invalid non-power-of-two alignment preserves existing trap without entering callback. */
    check_island_trap(scoped_alloc_non_pow2_align, active, "invalid scoped allocation alignment");
    assert(rec.calls == 4);

    keel_mem_push(active);

    /* Normal C-string allocation and SIZE_MAX rejection. */
    char* text = keel_rt_alloc_cstr(8);
    assert(text != NULL && rec.calls == 5 && rec.last_size == 9 && rec.last_align == 16);
    assert(keel_rt_alloc_cstr(SIZE_MAX) == NULL && rec.calls == 5);

#if SIZE_MAX > UINT64_C(0x7fffffffffffffff)
    /* Largest representable int64_t size reaches callback without sign truncation. */
    assert(keel_mem_scoped_alloc(active, (size_t)INT64_MAX, 64) == NULL);
    assert(rec.calls == 6 && rec.last_size == INT64_MAX && rec.last_align == 64);

    /* Unrepresentable sizes and alignments are rejected before entering callback. */
    assert(keel_mem_scoped_alloc(active, (size_t)INT64_MAX + 1u, 16) == NULL && rec.calls == 6);
    assert(keel_mem_scoped_alloc(active, SIZE_MAX, 16) == NULL && rec.calls == 6);
    assert(keel_mem_scoped_alloc(active, 16, (size_t)1u << 63) == NULL && rec.calls == 6);

    /* C-string len + 1 boundary: INT64_MAX - 1 fits, INT64_MAX overflows int64_t. */
    assert(keel_rt_alloc_cstr((size_t)INT64_MAX - 1u) == NULL);
    assert(rec.calls == 7 && rec.last_size == INT64_MAX && rec.last_align == 16);
    assert(keel_rt_alloc_cstr((size_t)INT64_MAX) == NULL && rec.calls == 7);
#endif

    keel_mem_pop();
    keel_custom_mem_mgr_destroy(handle);
    assert(rec.destroys == 1);
}

static void test_foreign_borrow_shard_survives_trap(void) {
    check_island_trap(release_missing_foreign_borrow, NULL, "no active foreign borrow for owner");
    assert(keel_foreign_borrow_acquire(5, 17, 1));
    assert(!keel_foreign_borrow_acquire(5, 17, 1));
    assert(keel_foreign_borrow_count(5, 17) == 1);
    assert(keel_foreign_borrow_count(5, 18) == 0);
    keel_foreign_borrow_release(5, 17);
    assert(keel_foreign_borrow_count(5, 17) == 0);
}

static void test_external_buffer_claim_consumed_once(void) {
    uint64_t first = kova_external_buffer_claim();
    uint64_t second = kova_external_buffer_claim();
    assert(first && second && first != second);
    assert(keel_foreign_borrow_acquire(first, 0, 1));
    assert(kova_external_buffer_take_claim(first));
    assert(!kova_external_buffer_take_claim(first));
    assert(keel_foreign_borrow_count(first, 0) == 1);
    keel_foreign_borrow_release(first, 0);
    assert(kova_external_buffer_take_claim(second));
    assert(!kova_external_buffer_take_claim(0));
}

static void unpin_source_island(void* arg) { keel_island_unpin_mut(arg, 17); }
static void read_frozen_root(void* arg) { keel_island_t* handle = arg; const unsigned char* value = keel_island_get_root(handle); assert(*value == 11); keel_island_release_frozen(handle); }
static int64_t set_foreign_island_root(void* arg) { const RootUpdate* update = (const RootUpdate*)arg; keel_island_set_root(update->island, update->root); return 0; }
ISOLATED_OPERATION(pin_island_from_other_fiber, keel_island_pin_mut((keel_island_t*)arg, 18))
ISOLATED_OPERATION(unpin_island_from_other_fiber, keel_island_unpin_mut((keel_island_t*)arg, 18))
ISOLATED_OPERATION(freeze_pinned_island, keel_island_freeze((keel_island_t*)arg))
ISOLATED_OPERATION(destroy_pinned_island, keel_island_destroy((keel_island_t*)arg))
static int64_t adopt_pinned_island(void* arg) { const Adoption* state = (const Adoption*)arg; keel_island_adopt(state->parent, state->child); return 0; }

static void test_modal_islands(void) {
    keel_mem_set_sanitize(true); keel_island_t* parent = keel_island_create(8 * KEEL_CHUNK_SIZE); keel_island_t* child = keel_island_create(4 * KEEL_CHUNK_SIZE);
    keel_island_t* source = keel_island_create(4 * KEEL_CHUNK_SIZE); assert(parent && child && source); RootUpdate foreign = {source, keel_chunk_mgr_alloc(child->chunk_mgr, sizeof(int)).ptr};
    check_island_trap(set_foreign_island_root, &foreign, "island root must belong to its island"); keel_island_pin_mut(source, 17); keel_island_pin_mut(source, 17);
    keel_managed_ref_t root = keel_chunk_mgr_alloc(source->chunk_mgr, 60 * 1024); keel_managed_ref_t later = keel_chunk_mgr_alloc(source->chunk_mgr, 60 * 1024); unsigned char* source_root = root.ptr;
    unsigned char* source_later = later.ptr; *source_root = 11; *source_later = 12; keel_island_set_root(source, source_root);
    assert(keel_island_is_pinned(source) && source->pin_depth == 2); check_island_trap(pin_island_from_other_fiber, source, "mutable island is pinned by another fiber");
    check_island_trap(unpin_island_from_other_fiber, source, "invalid mutable island unpin"); check_island_trap(freeze_pinned_island, source, "operation requires an unpinned island");
    check_island_trap(destroy_pinned_island, source, "operation requires an unpinned island"); keel_island_unpin_mut(source, 17); keel_os_thread_t resumed = start_thread(unpin_source_island, source);
    keel_os_thread_join(resumed); assert(keel_island_freeze(source) == source && keel_island_is_frozen(source) && atomic_load(&source->island_refs) == 1 && keel_island_get_root(source) == root.ptr);
    assert((keel_chunk_flags(keel_chunk_from_ptr(root.ptr)) & KEEL_CHUNK_FROZEN) && (keel_chunk_flags(keel_chunk_from_ptr(later.ptr)) & KEEL_CHUNK_FROZEN) && !keel_chunk_mgr_alloc(source->chunk_mgr, 16).ptr &&
           !keel_borrow_write_begin(root.ptr));
    assert(keel_island_import_frozen(parent, source) == root.ptr && keel_island_import_frozen(parent, source) == root.ptr && atomic_load(&source->island_refs) == 2 && parent->import_count == 1);
    keel_island_import_frozen(child, source); keel_island_t* shared = keel_island_create(KEEL_CHUNK_SIZE); keel_island_import_frozen(shared, source); keel_island_freeze(shared);
    keel_island_import_frozen(child, shared); keel_island_release_frozen(shared); assert(atomic_load(&source->island_refs) == 4); keel_managed_ref_t child_root = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    keel_managed_ref_t child_large = keel_chunk_mgr_alloc(child->chunk_mgr, 72 * 1024); keel_island_set_root(child, child_root.ptr); const uint64_t parent_id = keel_island_mgr_id(parent);
    const int64_t parent_used = keel_chunk_mgr_stats(parent->chunk_mgr).used_bytes; const int64_t child_used = keel_chunk_mgr_stats(child->chunk_mgr).used_bytes; keel_island_pin_mut(child, 22);
    Adoption adoption = {.parent = parent, .child = child}; check_island_trap(adopt_pinned_island, &adoption, "operation requires an unpinned island"); keel_island_unpin_mut(child, 22);
    assert(keel_island_adopt(parent, child) == child_root.ptr && keel_chunk_from_ptr(child_root.ptr)->mgr_id == parent_id &&
           keel_chunk_from_ptr(child_large.ptr)->mgr_id == parent_id && keel_chunk_validate(child_root) && keel_chunk_validate(child_large) &&
           keel_chunk_mgr_stats(parent->chunk_mgr).used_bytes == parent_used + child_used && parent->import_count == 2 && atomic_load(&source->island_refs) == 3);
    keel_os_thread_t reader = start_thread(read_frozen_root, keel_island_retain_frozen(source)); keel_os_thread_join(reader);
    keel_island_release_frozen(source); assert(*source_root == 11 && *source_later == 12); keel_island_destroy(parent);
    assert(!keel_chunk_validate(root) && !keel_chunk_validate(child_large) && *source_root == KEEL_MEM_POISON_BYTE &&
           *source_later == KEEL_MEM_POISON_BYTE);
    keel_mem_set_sanitize(false);
}

static void test_modal_island_retirement(void) {
    const bool sanitize_modes[] = {false, true};
    for (size_t mode = 0; mode < ARRAY_COUNT(sanitize_modes); ++mode) {
        const bool sanitize = sanitize_modes[mode]; keel_mem_set_sanitize(sanitize); keel_chunk_pool_reclaim_idle();
        const keel_chunk_pool_stats_t before = keel_global_chunk_pool_stats(); const size_t before_large = keel_global_chunk_pool_large_count(); keel_island_t* islands[256] = {0};
        for (size_t i = 0; i < ARRAY_COUNT(islands); ++i) {
            keel_island_t* island = keel_island_create(4 * KEEL_CHUNK_SIZE);
            assert(island && keel_chunk_mgr_alloc(island->chunk_mgr, 64).ptr && keel_chunk_mgr_alloc(island->chunk_mgr, 70000).ptr && keel_chunk_mgr_alloc(island->chunk_mgr, 70000).ptr); islands[i] = island;
        }
        assert(keel_global_chunk_pool_large_count() == before_large + 2 * ARRAY_COUNT(islands));
        for (size_t i = 0; i < ARRAY_COUNT(islands); ++i) keel_island_destroy(islands[i]);
        assert(keel_chunk_pool_cached_count() <= KEEL_CHUNK_POOL_CAP); assert(keel_global_chunk_pool_large_count() == before_large && checked_out_chunks() == before.checked_out);
    }
    keel_mem_set_sanitize(false); keel_chunk_pool_reclaim_idle();
}
#if !defined(_WIN32)
static void test_chunk_quarantine(void) {
    const pid_t child = fork(); assert(child >= 0);
    if (child == 0) {
        assert(setenv("KEEL_SANITIZE_QUARANTINE", "1", 1) == 0); keel_mem_set_sanitize(true); keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        assert(arena != NULL); volatile unsigned char* old = keel_chunk_mgr_alloc(arena, 16).ptr; assert(old != NULL);
        *old = 17; keel_chunk_mgr_dispose(arena); _exit(*old);
    }
    int status = 0; assert(waitpid(child, &status, 0) == child && WIFSIGNALED(status) && (WTERMSIG(status) == SIGSEGV || WTERMSIG(status) == SIGBUS));
}

static keel_arena_memory_t arena_memory(void) {
    keel_arena_memory_t stats;
    keel_mem_arena_memory(&stats);
    assert(stats.committed_bytes == stats.live_bytes + stats.cached_bytes + stats.quarantine_bytes);
    return stats;
}

static unsigned char* touch_arena_span(keel_chunk_mgr_t* manager, size_t bytes) {
    unsigned char* span = keel_chunk_mgr_alloc(manager, bytes).ptr;
    assert(span);
    memset(span, 0x51, bytes);
    return span;
}

static void churn_arena_worker(void* arg) {
    (void)arg;
    enum { epochs = 24, churn_per_epoch = 128, warm_epochs = 3 };
    const uint64_t idle_live = arena_memory().live_bytes;
    uint64_t warm_commit = 0, warm_rss = 0;
    for (unsigned epoch = 0; epoch < epochs; ++epoch) {
        for (unsigned cycle = 0; cycle < churn_per_epoch; ++cycle) {
            keel_mem_set_sanitize(false);
            keel_chunk_mgr_t* arena = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
            keel_island_t* island = keel_island_create(10 * KEEL_CHUNK_SIZE);
            assert(arena && island);
            for (unsigned i = 0; i < 12; ++i) touch_arena_span(arena, 60 * 1024);
            touch_arena_span(arena, 96 * 1024);
            unsigned char* root = touch_arena_span(island->chunk_mgr, 60 * 1024);
            for (unsigned i = 1; i < 6; ++i) touch_arena_span(island->chunk_mgr, 60 * 1024);
            touch_arena_span(island->chunk_mgr, 96 * 1024);
            keel_island_set_root(island, root);
            assert(keel_island_freeze(island) == island);
            if (cycle == 0) {
                assert(arena_memory().live_bytes == idle_live + 22 * KEEL_CHUNK_SIZE);
            }
            keel_chunk_mgr_dispose(arena);
            assert(((const unsigned char*)keel_island_get_root(island))[60 * 1024 - 1] == 0x51);
            keel_mem_set_sanitize(true);
            keel_island_release_frozen(island);
        }
        const keel_arena_memory_t sample = arena_memory();
        assert(sample.live_bytes == idle_live);
        assert(sample.cached_bytes > 0);
        assert(sample.quarantine_bytes == 8 * KEEL_CHUNK_SIZE);
#if defined(__APPLE__) || defined(__linux__)
        assert(sample.resident_bytes > 0);
#endif
        if (epoch < warm_epochs) {
            if (sample.committed_bytes > warm_commit) warm_commit = sample.committed_bytes;
            if (sample.resident_bytes > warm_rss) warm_rss = sample.resident_bytes;
        } else {
            /* Capacity is deterministic. Allow resident fluctuations from the
             * OS allocator and page accounting, including arena metadata. */
            assert(sample.committed_bytes <= warm_commit);
            assert(sample.resident_bytes <= warm_rss + 4 * 1024 * 1024);
        }
    }
}

static void test_arena_memory_plateau(void) {
    /* The runtime reads the quarantine environment once per process. */
    const pid_t child = fork();
    assert(child >= 0);
    if (child == 0) {
        assert(setenv("KEEL_SANITIZE_QUARANTINE", "1", 1) == 0);
        keel_os_thread_join(start_thread(churn_arena_worker, NULL));
        _exit(0);
    }
    expect_child_exit(child, 0);
}
#endif
#if !defined(_WIN32)
static void test_posix_wall_clock_saturation(void) {
    const int64_t max_sec = INT64_MAX / INT64_C(1000000000);
    const long max_nsec = (long)(INT64_MAX % INT64_C(1000000000));
    const time_t min_time = (time_t)((uint64_t)1 << (sizeof(time_t) * CHAR_BIT - 1));
    const time_t max_time = (time_t)(~(uint64_t)min_time);
    const bool max_sec_representable =
        (uintmax_t)(time_t)max_sec == (uintmax_t)max_sec;
    const bool max_sec_plus_one_representable =
        (uintmax_t)(time_t)(max_sec + 1) == (uintmax_t)(max_sec + 1);

    /* Pre-epoch negative seconds clamp to 0 (matching Windows). */
    assert(keel_rt_wall_timespec_to_ns((struct timespec){-1, 0}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){-1, 999999999}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){-1000, 500000000}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){min_time, 0}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){min_time, 999999999}) == 0);

    /* Epoch and normal Unix timestamps convert losslessly. */
    assert(keel_rt_wall_timespec_to_ns((struct timespec){0, 0}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){0, 1}) == 1);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){1, 234567890}) == INT64_C(1234567890));
    assert(keel_rt_wall_timespec_to_ns((struct timespec){1700000000, 123456789}) == INT64_C(1700000000123456789));

    if (max_sec_representable) {
        /* Exact INT64_MAX boundary and one nanosecond below. */
        assert(keel_rt_wall_timespec_to_ns((struct timespec){(time_t)max_sec, max_nsec - 1}) == INT64_MAX - 1);
        assert(keel_rt_wall_timespec_to_ns((struct timespec){(time_t)max_sec, max_nsec}) == INT64_MAX);

        /* Nanosecond overflow at the INT64_MAX second boundary saturates to INT64_MAX without UB. */
        assert(keel_rt_wall_timespec_to_ns((struct timespec){(time_t)max_sec, max_nsec + 1}) == INT64_MAX);
        assert(keel_rt_wall_timespec_to_ns((struct timespec){(time_t)max_sec, 999999999}) == INT64_MAX);

    }

    if (max_sec_plus_one_representable) {
        /* Seconds beyond INT64_MAX / 1e9 saturate to INT64_MAX without UB. */
        assert(keel_rt_wall_timespec_to_ns((struct timespec){(time_t)(max_sec + 1), 0}) == INT64_MAX);
    }
    assert(keel_rt_wall_timespec_to_ns((struct timespec){max_time, 0}) == INT64_MAX);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){max_time, 999999999}) == INT64_MAX);

    /* Non-canonical tv_nsec values never trigger signed integer overflow. */
    assert(keel_rt_wall_timespec_to_ns((struct timespec){0, -1}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){1, -1}) == INT64_C(999999999));
    assert(keel_rt_wall_timespec_to_ns((struct timespec){0, LONG_MIN}) == 0);
    assert(keel_rt_wall_timespec_to_ns((struct timespec){max_time, LONG_MAX}) == INT64_MAX);
}
#endif

static void test_json_string_runs(void) {
    char text[24]; const int64_t address = (int64_t)(uintptr_t)text;
    for (size_t pos = 0; pos < ARRAY_COUNT(text) - 1; ++pos) {
        for (int byte = 0; byte < 128; ++byte) {
            memset(text, 'a', sizeof(text)); text[ARRAY_COUNT(text) - 1] = '"'; text[pos] = (char)byte;
            const int64_t expected = byte < 0x20 ? -2 : (int64_t)(byte == '"' || byte == '\\' ? pos : ARRAY_COUNT(text) - 1); assert(keel_json_scan_string_run(address, ARRAY_COUNT(text), 0) == expected);
        }
    }
    memset(text, 'a', sizeof(text)); text[7] = (char)0xc3; text[8] = (char)0xa9; text[9] = '"';
    assert(keel_json_scan_string_run(address, ARRAY_COUNT(text), 0) == 9); text[8] = 'x'; assert(keel_json_scan_string_run(address, ARRAY_COUNT(text), 0) == -2);
    memset(text, 'a', sizeof(text)); assert(keel_json_scan_string_run(address, ARRAY_COUNT(text), 0) == -1);
}

typedef struct {
    atomic_bool stop;
} TrackStressControl;

static void track_stress_releaser(void* arg) {
    TrackStressControl* ctrl = arg;
    uint64_t seq = 1;
    while (!atomic_load_explicit(&ctrl->stop, memory_order_acquire)) {
        keel_alloc_track_domain_release((const void*)(uintptr_t)(0x1000u + (seq & 63u)), KEEL_ALLOC_TRACK_CHUNK);
        seq += 1;
    }
}

static void track_stress_transferer(void* arg) {
    TrackStressControl* ctrl = arg;
    uint64_t seq = 1;
    while (!atomic_load_explicit(&ctrl->stop, memory_order_acquire)) {
        keel_alloc_track_domain_transfer((const void*)(uintptr_t)(0x1000u + (seq & 63u)), KEEL_ALLOC_TRACK_CHUNK);
        seq += 1;
    }
}

static void test_domain_allocation_tracker_concurrent_destroy(void) {
    set_track_alloc_env("all");
    TrackStressControl ctrl = {.stop = false};
    keel_os_thread_t workers[2];
    workers[0] = start_thread(track_stress_releaser, &ctrl);
    workers[1] = start_thread(track_stress_transferer, &ctrl);
    for (int i = 0; i < 1200; ++i) {
        int64_t td = keel_std_test_domain_create((uint64_t)(i + 1));
        assert(td != 0);
        const void* res = (const void*)(uintptr_t)(0x1000u + ((uint64_t)i & 63u));
        keel_alloc_track_domain_record(res, KEEL_ALLOC_TRACK_CHUNK, 64);
        keel_alloc_track_domain_release(res, KEEL_ALLOC_TRACK_CHUNK);
        keel_std_test_domain_destroy(td);
    }
    atomic_store_explicit(&ctrl.stop, true, memory_order_release);
    join_threads(workers, ARRAY_COUNT(workers));
    set_track_alloc_env(NULL);
    keel_alloc_track_disable();
    keel_alloc_track_reset();
}

typedef struct {
    int64_t budget;
    int64_t size;
    int64_t alignment;
} IslandRootArgs;

extern uintptr_t keel_island_create_root(int64_t budget, int64_t size, int64_t alignment);

static int64_t call_island_create_root(void* arg) {
    const IslandRootArgs* a = arg;
    return (int64_t)keel_island_create_root(a->budget, a->size, a->alignment);
}

static void test_island_create_root_invalid_args_no_leak(void) {
    const size_t baseline_chunks = checked_out_chunks();
    const struct {
        IslandRootArgs args;
        const char* expected_msg;
    } cases[] = {
        {{65536, 64, 3}, "invalid scoped allocation alignment"},
        {{65536, 64, 0}, "island root allocation failed"},
        {{65536, -1, 8}, "island root allocation failed"},
    };
    for (int round = 0; round < 16; ++round) {
        for (size_t i = 0; i < ARRAY_COUNT(cases); ++i) {
            IslandRootArgs args = cases[i].args;
            keel_trap_info_t trap = {0};
            bool ok = keel_rt_isolate_call(call_island_create_root, &args, NULL, NULL, NULL, &trap);
            assert(!ok);
            assert(trap.message != NULL && strcmp(trap.message, cases[i].expected_msg) == 0);
        }
    }
    assert(checked_out_chunks() == baseline_chunks);
}

enum {
    SCOPE_POOL_CLASS0_BYTES = 65536 + 16,
    SCOPE_POOL_CLASS1_BYTES = 262144 + 16,
    /* Class 1 global limit is 24 MiB => floor(24 MiB / 262160) = 95 global
     * blocks, plus 1 main-thread TLS slot = 96 blocks to saturate global. */
    SCOPE_POOL_CLASS1_GLOBAL_CAP_COUNT = (24 << 20) / (262144 + 16)
};

typedef struct {
    void* buf;
    int disposed;
} ScopePoolTestBlock;

static void scope_pool_test_dispose(int64_t root, int64_t address, int64_t bytes) {
    (void)address;
    (void)bytes;
    ScopePoolTestBlock* blk = (ScopePoolTestBlock*)(uintptr_t)root;
    assert(blk != NULL);
    blk->disposed += 1;
    free(blk->buf);
    blk->buf = NULL;
}

static void scope_pool_test_init_block(ScopePoolTestBlock* blk) {
    blk->buf = malloc(64);
    assert(blk->buf != NULL);
    blk->disposed = 0;
}

typedef struct {
    keel_chunk_mgr_t* arena;
    ScopePoolTestBlock block;
    int destroyed;
} TlsScopeArenaReleaseCtx;

static void tls_destroy_release_scope_arena(void* cell) {
    TlsScopeArenaReleaseCtx* ctx = (TlsScopeArenaReleaseCtx*)cell;
    ctx->destroyed += 1;
    if (ctx->arena) {
        keel_arena_destroy(ctx->arena);
        ctx->arena = NULL;
    }
    if (ctx->block.buf) {
        keel_scope_pool_release(
            0, (int64_t)(uintptr_t)ctx->block.buf,
            (int64_t)(uintptr_t)&ctx->block, scope_pool_test_dispose);
    }
}

typedef struct {
    ScopePoolTestBlock warm;
    TlsScopeArenaReleaseCtx tls_ctx;
    int warm_pool;
} TlsScopeArenaWorkerArg;

static void tls_scope_arena_worker(void* raw) {
    TlsScopeArenaWorkerArg* arg = (TlsScopeArenaWorkerArg*)raw;
    if (arg->warm_pool) {
        scope_pool_test_init_block(&arg->warm);
        keel_scope_pool_release(
            0, (int64_t)(uintptr_t)arg->warm.buf,
            (int64_t)(uintptr_t)&arg->warm, scope_pool_test_dispose);
    }

    arg->tls_ctx.arena = keel_arena_create(2 * KEEL_CHUNK_SIZE);
    assert(arg->tls_ctx.arena != NULL);
    assert(keel_arena_alloc(arg->tls_ctx.arena, 128) != NULL);
    scope_pool_test_init_block(&arg->tls_ctx.block);
    arg->tls_ctx.destroyed = 0;
    keel_tls_register(&arg->tls_ctx, tls_destroy_release_scope_arena);
}

typedef struct {
    ScopePoolTestBlock block;
    atomic_uint ready, leave;
} ScopePoolCounts;

static void pool_count_worker(void* raw) {
    ScopePoolCounts* ctx = raw;
    assert(!keel_scope_pool_acquire(0));
    int64_t addr = (int64_t)(uintptr_t)ctx->block.buf;
    for (unsigned i = 0; i <= 1000; ++i) {
        keel_scope_pool_release(0, addr, (int64_t)(uintptr_t)&ctx->block, scope_pool_test_dispose);
        if (i < 1000) assert(keel_scope_pool_acquire(0) == addr);
    }
    atomic_store(&ctx->ready, 1);
    while (!atomic_load(&ctx->leave)) keel_wait_spin_yield();
}

static void test_scope_pool_counts(void) {
    keel_chunk_pool_drain_all();
    int64_t hits = keel_scope_pool_stat(1), misses = keel_scope_pool_stat(2);
    ScopePoolCounts ctx[4] = {0};
    keel_os_thread_t workers[4];
    for (unsigned i = 0; i < 4; ++i) {
        scope_pool_test_init_block(&ctx[i].block);
        workers[i] = start_thread(pool_count_worker, &ctx[i]);
    }
    for (unsigned i = 0; i < 4; ++i)
        while (!atomic_load(&ctx[i].ready)) keel_wait_spin_yield();
    assert(keel_scope_pool_stat(1) == hits + 4000 && keel_scope_pool_stat(2) == misses + 4);
    assert(keel_scope_pool_stat(4) == 4 * SCOPE_POOL_CLASS0_BYTES);
    for (unsigned i = 0; i < 4; ++i) atomic_store(&ctx[i].leave, 1);
    keel_chunk_pool_drain_all(); // Race migration to global shards.
    for (unsigned i = 0; i < 4; ++i) {
        keel_os_thread_join(workers[i]);
        assert(ctx[i].block.disposed == 1);
    }
    assert(keel_scope_pool_stat(1) == hits + 4000 && keel_scope_pool_stat(2) == misses + 4);
    assert(!keel_scope_pool_stat(0) && !keel_scope_pool_stat(4) && !keel_scope_pool_stat(5));
}

static void test_tls_destructor_releases_scope_arena(void) {
    keel_chunk_pool_drain_all();
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);
    const size_t baseline_chunks = checked_out_chunks();

    /* Warm worker: pool_local() initialized before thread teardown. */
    TlsScopeArenaWorkerArg warm = {0};
    warm.warm_pool = 1;
    keel_os_thread_t warm_worker = start_thread(tls_scope_arena_worker, &warm);
    keel_os_thread_join(warm_worker);

    assert(warm.tls_ctx.destroyed == 1);
    assert(warm.tls_ctx.arena == NULL);
    assert(keel_scope_pool_stat(4) == 0);
    assert(checked_out_chunks() == baseline_chunks);

    keel_chunk_pool_drain_all();
    assert(warm.warm.disposed == 1);
    assert(warm.tls_ctx.block.disposed == 1);
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);

    /* Cold worker: first keel_scope_pool_release happens inside TLS destructor. */
    TlsScopeArenaWorkerArg cold = {0};
    cold.warm_pool = 0;
    keel_os_thread_t cold_worker = start_thread(tls_scope_arena_worker, &cold);
    keel_os_thread_join(cold_worker);

    assert(cold.tls_ctx.destroyed == 1);
    assert(cold.tls_ctx.arena == NULL);
    assert(keel_scope_pool_stat(4) == 0);
    assert(checked_out_chunks() == baseline_chunks);

    keel_chunk_pool_drain_all();
    assert(cold.tls_ctx.block.disposed == 1);
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);
}

typedef struct {
    ScopePoolTestBlock primary;
    ScopePoolTestBlock reentrant;
    int64_t tls_bytes_after_reentrant;
    int reentrant_disposed_immediately;
} PoolExitDisposeHookCtx;

static void scope_pool_exit_reentrant_dispose(int64_t root, int64_t address, int64_t bytes) {
    PoolExitDisposeHookCtx* ctx = (PoolExitDisposeHookCtx*)(uintptr_t)root;
    scope_pool_test_dispose((int64_t)(uintptr_t)&ctx->primary, address, bytes);
    keel_scope_pool_release(
        1, (int64_t)(uintptr_t)ctx->reentrant.buf,
        (int64_t)(uintptr_t)&ctx->reentrant, scope_pool_test_dispose);
    ctx->tls_bytes_after_reentrant = keel_scope_pool_stat(4);
    ctx->reentrant_disposed_immediately = ctx->reentrant.disposed;
}

static void pool_exit_dispose_hook_worker(void* raw) {
    PoolExitDisposeHookCtx* ctx = (PoolExitDisposeHookCtx*)raw;
    scope_pool_test_init_block(&ctx->primary);
    scope_pool_test_init_block(&ctx->reentrant);
    keel_scope_pool_release(
        1, (int64_t)(uintptr_t)ctx->primary.buf,
        (int64_t)(uintptr_t)ctx, scope_pool_exit_reentrant_dispose);
}

static void test_scope_pool_release_during_pool_exit_dispose(void) {
    keel_chunk_pool_drain_all();
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);

    /* Fill global class-1 shard (24 MiB) plus 1 main-thread class-1 TLS slot
     * so worker exit must dispose its cached block directly instead of
     * migrating it to the global shard. */
    ScopePoolTestBlock fillers[SCOPE_POOL_CLASS1_GLOBAL_CAP_COUNT + 1] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(fillers); ++i) {
        scope_pool_test_init_block(&fillers[i]);
        keel_scope_pool_release(
            1, (int64_t)(uintptr_t)fillers[i].buf,
            (int64_t)(uintptr_t)&fillers[i], scope_pool_test_dispose);
    }
    assert(keel_scope_pool_stat(5) == (int64_t)SCOPE_POOL_CLASS1_GLOBAL_CAP_COUNT * SCOPE_POOL_CLASS1_BYTES);
    const int64_t main_tls_bytes = keel_scope_pool_stat(4);

    PoolExitDisposeHookCtx ctx = {0};
    keel_os_thread_t worker = start_thread(pool_exit_dispose_hook_worker, &ctx);
    keel_os_thread_join(worker);

    assert(ctx.primary.disposed == 1);
    assert(ctx.reentrant.disposed == 1);
    assert(ctx.reentrant_disposed_immediately == 1);
    assert(ctx.tls_bytes_after_reentrant == main_tls_bytes);
    assert(keel_scope_pool_stat(4) == main_tls_bytes);

    keel_chunk_pool_drain_all();
    for (size_t i = 0; i < ARRAY_COUNT(fillers); ++i) assert(fillers[i].disposed == 1);
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);
}

#if !defined(_WIN32)
typedef struct {
    pthread_key_t late_key;
    pthread_key_t early_key;
    int self_cell;
    int child_cell;
    int post_drain_cell;
    int early_cell;
    int self_destroys;
    int child_destroys;
    int post_drain_destroys;
    int early_destroys;
    int late_key_passes;
} TlsOrderCtx;

static void tls_destroy_child(void* cell) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)((char*)cell - offsetof(TlsOrderCtx, child_cell));
    ctx->child_destroys += 1;
}

static void tls_destroy_post_drain(void* cell) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)((char*)cell - offsetof(TlsOrderCtx, post_drain_cell));
    ctx->post_drain_destroys += 1;
}

static void tls_destroy_early_cell(void* cell) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)((char*)cell - offsetof(TlsOrderCtx, early_cell));
    ctx->early_destroys += 1;
}

static void tls_destroy_self(void* cell) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)((char*)cell - offsetof(TlsOrderCtx, self_cell));
    ctx->self_destroys += 1;
    /* Re-registering the same cell during drain must be suppressed. */
    keel_tls_register(&ctx->self_cell, tls_destroy_self);
    /* Registering a brand-new cell during drain runs once in the same drain. */
    keel_tls_register(&ctx->child_cell, tls_destroy_child);
}

static void early_pthread_key_dtor(void* raw) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)raw;
    keel_tls_register(&ctx->early_cell, tls_destroy_early_cell);
}

#ifndef PTHREAD_DESTRUCTOR_ITERATIONS
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif

static void late_pthread_key_dtor(void* raw) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)raw;
    ctx->late_key_passes += 1;
    if (ctx->late_key_passes >= 2) {
        /* Passes 2..PTHREAD_DESTRUCTOR_ITERATIONS: tls_drain has finished and
         * marked drained=true. Re-registering an old cell or a new cell must
         * NOT re-arm tls_key even on the final destructor pass. */
        keel_tls_register(&ctx->self_cell, tls_destroy_self);
        keel_tls_register(&ctx->post_drain_cell, tls_destroy_post_drain);
    }
    if (ctx->late_key_passes < PTHREAD_DESTRUCTOR_ITERATIONS) {
        /* Re-arm this external key through the final POSIX destructor pass so
         * pass PTHREAD_DESTRUCTOR_ITERATIONS also verifies tombstone persistence. */
        assert(pthread_setspecific(ctx->late_key, ctx) == 0);
    }
}

static void tls_order_worker(void* raw) {
    TlsOrderCtx* ctx = (TlsOrderCtx*)raw;
    assert(pthread_setspecific(ctx->early_key, ctx) == 0);
    keel_tls_register(&ctx->self_cell, tls_destroy_self);
    assert(pthread_setspecific(ctx->late_key, ctx) == 0);
}

static void test_tls_teardown_one_shot_and_key_ordering(void) {
    TlsOrderCtx ctx = {0};
    assert(pthread_key_create(&ctx.early_key, early_pthread_key_dtor) == 0);
    assert(pthread_key_create(&ctx.late_key, late_pthread_key_dtor) == 0);

    keel_os_thread_t worker = start_thread(tls_order_worker, &ctx);
    keel_os_thread_join(worker);

    assert(ctx.late_key_passes == PTHREAD_DESTRUCTOR_ITERATIONS);
    assert(ctx.self_destroys == 1);
    assert(ctx.child_destroys == 1);
    assert(ctx.post_drain_destroys == 0);
    assert(ctx.early_destroys <= 1);

    assert(pthread_key_delete(ctx.late_key) == 0);
    assert(pthread_key_delete(ctx.early_key) == 0);
}

typedef struct {
    pthread_key_t late_key;
    ScopePoolTestBlock warm;
    ScopePoolTestBlock post_exit;
    int64_t cls;
    int passes;
    int64_t tls_bytes_after_post_exit;
    int64_t global_bytes_before_post_exit;
    int64_t global_bytes_after_post_exit;
    int post_exit_disposed_immediately;
} PostPoolExitCtx;

static void post_pool_exit_key_dtor(void* raw) {
    PostPoolExitCtx* ctx = (PostPoolExitCtx*)raw;
    ctx->passes += 1;
    if (ctx->passes == 1) {
        /* Re-arm for pass 2 so pass 2 runs strictly after pool_key's pool_exit. */
        assert(pthread_setspecific(ctx->late_key, ctx) == 0);
        return;
    }
    ctx->global_bytes_before_post_exit = keel_scope_pool_stat(5);
    keel_scope_pool_release(
        ctx->cls, (int64_t)(uintptr_t)ctx->post_exit.buf,
        (int64_t)(uintptr_t)&ctx->post_exit, scope_pool_test_dispose);
    ctx->tls_bytes_after_post_exit = keel_scope_pool_stat(4);
    ctx->global_bytes_after_post_exit = keel_scope_pool_stat(5);
    ctx->post_exit_disposed_immediately = ctx->post_exit.disposed;
}

static void post_pool_exit_worker(void* raw) {
    PostPoolExitCtx* ctx = (PostPoolExitCtx*)raw;
    scope_pool_test_init_block(&ctx->warm);
    scope_pool_test_init_block(&ctx->post_exit);
    keel_scope_pool_release(
        ctx->cls, (int64_t)(uintptr_t)ctx->warm.buf,
        (int64_t)(uintptr_t)&ctx->warm, scope_pool_test_dispose);
    assert(pthread_setspecific(ctx->late_key, ctx) == 0);
}

static void test_scope_pool_release_after_pool_key_exit(void) {
    /* Case A: global shard has room -> post-exit release publishes to global
     * shard without allocating a new thread-local cache. */
    keel_chunk_pool_drain_all();
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);

    PostPoolExitCtx ctx_global = {0};
    ctx_global.cls = 0;
    assert(pthread_key_create(&ctx_global.late_key, post_pool_exit_key_dtor) == 0);
    keel_os_thread_t w1 = start_thread(post_pool_exit_worker, &ctx_global);
    keel_os_thread_join(w1);
    assert(pthread_key_delete(ctx_global.late_key) == 0);

    assert(ctx_global.passes == 2);
    assert(ctx_global.tls_bytes_after_post_exit == 0);
    assert(ctx_global.global_bytes_after_post_exit == ctx_global.global_bytes_before_post_exit + SCOPE_POOL_CLASS0_BYTES);
    assert(ctx_global.post_exit_disposed_immediately == 0);
    assert(keel_scope_pool_stat(4) == 0);

    keel_chunk_pool_drain_all();
    assert(ctx_global.warm.disposed == 1);
    assert(ctx_global.post_exit.disposed == 1);
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);

    /* Case B: global class-1 shard is full -> post-exit release falls through
     * to direct disposal without recreating a TLS cache or leaking. */
    ScopePoolTestBlock fillers[SCOPE_POOL_CLASS1_GLOBAL_CAP_COUNT + 1] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(fillers); ++i) {
        scope_pool_test_init_block(&fillers[i]);
        keel_scope_pool_release(
            1, (int64_t)(uintptr_t)fillers[i].buf,
            (int64_t)(uintptr_t)&fillers[i], scope_pool_test_dispose);
    }
    assert(keel_scope_pool_stat(5) == (int64_t)SCOPE_POOL_CLASS1_GLOBAL_CAP_COUNT * SCOPE_POOL_CLASS1_BYTES);
    const int64_t main_tls_bytes = keel_scope_pool_stat(4);

    PostPoolExitCtx ctx_direct = {0};
    ctx_direct.cls = 1;
    assert(pthread_key_create(&ctx_direct.late_key, post_pool_exit_key_dtor) == 0);
    keel_os_thread_t w2 = start_thread(post_pool_exit_worker, &ctx_direct);
    keel_os_thread_join(w2);
    assert(pthread_key_delete(ctx_direct.late_key) == 0);

    assert(ctx_direct.passes == 2);
    assert(ctx_direct.tls_bytes_after_post_exit == main_tls_bytes);
    assert(ctx_direct.post_exit_disposed_immediately == 1);
    assert(ctx_direct.warm.disposed == 1);
    assert(ctx_direct.post_exit.disposed == 1);
    assert(keel_scope_pool_stat(4) == main_tls_bytes);

    keel_chunk_pool_drain_all();
    for (size_t i = 0; i < ARRAY_COUNT(fillers); ++i) assert(fillers[i].disposed == 1);
    assert(keel_scope_pool_stat(0) == 0);
    assert(keel_scope_pool_stat(4) == 0);
    assert(keel_scope_pool_stat(5) == 0);
}

typedef struct {
    ScopePoolTestBlock block;
    int pipe_fd;
} MainExitTlsPoolCtx;

static void main_exit_pipe_dispose(int64_t root, int64_t address, int64_t bytes) {
    MainExitTlsPoolCtx* ctx = (MainExitTlsPoolCtx*)(uintptr_t)root;
    scope_pool_test_dispose((int64_t)(uintptr_t)&ctx->block, address, bytes);
    const char marker = 'D';
    const ssize_t n = write(ctx->pipe_fd, &marker, 1);
    (void)n;
}

static void main_exit_tls_dtor(void* cell) {
    MainExitTlsPoolCtx* ctx = (MainExitTlsPoolCtx*)cell;
    keel_scope_pool_release(
        0, (int64_t)(uintptr_t)ctx->block.buf,
        (int64_t)(uintptr_t)ctx, main_exit_pipe_dispose);
}

static void test_main_thread_exit_drains_tls_scope_pool_release(void) {
    keel_chunk_pool_drain_all();
    int fds[2];
    assert(pipe(fds) == 0);
    const pid_t pid = fork();
    assert(pid >= 0);
    if (pid == 0) {
        close(fds[0]);
        static MainExitTlsPoolCtx ctx;
        scope_pool_test_init_block(&ctx.block);
        ctx.pipe_fd = fds[1];
        keel_tls_register(&ctx, main_exit_tls_dtor);
        keel_rt_domain_shutdown();
        exit(0);
    }
    close(fds[1]);
    expect_child_exit(pid, 0);
    char marker = 0;
    assert(read(fds[0], &marker, 1) == 1);
    assert(marker == 'D');
    close(fds[0]);
}
#endif


extern void* kova_core_track_storage_for_domain(intptr_t domain);
extern void kova_core_release_track_storage_for_domain(intptr_t domain);
extern void kova_core_track_domains_lock(void);
extern void kova_core_track_domains_unlock(void);
extern int64_t kova_core_track_domain_storage_count(void);
extern void* kova_core_track_domain_storage_at(int64_t index);

static void test_domain_allocation_tracker_array_and_fastpath(void) {
    assert(kova_core_track_domain_storage_count() == 0);
    assert(kova_core_track_domain_storage_at(0) == NULL);
    assert(kova_core_track_domain_storage_at(-1) == NULL);

    /* Lock-free fast path when D == 0. */
    for (uintptr_t i = 0; i < 1024; ++i) {
        keel_alloc_track_domain_release((const void*)(0x80000u + i), KEEL_ALLOC_TRACK_CHUNK);
        keel_alloc_track_domain_transfer((const void*)(0x80000u + i), KEEL_ALLOC_TRACK_CHUNK);
    }

    /* D = 64 domains: verify stable storage addresses, O(1) indexing, and swap-remove. */
    enum { D = 64 };
    int keys[D];
    void* storages[D];
    kova_core_track_domains_lock();
    for (int i = 0; i < D; ++i) {
        storages[i] = kova_core_track_storage_for_domain((intptr_t)&keys[i]);
        assert(storages[i] != NULL);
    }
    assert(kova_core_track_domain_storage_count() == D);
    for (int i = 0; i < D; ++i) {
        assert(kova_core_track_domain_storage_at(i) == storages[i]);
        assert(kova_core_track_storage_for_domain((intptr_t)&keys[i]) == storages[i]);
    }
    assert(kova_core_track_domain_storage_at(D) == NULL);
    kova_core_track_domains_unlock();

    /* Remove middle, first, and tail elements to exercise swap-remove. */
    kova_core_release_track_storage_for_domain((intptr_t)&keys[D / 2]);
    assert(kova_core_track_domain_storage_count() == D - 1);
    kova_core_release_track_storage_for_domain((intptr_t)&keys[0]);
    assert(kova_core_track_domain_storage_count() == D - 2);
    kova_core_release_track_storage_for_domain((intptr_t)&keys[D - 1]);
    assert(kova_core_track_domain_storage_count() == D - 3);

    /* Remaining domains keep identical storage addresses. */
    kova_core_track_domains_lock();
    for (int i = 1; i < D - 1; ++i) {
        if (i == D / 2) continue;
        assert(kova_core_track_storage_for_domain((intptr_t)&keys[i]) == storages[i]);
    }
    kova_core_track_domains_unlock();

    /* Clean up remaining domains. */
    for (int i = 1; i < D - 1; ++i) {
        if (i == D / 2) continue;
        kova_core_release_track_storage_for_domain((intptr_t)&keys[i]);
    }
    assert(kova_core_track_domain_storage_count() == 0);
    assert(kova_core_track_domain_storage_at(0) == NULL);
}

int main(void) {
    static void (*const tests[])(void) = {
        test_runtime_core_native_layout, test_domain_allocation_tracker_array_and_fastpath,
#if defined(_WIN32)
        test_other_fiber_exit_preserves_cache,
#else
        test_chunk_quarantine, test_arena_memory_plateau,
#endif
        test_thread_exit_with_cached_and_live_arenas, test_atomic_budget, test_budget_ledger_rolls_back_ancestors,
        test_exhausted_scopes_leave_domain_capacity,
        test_domain_shutdown, test_concurrent_allocator_audit, test_fatal_packet,
        test_fatal_emission, test_private_arena_reuse, test_private_arena_promotion,
        test_private_arena_thread_caches, test_cross_thread_arena_sharing, test_private_retirement_race,
        test_chunk_and_budget_race, test_chunk_watermark_and_freeze, test_chunk_pool_idle_reclaim,
        test_scoped_strings, test_json_string_runs, test_coroutine_scoped_arena_churn,
        test_scoped_string_scalar_helpers, test_scoped_byte_alignment, test_scoped_string_buffers,
        test_os_task_inherited_arena, test_nested_callback_context,
        test_shared_root_string, test_borrowed_string_slice_cstr_boundaries, test_manual_clock_and_audit, test_allocation_sites_and_audit_json,
        test_allocation_tracking_environment, test_tracking_only_domain_destroy, test_domain_resource_tracking, test_public_test_domain_frame_binding,
        test_deterministic_sim_replay, test_decision_log_canonical_hash, test_fuzz_replay_and_bench_percentiles,
        test_trap_isolation, test_nested_trap_isolation, test_trap_ledger_restoration,
        test_err_mgr_scope, test_nested_err_depth_restore,
#if !defined(_WIN32)
        test_posix_wall_clock_saturation, test_shared_write_lock_forces_abort, test_recursive_trap_handler_aborts,
#endif
        test_suspend_inside_isolation_succeeds, test_custom_mem_manager, test_custom_mem_collection_routing,
        test_custom_mem_descriptor_reuse, test_custom_mem_size_and_align_bounds, test_foreign_borrow_shard_survives_trap,
        test_external_buffer_claim_consumed_once, test_modal_islands, test_modal_island_retirement,
        test_domain_allocation_tracker_concurrent_destroy, test_island_create_root_invalid_args_no_leak,
        test_scope_pool_counts, test_tls_destructor_releases_scope_arena, test_scope_pool_release_during_pool_exit_dispose,
#if !defined(_WIN32)
        test_tls_teardown_one_shot_and_key_ordering, test_scope_pool_release_after_pool_key_exit,
        test_main_thread_exit_drains_tls_scope_pool_release,
#endif
    };
    for (size_t i = 0; i < ARRAY_COUNT(tests); ++i) tests[i]();
    return 0;
}
