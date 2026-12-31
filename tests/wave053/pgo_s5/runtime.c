/* Exercise the same native slow hooks that update the process counters. */
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <kova/runtime/kova_obs.h>
#include <kova/runtime/rt_stackless.h>

extern uint64_t keel_monotonic_now_ns(void);

static void resume(void *handle) {
    (void)handle;
    (void)keel_sl_sleep_arm(1000000000);
}

static uint64_t elapsed;
static void destroy(void *handle) {
    (void)handle;
    uint64_t begin = keel_monotonic_now_ns();
    do {
        elapsed = keel_monotonic_now_ns() - begin;
    } while (elapsed < 1000000);
}

static void *entry(void *arg) { return arg; }

static void test_legacy_drop(void) {
    const uint8_t run[16] = {1};
    assert(kova_obs_ring_init(1, run));
    assert(kova_obs_ring_acquire_worker(1));
    keel_sl_sched_t *sched = keel_sl_sched_create_local(1);
    void (*handle[])(void *) = {resume, destroy};
    assert(sched && keel_sl_sched_spawn(sched, entry, handle) == 0);
    assert(!keel_sl_sched_wait_idle(sched, (int64_t)keel_monotonic_now_ns() + 10000000));
    assert(!elapsed);
    keel_sl_sched_destroy(sched);
    assert(elapsed);
    kova_obs_record_t records[64];
    kova_obs_decoded_snapshot_t snapshot = {.slots = records, .capacity = 64};
    assert(kova_obs_ring_read_worker_snapshot(1, &snapshot));
    uint32_t loc = kova_obs_pc_to_loc_rva((uintptr_t)destroy);
    assert(loc);
    unsigned ends = 0;
    for (size_t i = 0; i < snapshot.count; ++i) {
        if (records[i].event_kind == KOVA_OBS_EV_POLL_END && records[i].loc_id == loc) {
            assert(records[i].arg0 >= elapsed);
            ++ends;
        }
    }
    assert(ends == 1);
    kova_obs_ring_shutdown();
}

typedef void (*sink_t)(uint32_t, uint32_t, uint32_t, uint64_t);
extern void kova_pgo_slow_install(sink_t);
extern int64_t kova_pgo_site_enter(uint32_t, uint32_t);
extern void kova_pgo_site_leave(int64_t);
extern void kova_sl_perf_suspend(void);
extern void kova_sl_perf_fallback(void);
extern uintptr_t kova_arena_create_budget(int64_t);
extern uintptr_t kova_arena_alloc_aligned(uintptr_t, size_t, size_t);
extern void kova_arena_destroy_mgr(uintptr_t);
extern int64_t keel_cold_err_new(const char*, const char*, uint32_t);
extern void keel_cold_err_free(int64_t);

static uint64_t counts[8], unknown;
static void record(uint32_t site, uint32_t role, uint32_t field, uint64_t amount) {
    assert(field < 8 && amount == 1);
    if (site == UINT32_MAX) {
        assert(role == 0 && field == 3);
        ++unknown;
        return;
    }
    if (field == 0 || field == 1 || field == 5) {
        assert(site == 23 && role == 8);
    } else if (field == 2 || field == 6) {
        assert(site == 42 && role == 9);
    } else {
        assert(site == 0xfedcba98 && role == (field == 7 ? 1 : 6));
    }
    counts[field] += amount;
}

int main(void) {
    test_legacy_drop();
    assert(kova_pgo_site_enter(0, 1) == 0);
    uintptr_t arena = kova_arena_create_budget(128 * 65536);
    assert(arena);
    kova_pgo_slow_install(record);
    kova_sl_perf_suspend();
    int64_t init = kova_pgo_site_enter(0xfedcba98, 1);
    kova_pgo_site_leave(init);
    int64_t resume = kova_pgo_site_enter(0xfedcba98, 6);
    kova_sl_perf_suspend();
    int64_t alloc = kova_pgo_site_enter(23, 8);
    assert(kova_arena_alloc_aligned(arena, 50000, 8));
    assert(kova_arena_alloc_aligned(arena, 50000, 8));
    kova_sl_perf_suspend(); /* Wrong role must not fall through to resume. */
    int64_t error = kova_pgo_site_enter(42, 9);
    int64_t cold = keel_cold_err_new("sample", "detail", 42);
    assert(cold);
    keel_cold_err_free(cold);
    kova_pgo_site_leave(error);
    assert(kova_arena_alloc_aligned(arena, 70000, 8));
    kova_pgo_site_leave(alloc);
    kova_sl_perf_fallback();
    kova_pgo_site_leave(resume);
    kova_sl_perf_suspend();

    assert(unknown == 3);
    for (int i = 0; i < 8; ++i) assert(counts[i] == (i == 5 ? 3u : 1u));
    /* Complete a one-function workload with distinct opportunities. */
    alloc = kova_pgo_site_enter(23, 8);
    for (int i = 0; i < 40; ++i) assert(kova_arena_alloc_aligned(arena, 50000, 8));
    for (int i = 0; i < 19; ++i) assert(kova_arena_alloc_aligned(arena, 70000, 8));
    for (int i = 0; i < 1938; ++i) assert(kova_arena_alloc_aligned(arena, 8, 8));
    kova_pgo_site_leave(alloc);
    for (int i = 1; i < 1000; ++i) {
        error = kova_pgo_site_enter(42, 9);
        kova_pgo_site_leave(error);
        init = kova_pgo_site_enter(0xfedcba98, 1);
        kova_pgo_site_leave(init);
        resume = kova_pgo_site_enter(0xfedcba98, 6);
        if (i < 500) kova_sl_perf_suspend();
        if (i < 10) kova_sl_perf_fallback();
        kova_pgo_site_leave(resume);
    }
    kova_pgo_slow_install(NULL);
    kova_sl_perf_suspend();
    kova_arena_destroy_mgr(arena);
    assert(unknown == 3);
    assert(counts[5] == 2000 && counts[6] == 1000 && counts[7] == 1000);
    for (int i = 0; i < 8; ++i)
        for (unsigned shift = 0; shift < 64; shift += 8)
            assert(putchar((int)((counts[i] >> shift) & 255)) != EOF);
    return 0;
}
