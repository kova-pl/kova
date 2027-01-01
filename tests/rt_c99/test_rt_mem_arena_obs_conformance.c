/* KOV-175: ArenaIsland & FrozenIsland Honest Memory Attribution Conformance Suite.
 *
 * Covers:
 *   0. 1 GiB metadata budget (<= 512 KiB) & zero fast-path tax verification
 *   1. Scenario 1: Normal bounded live retention (not flagged as leak)
 *   2. Scenario 2: Long-lived intentional retention (FrozenIsland / pinned / DMA)
 *   3. Scenario 3: Generation & slot reuse (pool ABA + mark/rewind reset)
 *   4. Scenario 4: Cross-domain / cross-manager handoff (adopt + tracker transfer)
 *   5. Scenario 5: Missed/dropped release event (obs ring drop, tracker drop,
 *                  sampling gap, StackDepot overflow -> strictly UNCERTAIN)
 *   6. 90%/10% mixed allocation Top-1 grow_stack_id leak-site hit test
 *   7. Strict safety invariant: NEVER auto-reclaim / auto-free suspect resources
 */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "../../runtime/native/rt_mem_internal.h"
#include "kova/runtime/kova_obs.h"
#include "kova/runtime/kova_obs_v3.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_obs_stub.h"
#include "kova/runtime/rt_test.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#include <intrin.h>
#define TEST_NOINLINE __declspec(noinline)
#define TEST_BARRIER() _ReadWriteBarrier()
#else
#define TEST_NOINLINE __attribute__((noinline))
#define TEST_BARRIER() __atomic_signal_fence(__ATOMIC_SEQ_CST)
#endif

typedef char check_hdr_size[sizeof(keel_chunk_hdr_t) == 48 ? 1 : -1];
typedef char check_birth_size[sizeof(keel_chunk_birth_t) == 16 ? 1 : -1];
typedef char check_site_attr_size[sizeof(kova_arena_site_attribution_t) == 40 ? 1 : -1];
typedef char check_report_size[sizeof(kova_arena_attribution_report_t) == 176 ? 1 : -1];

typedef struct {
    uint64_t chunk;
    int64_t used_bytes;
} test_chunk_mark_t;

extern test_chunk_mark_t keel_chunk_mgr_mark(keel_chunk_mgr_t* mgr);
extern bool keel_chunk_mgr_rewind(keel_chunk_mgr_t* mgr, test_chunk_mark_t saved);

static void check(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "FAIL: %s\n", message);
    abort();
}

static volatile unsigned site_marker;

typedef keel_managed_ref_t (*test_alloc_site_fn)(keel_chunk_mgr_t*, size_t);

static TEST_NOINLINE keel_managed_ref_t alloc_chunk_at_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, bytes);
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t run_site_loop(test_alloc_site_fn site, keel_chunk_mgr_t* mgr,
                                                      size_t bytes, unsigned count,
                                                      keel_managed_ref_t* out_refs) {
    keel_managed_ref_t last = {0};
    for (volatile unsigned i = 0; i < count; ++i) {
        last = site(mgr, bytes);
        check(last.ptr != NULL, "site loop allocation succeeds");
        if (out_refs) out_refs[i] = last;
        TEST_BARRIER();
    }
    return last;
}

static TEST_NOINLINE keel_managed_ref_t bounded_live_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 1;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t intentional_snapshot_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 2;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t aba_site_a(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 3;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t aba_site_b(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 4;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t rewind_temp_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 5;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t rewind_fresh_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 6;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t handoff_child_site(keel_chunk_mgr_t* mgr, size_t bytes) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, bytes);
    site_marker = 7;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t mixed_90pct_leak_site(keel_chunk_mgr_t* mgr) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, 64);
    site_marker = 90;
    TEST_BARRIER();
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t mixed_10pct_benign_site(keel_chunk_mgr_t* mgr) {
    keel_managed_ref_t ref = alloc_chunk_at_site(mgr, 64);
    site_marker = 10;
    TEST_BARRIER();
    return ref;
}

static void check_valid_stack_id(uint32_t stack_id, const char* msg) {
    uint64_t pcs[KEEL_MEM_PC_DEPTH] = {0};
    check(stack_id > 0 && stack_id <= KEEL_MEM_PC_SLOTS, msg);
    check(keel_mem_pc_lookup(stack_id, pcs) && pcs[0] != 0, msg);
}

static void test_metadata_budget_and_fast_path_zero_tax(void) {
    /* Defensive API boundary checks: NULL and destroyed managers fail cleanly. */
    kova_arena_attribution_report_t invalid_rep = {0};
    check(!kova_mem_arena_census(NULL, &invalid_rep, NULL, 0), "NULL arena census returns false");
    check(!kova_mem_island_census(NULL, &invalid_rep, NULL, 0), "NULL island census returns false");
    kova_mem_attribution_classify(NULL, KEEL_CHUNK_SIZE, 0, 0, 0);
    {
        keel_chunk_mgr_t* dead = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        check(dead != NULL, "create manager for destroyed-census negative check");
        keel_chunk_mgr_destroy(dead);
        check(!kova_mem_arena_census(dead, &invalid_rep, NULL, 0),
              "destroyed manager census returns false without hanging");
        keel_chunk_mgr_dispose(dead);
    }

    const uint64_t per_chunk = kova_mem_obs_per_chunk_metadata_bytes();
    const uint64_t meta_1gib = kova_mem_obs_metadata_bytes_1gib();
    check(per_chunk == 26, "per-chunk metadata is 16B birth + 2B offset + 8B bump/logical bounds");
    check(meta_1gib <= 512ULL * 1024ULL, "1 GiB resident metadata overhead must be <= 512 KiB");

    const keel_mem_obs_mode_t modes[] = {KEEL_MEM_OBS_OFF, KEEL_MEM_CENSUS, KEEL_MEM_SAFE_RECLAIM};
    int64_t expected_used = -1;
    int64_t expected_live = -1;

    for (size_t m = 0; m < sizeof(modes) / sizeof(modes[0]); ++m) {
        keel_mem_set_obs_mode(modes[m]);
        const uint32_t depot_before = kova_mem_obs_depot_used();
        keel_island_t* island = keel_island_create(4 * KEEL_CHUNK_SIZE);
        check(island != NULL, "create ArenaIsland for fast-path zero-tax test");

        /* 768 * 64B = 49,152B fits entirely inside the initial 64 KiB chunk (pure fast path). */
        keel_managed_ref_t last = {0};
        for (unsigned i = 0; i < 768; ++i) {
            last = keel_chunk_mgr_alloc(island->chunk_mgr, 64);
            check(last.ptr != NULL, "fast-path within-chunk allocation succeeds");
            ((unsigned char*)last.ptr)[0] = (unsigned char)(i & 0xffu);
        }
        keel_chunk_mgr_stats_t st = keel_chunk_mgr_stats(island->chunk_mgr);
        if (expected_used < 0) {
            expected_used = st.used_bytes;
            expected_live = st.live_objects;
        } else {
            check(st.used_bytes == expected_used && st.live_objects == expected_live,
                  "fast-path logical accounting is identical across obs modes");
        }
        keel_chunk_birth_t birth = {0};
        check(!keel_mem_chunk_birth(last, &birth),
              "fast-path allocations write zero birth records");
        check(kova_mem_obs_depot_used() == depot_before,
              "fast-path allocations consume zero StackDepot slots");

        kova_arena_attribution_report_t report = {0};
        check(kova_mem_island_census(island, &report, NULL, 0), "census succeeds on fast-path island");
        check(report.total_chunks == 1 && report.observed_chunks == 0,
              "fast-path island has zero slow-path growth samples");
        check(report.metadata_bytes_1gib == meta_1gib && report.metadata_bytes_this == per_chunk,
              "census reports exact metadata overhead");
        check(!report.is_confirmed_leak && !report.is_reclamation_license,
              "fast-path census is strictly diagnostic");

        keel_island_destroy(island);
    }
    fprintf(stdout, "[PASS] test_metadata_budget_and_fast_path_zero_tax (1GiB_meta=%" PRIu64 "B <= 524288B, per_chunk=%" PRIu64 "B)\n",
            meta_1gib, per_chunk);
}

static void test_scenario_1_normal_bounded_live_retention(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    keel_island_t* island = keel_island_create(16 * KEEL_CHUNK_SIZE);
    check(island != NULL, "create ArenaIsland for Scenario 1");

    keel_managed_ref_t refs[5] = {{0}};
    unsigned char* payloads[5] = {0};
    (void)run_site_loop(bounded_live_site, island->chunk_mgr, 60 * 1024, 5, refs);
    for (unsigned i = 0; i < 5; ++i) {
        payloads[i] = (unsigned char*)refs[i].ptr;
        payloads[i][0] = (unsigned char)(0x10u + i);
        payloads[i][60 * 1024 - 1] = (unsigned char)(0x80u + i);
    }

    kova_arena_attribution_report_t report = {0};
    kova_arena_site_attribution_t sites[8] = {{0}};
    check(kova_mem_island_census(island, &report, sites, 8), "Scenario 1 census succeeds");
    kova_mem_attribution_classify(&report, 12 * KEEL_CHUNK_SIZE, 0, 0, 0);

    check(report.owner_mgr_id == island->mgr_id, "Scenario 1 owner matches island");
    check(report.island_mode == KEEL_ISLAND_LOCAL_MUT && report.frozen_refs == 0,
          "Scenario 1 reports mutable island");
    check(report.total_chunks == 5 && report.observed_chunks == 4 && report.unattributed_chunks == 1,
          "Scenario 1 counts 1 initial + 4 observed growth chunks");
    check(report.committed_chunk_bytes == 5 * KEEL_CHUNK_SIZE,
          "Scenario 1 committed bytes match 5 chunks");
    check(report.attributed_bytes == 4 * KEEL_CHUNK_SIZE && report.unattributed_bytes == KEEL_CHUNK_SIZE,
          "Scenario 1 separates attributed growth bytes from initial chunk");
    check(report.sampling_stride_bytes == KEEL_CHUNK_SIZE && report.sampling_rate_ppm == 800000u,
          "Scenario 1 reports honest sampling stride and rate (800,000 ppm)");
    check(report.metadata_bytes_this == 5 * kova_mem_obs_per_chunk_metadata_bytes(),
          "Scenario 1 reports exact metadata cost");
    check_valid_stack_id(report.top_grow_stack_id, "Scenario 1 resolves top grow_stack_id");
    check(report.top_site_bytes == 4 * KEEL_CHUNK_SIZE, "Scenario 1 attributes all 4 growth chunks to site");
    check(report.retention_class == KOVA_ARENA_RETENTION_BOUNDED_LIVE,
          "Scenario 1 classifies legitimate bounded live retention as BOUNDED_LIVE");
    check(!report.is_confirmed_leak && !report.is_reclamation_license,
          "Scenario 1 never flags leak or authorizes reclaim");

    /* Bounded with observed resets even above threshold must still be BOUNDED_LIVE. */
    kova_mem_attribution_classify(&report, 4 * KEEL_CHUNK_SIZE, 3, 0, 0);
    check(report.retention_class == KOVA_ARENA_RETENTION_BOUNDED_LIVE && !report.is_confirmed_leak,
          "Scenario 1 with observed resets remains BOUNDED_LIVE");

    for (unsigned i = 0; i < 5; ++i) {
        check(payloads[i][0] == (unsigned char)(0x10u + i) &&
                  payloads[i][60 * 1024 - 1] == (unsigned char)(0x80u + i),
              "Scenario 1 payloads remain untouched");
    }
    keel_island_destroy(island);
    fprintf(stdout, "[PASS] Scenario 1: Normal bounded live retention (class=BOUNDED_LIVE, rate=%u ppm)\n",
            report.sampling_rate_ppm);
}

static void test_scenario_2_long_lived_intentional_retention(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    const uint64_t threshold = 4 * KEEL_CHUNK_SIZE;

    /* 2a. FrozenIsland long-lived snapshot exceeding threshold with multiple holders + import. */
    keel_island_t* snapshot = keel_island_create(16 * KEEL_CHUNK_SIZE);
    check(snapshot != NULL, "create snapshot island");
    keel_managed_ref_t snap_refs[8] = {{0}};
    (void)run_site_loop(intentional_snapshot_site, snapshot->chunk_mgr, 60 * 1024, 8, snap_refs);
    keel_managed_ref_t root_ref = snap_refs[0];
    keel_managed_ref_t growth_ref = snap_refs[7];
    unsigned char* root_bytes = (unsigned char*)root_ref.ptr;
    root_bytes[0] = 0xca;
    keel_chunk_birth_t pre_freeze_birth = {0};
    check(keel_mem_chunk_birth(growth_ref, &pre_freeze_birth), "capture birth before freeze");
    keel_island_set_root(snapshot, root_ref.ptr);
    check(keel_island_freeze(snapshot) == snapshot, "freeze snapshot into FrozenIsland");
    check(keel_island_retain_frozen(snapshot) == snapshot, "retain second frozen handle");

    keel_island_t* consumer = keel_island_create(2 * KEEL_CHUNK_SIZE);
    check(consumer != NULL && keel_island_import_frozen(consumer, snapshot) == root_ref.ptr,
          "import FrozenIsland into consumer island");

    kova_arena_attribution_report_t direct_frozen_rep = {0};
    check(kova_mem_arena_census(snapshot->chunk_mgr, &direct_frozen_rep, NULL, 0),
          "direct arena census on FrozenIsland chunk_mgr succeeds");
    check(direct_frozen_rep.island_mode == KEEL_ISLAND_FROZEN_RO &&
              direct_frozen_rep.retention_class == KOVA_ARENA_RETENTION_INTENTIONAL_FROZEN &&
              direct_frozen_rep.observed_chunks + direct_frozen_rep.unattributed_chunks == direct_frozen_rep.total_chunks,
          "direct arena census on FrozenIsland sets INTENTIONAL_FROZEN immediately and partitions chunks cleanly");

    kova_arena_attribution_report_t frozen_rep = {0};
    kova_arena_site_attribution_t sites[8] = {{0}};
    check(kova_mem_island_census(snapshot, &frozen_rep, sites, 8), "census FrozenIsland");
    kova_mem_attribution_classify(&frozen_rep, threshold, 0, 0, 0);
    check(frozen_rep.island_mode == KEEL_ISLAND_FROZEN_RO && frozen_rep.frozen_refs == 3,
          "FrozenIsland reports frozen mode and exact refcount 3");
    check(frozen_rep.committed_chunk_bytes == 8 * KEEL_CHUNK_SIZE &&
              frozen_rep.committed_chunk_bytes >= threshold,
          "FrozenIsland exceeds growth threshold");
    check(frozen_rep.top_grow_stack_id == pre_freeze_birth.pc_stack_id,
          "FrozenIsland preserves grow_stack_id across freeze");
    check(frozen_rep.retention_class == KOVA_ARENA_RETENTION_INTENTIONAL_FROZEN,
          "Scenario 2a distinguishes FrozenIsland as INTENTIONAL_FROZEN");
    check(!frozen_rep.is_confirmed_leak && !frozen_rep.is_reclamation_license,
          "Scenario 2a never flags FrozenIsland as leak or reclaims");

    kova_arena_attribution_report_t consumer_rep = {0};
    check(kova_mem_island_census(consumer, &consumer_rep, NULL, 0), "census consumer island");
    check(consumer_rep.imported_frozen_count == 1, "consumer island reports 1 frozen import");

    /* 2b. Fiber-pinned ArenaIsland and DMA-pinned arena exceeding threshold -> INTENTIONAL_PINNED. */
    keel_island_t* pinned = keel_island_create(12 * KEEL_CHUNK_SIZE);
    check(pinned != NULL, "create pinned ArenaIsland");
    for (unsigned i = 0; i < 6; ++i) {
        check(intentional_snapshot_site(pinned->chunk_mgr, 60 * 1024).ptr != NULL, "grow pinned island");
    }
    keel_island_pin_mut(pinned, 901);
    kova_arena_attribution_report_t pinned_rep = {0};
    check(kova_mem_island_census(pinned, &pinned_rep, NULL, 0), "census pinned island");
    kova_mem_attribution_classify(&pinned_rep, threshold, 0, 0, 0);
    check(pinned_rep.pin_depth == 1 &&
              pinned_rep.retention_class == KOVA_ARENA_RETENTION_INTENTIONAL_PINNED &&
              !pinned_rep.is_confirmed_leak && !pinned_rep.is_reclamation_license,
          "Scenario 2b classifies fiber-pinned island as INTENTIONAL_PINNED");

    keel_chunk_mgr_t* dma_arena = keel_chunk_mgr_create(12 * KEEL_CHUNK_SIZE);
    check(dma_arena != NULL, "create DMA-pinned arena");
    void* dma_ptr = NULL;
    for (unsigned i = 0; i < 6; ++i) {
        keel_managed_ref_t ref = intentional_snapshot_site(dma_arena, 60 * 1024);
        check(ref.ptr != NULL, "grow DMA arena");
        if (i == 3) dma_ptr = ref.ptr;
    }
    check(kova_arena_dma_pin(dma_arena, dma_ptr), "pin growth chunk for DMA");
    kova_arena_attribution_report_t dma_rep = {0};
    check(kova_mem_arena_census(dma_arena, &dma_rep, NULL, 0), "census DMA-pinned arena");
    kova_mem_attribution_classify(&dma_rep, threshold, 0, 0, 0);
    check(dma_rep.total_chunks == 6 && dma_rep.active_borrows == 1,
          "Scenario 2b census includes detached DMA-pinned chunk");
    check(dma_rep.retention_class == KOVA_ARENA_RETENTION_INTENTIONAL_PINNED &&
              !dma_rep.is_confirmed_leak && !dma_rep.is_reclamation_license,
          "Scenario 2b classifies DMA-pinned arena as INTENTIONAL_PINNED");

    /* 2c. Contrast: Unbounded unpinned mutable arena exceeding threshold with 0 resets -> SUSPECT_GROWTH. */
    keel_chunk_mgr_t* unbounded = keel_chunk_mgr_create(12 * KEEL_CHUNK_SIZE);
    check(unbounded != NULL, "create unbounded contrast arena");
    for (unsigned i = 0; i < 6; ++i) {
        check(intentional_snapshot_site(unbounded, 60 * 1024).ptr != NULL, "grow unbounded arena");
    }
    kova_arena_attribution_report_t unbounded_rep = {0};
    check(kova_mem_arena_census(unbounded, &unbounded_rep, NULL, 0), "census unbounded arena");
    kova_mem_attribution_classify(&unbounded_rep, threshold, 0, 0, 0);
    check(unbounded_rep.retention_class == KOVA_ARENA_RETENTION_SUSPECT_GROWTH,
          "Scenario 2c distinguishes unbounded growth as SUSPECT_GROWTH");
    check(!unbounded_rep.is_confirmed_leak && !unbounded_rep.is_reclamation_license,
          "Scenario 2c suspect growth is still diagnostic-only (no auto-reclaim)");

    check(root_bytes[0] == 0xca, "FrozenIsland root payload remains intact");
    keel_chunk_mgr_dispose(unbounded);
    check(kova_arena_dma_unpin(dma_arena, dma_ptr), "unpin DMA chunk");
    keel_chunk_mgr_dispose(dma_arena);
    keel_island_unpin_mut(pinned, 901);
    keel_island_destroy(pinned);
    keel_island_destroy(consumer);
    keel_island_release_frozen(snapshot);
    keel_island_release_frozen(snapshot);
    fprintf(stdout, "[PASS] Scenario 2: Long-lived intentional retention (FROZEN/PINNED vs SUSPECT_GROWTH)\n");
}

static void test_scenario_3_generation_and_slot_reuse(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    keel_chunk_pool_reclaim_idle();

    /* 3a. Pool slot reuse / ABA across managers. */
    keel_chunk_mgr_t* mgr_a = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
    check(mgr_a != NULL, "create Manager A");
    const uint64_t id_a = mgr_a->mgr_id;
    const uint64_t gen_a = mgr_a->generation;
    check(aba_site_a(mgr_a, 60 * 1024).ptr != NULL, "fill Manager A initial chunk");
    keel_managed_ref_t ref_a = aba_site_a(mgr_a, 60 * 1024);
    check(ref_a.ptr != NULL, "grow Manager A chunk at site A");
    keel_chunk_birth_t birth_a = {0};
    check(keel_mem_chunk_birth(ref_a, &birth_a) && birth_a.origin_mgr_id == id_a,
          "record Manager A birth before disposal");
    const uint32_t site_a_id = birth_a.pc_stack_id;
    check_valid_stack_id(site_a_id, "site A stack ID valid");
    keel_chunk_hdr_t* chunk_a_base = keel_chunk_from_ptr(ref_a.ptr);
    keel_chunk_mgr_dispose(mgr_a);

    /* Allocate Manager B from the same thread cache to exercise physical chunk reuse. */
    keel_chunk_mgr_t* mgr_b = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
    check(mgr_b != NULL && mgr_b->generation > gen_a, "Manager B gets strictly newer generation");
    keel_managed_ref_t b_init = aba_site_b(mgr_b, 60 * 1024);
    keel_managed_ref_t b_grow = aba_site_b(mgr_b, 60 * 1024);
    check(b_init.ptr != NULL && b_grow.ptr != NULL, "allocate Manager B chunks");
    check(keel_chunk_from_ptr(b_init.ptr) == chunk_a_base ||
              keel_chunk_from_ptr(b_grow.ptr) == chunk_a_base,
          "Scenario 3a exercises physical chunk slot reuse");

    /* Stale ref from Manager A must be rejected by both validate and birth lookup! */
    keel_chunk_birth_t stale_birth = {0};
    check(!keel_chunk_validate(ref_a) && !keel_mem_chunk_birth(ref_a, &stale_birth),
          "Scenario 3a rejects stale ABA ref after slot reuse");

    keel_chunk_birth_t birth_b = {0};
    check(keel_mem_chunk_birth(b_grow, &birth_b) && birth_b.origin_mgr_id == mgr_b->mgr_id,
          "Manager B growth records Manager B origin");
    const uint32_t site_b_id = birth_b.pc_stack_id;
    check(site_b_id != site_a_id, "site A and site B produce distinct grow_stack_ids");

    kova_arena_attribution_report_t rep_b = {0};
    kova_arena_site_attribution_t sites_b[8] = {{0}};
    check(kova_mem_arena_census(mgr_b, &rep_b, sites_b, 8), "census Manager B after reuse");
    check(rep_b.owner_mgr_id == mgr_b->mgr_id && rep_b.generation == mgr_b->generation,
          "Scenario 3a reports Manager B identity");
    check(rep_b.top_grow_stack_id == site_b_id && rep_b.transferred_chunks == 0,
          "Scenario 3a attributes reused slot solely to Manager B site B");
    for (uint32_t i = 0; i < rep_b.site_count; ++i) {
        check(sites_b[i].origin_mgr_id != id_a && sites_b[i].grow_stack_id != site_a_id,
              "Scenario 3a has zero false attribution to stale Manager A / site A");
    }
    keel_chunk_mgr_dispose(mgr_b);

    /* 3b. In-place arena mark/rewind reset clears retired growth chunks and attribution. */
    keel_chunk_mgr_t* mgr_c = keel_chunk_mgr_create(8 * KEEL_CHUNK_SIZE);
    check(mgr_c != NULL, "create Manager C for mark/rewind");
    check(keel_chunk_mgr_alloc(mgr_c, 60 * 1024).ptr != NULL, "fill Manager C initial chunk");
    test_chunk_mark_t mark = keel_chunk_mgr_mark(mgr_c);
    check(mark.chunk != 0, "capture arena mark");

    keel_managed_ref_t temp_refs[3] = {{0}};
    keel_managed_ref_t temp_ref = run_site_loop(rewind_temp_site, mgr_c, 60 * 1024, 3, temp_refs);
    keel_chunk_birth_t temp_birth = {0};
    check(keel_mem_chunk_birth(temp_ref, &temp_birth), "temporary chunk has birth before rewind");
    const uint32_t temp_site_id = temp_birth.pc_stack_id;

    check(keel_chunk_mgr_rewind(mgr_c, mark), "rewind arena to mark");
    check(!keel_chunk_validate(temp_ref) && !keel_mem_chunk_birth(temp_ref, &stale_birth),
          "Scenario 3b rejects rewound-away chunk refs");

    kova_arena_attribution_report_t post_rewind = {0};
    check(kova_mem_arena_census(mgr_c, &post_rewind, NULL, 0), "census after rewind");
    check(post_rewind.total_chunks == 1 && post_rewind.observed_chunks == 0 &&
              post_rewind.top_grow_stack_id == 0,
          "Scenario 3b clears retired temp chunks from attribution after rewind");

    keel_managed_ref_t fresh_refs[2] = {{0}};
    keel_managed_ref_t fresh2 = run_site_loop(rewind_fresh_site, mgr_c, 60 * 1024, 2, fresh_refs);
    keel_chunk_birth_t fresh_birth = {0};
    check(keel_mem_chunk_birth(fresh2, &fresh_birth), "fresh chunk records new birth");
    check(fresh_birth.pc_stack_id != temp_site_id, "fresh site differs from rewound temp site");

    kova_arena_attribution_report_t rep_c = {0};
    kova_arena_site_attribution_t sites_c[8] = {{0}};
    check(kova_mem_arena_census(mgr_c, &rep_c, sites_c, 8), "census Manager C after fresh growth");
    kova_mem_attribution_classify(&rep_c, 2 * KEEL_CHUNK_SIZE, 1, 0, 0);
    check(rep_c.top_grow_stack_id == fresh_birth.pc_stack_id &&
              rep_c.retention_class == KOVA_ARENA_RETENTION_BOUNDED_LIVE,
          "Scenario 3b attributes post-rewind growth cleanly to fresh site");
    for (uint32_t i = 0; i < rep_c.site_count; ++i) {
        check(sites_c[i].grow_stack_id != temp_site_id,
              "Scenario 3b retains zero stale attribution to rewound site");
    }
    keel_chunk_mgr_dispose(mgr_c);
    fprintf(stdout, "[PASS] Scenario 3: Generation/slot reuse (ABA + mark/rewind clean)\n");
}

typedef struct {
    keel_island_t* parent;
    keel_island_t* child;
    void* expected_root;
} HandoffArgs;

static void run_cross_worker_adopt(void* ctx) {
    HandoffArgs* args = ctx;
    check(keel_island_adopt(args->parent, args->child) == args->expected_root,
          "cross-worker island adoption transfers child root cleanly");
}

static void test_scenario_4_cross_domain_and_cross_manager_handoff(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    keel_alloc_track_disable();
    keel_alloc_track_reset();

    keel_test_domain_t td = {0};
    keel_test_domain_init(&td, 175);
    check(keel_alloc_track_enable("all"), "enable allocation tracker for Scenario 4");

    keel_context_frame_t* frame = keel_current_frame();
    keel_domain_t* prev_domain = frame->domain;
    frame->domain = &td.domain;

    keel_island_t* parent = keel_island_create(12 * KEEL_CHUNK_SIZE);
    keel_island_t* child = keel_island_create(6 * KEEL_CHUNK_SIZE);
    check(parent != NULL && child != NULL, "create parent and child islands for Scenario 4");
    const uint64_t parent_id = parent->mgr_id;
    const uint64_t child_id = child->mgr_id;

    keel_managed_ref_t child_refs[4] = {{0}};
    (void)run_site_loop(handoff_child_site, child->chunk_mgr, 60 * 1024, 4, child_refs);
    keel_managed_ref_t child_g3 = child_refs[3];
    keel_chunk_birth_t child_birth = {0};
    check(keel_mem_chunk_birth(child_g3, &child_birth) && child_birth.origin_mgr_id == child_id,
          "child growth records child origin_mgr_id");
    const uint32_t child_site_id = child_birth.pc_stack_id;
    keel_island_set_root(child, child_g3.ptr);

    /* Transfer ownership on a separate carrier worker thread. */
    HandoffArgs args = {parent, child, child_g3.ptr};
    keel_ws_sched_t* sched = keel_ws_sched_create(1, 1);
    check(sched != NULL &&
              keel_ws_sched_spawn(sched, run_cross_worker_adopt, &args) == KEEL_SPAWN_OK &&
              keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + UINT64_C(5000000000)),
          "complete cross-worker island adoption");
    keel_ws_sched_destroy(sched);

    check(keel_island_freeze(parent) == parent, "freeze parent island after adoption");

    kova_arena_attribution_report_t report = {0};
    kova_arena_site_attribution_t sites[8] = {{0}};
    check(kova_mem_island_census(parent, &report, sites, 8), "census parent island after handoff");
    kova_mem_attribution_classify(&report, 2 * KEEL_CHUNK_SIZE, 0, 0, 0);

    check(report.owner_mgr_id == parent_id, "Scenario 4 updates current owner to parent");
    check(report.transferred_chunks == 3 && report.transferred_bytes == 3 * KEEL_CHUNK_SIZE,
          "Scenario 4 accounts all 3 adopted growth chunks as transferred");
    check(report.top_grow_stack_id == child_site_id,
          "Scenario 4 preserves child grow_stack_id across adoption & freeze");
    check(report.retention_class == KOVA_ARENA_RETENTION_INTENTIONAL_FROZEN &&
              !report.is_confirmed_leak && !report.is_reclamation_license,
          "Scenario 4 classifies frozen handed-off island honestly");

    bool found_adopted_site = false;
    for (uint32_t i = 0; i < report.site_count; ++i) {
        if (sites[i].grow_stack_id == child_site_id && sites[i].origin_mgr_id == child_id) {
            check(sites[i].chunk_count == 3 && sites[i].transferred_chunks == 3 &&
                      sites[i].committed_bytes == 3 * KEEL_CHUNK_SIZE,
                  "Scenario 4 site bucket preserves child origin_mgr_id and transferred count");
            found_adopted_site = true;
        }
    }
    check(found_adopted_site, "Scenario 4 exposes adopted site provenance");

    char json[16384] = {0};
    size_t len = keel_test_domain_audit_json(&td, json, sizeof(json));
    check(len > 0 && len < sizeof(json) && strstr(json, "\"transferred\":true") != NULL,
          "Scenario 4 domain audit JSON records cross-worker ownership transfer");

    keel_alloc_track_disable();
    keel_island_release_frozen(parent);

    memset(json, 0, sizeof(json));
    len = keel_test_domain_audit_json(&td, json, sizeof(json));
    check(len > 0 && len < sizeof(json) && strstr(json, "\"clean\":true") != NULL,
          "Scenario 4 releases all transferred resources cleanly");

    keel_alloc_track_reset();
    frame->domain = prev_domain;
    keel_domain_shutdown(&td.domain);
    fprintf(stdout, "[PASS] Scenario 4: Cross-domain/cross-manager handoff (transferred_chunks=%u)\n",
            report.transferred_chunks);
}

static void test_scenario_5_missed_or_dropped_release_event(void) {
    const uint64_t threshold = 4 * KEEL_CHUNK_SIZE;
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);

    /* 5a. Real kova_obs_ring overflow producing dropped release events -> UNCERTAIN. */
    kova_obs_ring_test_reset();
    check(kova_obs_ring_init(175, NULL), "init obs ring for Scenario 5a");
    const kova_obs_ring_header_t* hdr = kova_obs_ring_acquire_worker(0);
    check(hdr != NULL && hdr->slot_count > 0, "acquire obs ring worker 0");
    /* A full segment rotates to a spare. Pin the reader epoch to prevent
     * collector recycling and exhaust even the maximum 16-segment pool. */
    kova_obs_reader_t* reader = NULL;
    check(!kova_obs_reader_acquire(&reader), "pin obs reader for Scenario 5a");
    const unsigned emit_count = hdr->slot_count * 16u + 32u;
    for (unsigned i = 0; i < emit_count; ++i) {
        kova_obs_emit(KOVA_OBS_EV_ARENA_RELEASE_OS, 0, i, 0, 175, KEEL_CHUNK_SIZE);
    }
    const uint64_t ring_dropped = hdr->dropped_events;
    kova_obs_reader_release(reader);
    check(ring_dropped > 0, "obs ring recorded real dropped release events");

    keel_chunk_mgr_t* arena_ring_gap = keel_chunk_mgr_create(12 * KEEL_CHUNK_SIZE);
    check(arena_ring_gap != NULL, "create arena for Scenario 5a");
    for (unsigned i = 0; i < 6; ++i) {
        check(bounded_live_site(arena_ring_gap, 60 * 1024).ptr != NULL, "grow arena in Scenario 5a");
    }
    kova_arena_attribution_report_t rep_5a = {0};
    check(kova_mem_arena_census(arena_ring_gap, &rep_5a, NULL, 0), "census Scenario 5a arena");
    kova_mem_attribution_classify(&rep_5a, threshold, 0, ring_dropped, 0);
    check(rep_5a.dropped_release_events == ring_dropped, "Scenario 5a records dropped release count");
    check((rep_5a.uncertainty_flags & KOVA_ARENA_UNCERTAINTY_MISSING_RELEASE) != 0,
          "Scenario 5a flags MISSING_RELEASE uncertainty");
    check(rep_5a.retention_class == KOVA_ARENA_RETENTION_UNCERTAIN,
          "Scenario 5a MUST report UNCERTAIN when release events were dropped");
    check(!rep_5a.is_confirmed_leak && !rep_5a.is_reclamation_license,
          "Scenario 5a NEVER asserts confirmed leak or auto-reclaims");
    keel_chunk_mgr_dispose(arena_ring_gap);
    kova_obs_ring_test_reset();

    /* 5b. Allocation tracker saturation (dropped/unattributed_count > 0) -> UNCERTAIN. */
    keel_alloc_track_disable();
    keel_alloc_track_reset();
    check(keel_alloc_track_enable("chunk"), "enable chunk tracker for Scenario 5b");
    for (uint64_t i = 0; i <= (uint64_t)KEEL_ALLOC_TRACK_CAP; ++i) {
        keel_alloc_track_record(0x500000ULL + i, 1, KEEL_ALLOC_TRACK_CHUNK, KEEL_CHUNK_SIZE, 1);
    }
    keel_alloc_track_summary_t tr_summary = {0};
    keel_alloc_track_snapshot(&tr_summary, NULL, 0);
    check(tr_summary.unattributed_count == 1, "Scenario 5b saturates tracker with 1 dropped event");

    keel_chunk_mgr_t* arena_tracker_gap = keel_chunk_mgr_create(12 * KEEL_CHUNK_SIZE);
    check(arena_tracker_gap != NULL, "create arena for Scenario 5b");
    for (unsigned i = 0; i < 6; ++i) {
        check(bounded_live_site(arena_tracker_gap, 60 * 1024).ptr != NULL, "grow arena in Scenario 5b");
    }
    kova_arena_attribution_report_t rep_5b = {0};
    check(kova_mem_arena_census(arena_tracker_gap, &rep_5b, NULL, 0), "census Scenario 5b arena");
    kova_mem_attribution_classify(&rep_5b, threshold, 0, 0, tr_summary.unattributed_count);
    check((rep_5b.uncertainty_flags & KOVA_ARENA_UNCERTAINTY_TRACKER_DROPPED) != 0,
          "Scenario 5b flags TRACKER_DROPPED uncertainty");
    check(rep_5b.retention_class == KOVA_ARENA_RETENTION_UNCERTAIN &&
              !rep_5b.is_confirmed_leak && !rep_5b.is_reclamation_license,
          "Scenario 5b reports UNCERTAIN on tracker saturation");
    keel_chunk_mgr_dispose(arena_tracker_gap);
    for (uint64_t i = 0; i < (uint64_t)KEEL_ALLOC_TRACK_CAP; ++i) {
        keel_alloc_track_release(0x500000ULL + i, 1);
    }
    keel_alloc_track_disable();
    keel_alloc_track_reset();

    /* 5c. Sampling gap (majority of growth occurred while KEEL_MEM_OBS_OFF) -> UNCERTAIN. */
    keel_chunk_mgr_t* arena_obs_gap = keel_chunk_mgr_create(12 * KEEL_CHUNK_SIZE);
    check(arena_obs_gap != NULL, "create arena for Scenario 5c");
    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    for (unsigned i = 0; i < 6; ++i) {
        check(bounded_live_site(arena_obs_gap, 60 * 1024).ptr != NULL, "grow unobserved chunks");
    }
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    for (unsigned i = 0; i < 2; ++i) {
        check(bounded_live_site(arena_obs_gap, 60 * 1024).ptr != NULL, "grow observed tail chunks");
    }
    kova_arena_attribution_report_t rep_5c = {0};
    check(kova_mem_arena_census(arena_obs_gap, &rep_5c, NULL, 0), "census Scenario 5c arena");
    kova_mem_attribution_classify(&rep_5c, threshold, 0, 0, 0);
    check(rep_5c.total_chunks == 8 && rep_5c.observed_chunks == 2 && rep_5c.unattributed_chunks == 6,
          "Scenario 5c counts exact observed vs unobserved chunks");
    check(rep_5c.sampling_rate_ppm == 250000u, "Scenario 5c reports honest 25% sampling rate");
    check((rep_5c.uncertainty_flags & KOVA_ARENA_UNCERTAINTY_OBS_OFF_CHUNKS) != 0,
          "Scenario 5c flags OBS_OFF_CHUNKS sampling gap");
    check(rep_5c.retention_class == KOVA_ARENA_RETENTION_UNCERTAIN &&
              !rep_5c.is_confirmed_leak && !rep_5c.is_reclamation_license,
          "Scenario 5c refuses to guess leak when majority of growth was unobserved");
    keel_chunk_mgr_dispose(arena_obs_gap);

    fprintf(stdout, "[PASS] Scenario 5 (a/b/c): Missed/dropped release & sampling gaps -> UNCERTAIN (ring_dropped=%" PRIu64 ")\n",
            ring_dropped);
}

static void verify_mixed_90_10_workload(keel_chunk_mgr_t* mgr, const keel_island_t* frozen_island,
                                        const char* label) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    /* First capture the exact stack IDs of both sites on scratch growths?
     * Even better: inspect the first chunk attributed to each site directly during the run. */
    uint32_t leak_site_id = 0;
    uint32_t benign_site_id = 0;
    const unsigned rounds = 12800; /* 12800 * 10 * 64B = 8 MiB (~128 chunks) */
    keel_chunk_hdr_t* prev_chunk = mgr->chunk;

    for (unsigned r = 0; r < rounds; ++r) {
        for (unsigned k = 0; k < 10; ++k) {
            bool is_benign = (k == 9); /* 90% leak_site, 10% benign_site */
            keel_managed_ref_t ref = is_benign ? mixed_10pct_benign_site(mgr) : mixed_90pct_leak_site(mgr);
            check(ref.ptr != NULL, "90/10 mixed allocation succeeds");
            keel_chunk_hdr_t* cur = keel_chunk_from_ptr(ref.ptr);
            if (cur != prev_chunk) {
                prev_chunk = cur;
                keel_chunk_birth_t b = {0};
                check(keel_mem_chunk_birth(ref, &b) && b.pc_stack_id > 0 && b.pc_stack_id <= KEEL_MEM_PC_SLOTS,
                      "90/10 mixed growth records valid stack ID");
                if (is_benign) {
                    if (benign_site_id == 0) benign_site_id = b.pc_stack_id;
                    else check(benign_site_id == b.pc_stack_id, "benign site maps to stable stack ID");
                } else {
                    if (leak_site_id == 0) leak_site_id = b.pc_stack_id;
                    else check(leak_site_id == b.pc_stack_id, "leak site maps to stable stack ID");
                }
            }
        }
    }
    check(leak_site_id != 0 && leak_site_id != benign_site_id,
          "90/10 mixed workload distinguishes leak_site from benign_site");

    kova_arena_attribution_report_t report = {0};
    kova_arena_site_attribution_t sites[8] = {{0}};
    if (frozen_island != NULL) {
        check(kova_mem_island_census(frozen_island, &report, sites, 8), "census 90/10 island");
    } else {
        check(kova_mem_arena_census(mgr, &report, sites, 8), "census 90/10 arena");
    }

    check(report.top_grow_stack_id == leak_site_id,
          "90%/10% mixed allocation Top-1 grow_stack_id MUST hit the 90% leak site");
    check(report.attributed_bytes > 0 && report.top_site_bytes * 100 >= report.attributed_bytes * 70,
          "90%/10% top site accounts for >= 70% of attributed bytes");
    check(report.sampling_stride_bytes == KEEL_CHUNK_SIZE && report.sampling_rate_ppm >= 990000u,
          "90%/10% census records honest stride and >= 99% growth sampling rate");
    check(report.metadata_bytes_1gib <= 512ULL * 1024ULL, "90%/10% respects 512 KiB / 1 GiB cap");
    check(!report.is_reclamation_license, "90%/10% census never authorizes reclaim");

    const uint64_t share_pct = (report.top_site_bytes * 100ULL) / report.attributed_bytes;
    fprintf(stdout, "[PASS] 90%%/10%% mixed Top-1 (%s): top_id=%u (hit=true, share=%" PRIu64 "%%, chunks=%u, meta=%" PRIu64 "B, rate=%u ppm)\n",
            label, report.top_grow_stack_id, share_pct, report.total_chunks,
            report.metadata_bytes_this, report.sampling_rate_ppm);
}

static void test_mixed_90_10_top1_leak_site_hit(void) {
    const int64_t budget = 160 * KEEL_CHUNK_SIZE;

    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(budget);
    check(arena != NULL, "create arena for 90/10 Top-1 test");
    verify_mixed_90_10_workload(arena, NULL, "Arena");
    keel_chunk_mgr_dispose(arena);

    keel_island_t* island = keel_island_create(budget);
    check(island != NULL, "create ArenaIsland for 90/10 Top-1 test");
    verify_mixed_90_10_workload(island->chunk_mgr, island, "ArenaIsland");
    check(keel_island_freeze(island) == island, "freeze 90/10 island into FrozenIsland");
    kova_arena_attribution_report_t frozen_rep = {0};
    check(kova_mem_island_census(island, &frozen_rep, NULL, 0), "census frozen 90/10 island");
    check(frozen_rep.island_mode == KEEL_ISLAND_FROZEN_RO && frozen_rep.top_grow_stack_id != 0,
          "FrozenIsland preserves Top-1 grow_stack_id");
    keel_island_release_frozen(island);
}

static void test_strict_safety_never_auto_reclaim(void) {
    keel_mem_set_obs_mode(KEEL_MEM_SAFE_RECLAIM);
    keel_chunk_pool_reclaim_idle();
    const size_t baseline_checked_out = keel_global_chunk_pool_stats().checked_out;

    /* Create suspect-growth arena, frozen island, fiber-pinned island, and DMA-pinned arena. */
    keel_chunk_mgr_t* suspect = keel_chunk_mgr_create(8 * KEEL_CHUNK_SIZE);
    keel_island_t* frozen = keel_island_create(8 * KEEL_CHUNK_SIZE);
    keel_island_t* pinned = keel_island_create(8 * KEEL_CHUNK_SIZE);
    keel_chunk_mgr_t* dma = keel_chunk_mgr_create(8 * KEEL_CHUNK_SIZE);
    check(suspect && frozen && pinned && dma, "create all live resources for safety test");

    unsigned char* s_ptr = NULL;
    unsigned char* f_ptr = NULL;
    unsigned char* p_ptr = NULL;
    unsigned char* d_ptr = NULL;
    for (unsigned i = 0; i < 6; ++i) {
        keel_managed_ref_t sr = bounded_live_site(suspect, 60 * 1024);
        keel_managed_ref_t fr = intentional_snapshot_site(frozen->chunk_mgr, 60 * 1024);
        keel_managed_ref_t pr = intentional_snapshot_site(pinned->chunk_mgr, 60 * 1024);
        keel_managed_ref_t dr = intentional_snapshot_site(dma, 60 * 1024);
        check(sr.ptr && fr.ptr && pr.ptr && dr.ptr, "allocate live payloads for safety test");
        if (i == 5) {
            s_ptr = (unsigned char*)sr.ptr;
            f_ptr = (unsigned char*)fr.ptr;
            p_ptr = (unsigned char*)pr.ptr;
            d_ptr = (unsigned char*)dr.ptr;
        }
    }
    s_ptr[0] = 0x11; s_ptr[60 * 1024 - 1] = 0x22;
    f_ptr[0] = 0x33; f_ptr[60 * 1024 - 1] = 0x44;
    p_ptr[0] = 0x55; p_ptr[60 * 1024 - 1] = 0x66;
    d_ptr[0] = 0x77; d_ptr[60 * 1024 - 1] = 0x88;

    keel_island_set_root(frozen, f_ptr);
    check(keel_island_freeze(frozen) == frozen, "freeze island for safety test");
    keel_island_pin_mut(pinned, 555);
    check(kova_arena_dma_pin(dma, d_ptr), "DMA-pin arena for safety test");

    /* Also create and destroy an idle arena to populate pool cache (L0 may only reclaim idle). */
    keel_chunk_mgr_t* idle = keel_chunk_mgr_create(2 * KEEL_CHUNK_SIZE);
    check(idle && keel_chunk_mgr_alloc(idle, 60 * 1024).ptr != NULL, "create idle arena");
    keel_chunk_mgr_dispose(idle);

    const size_t live_checked_out = keel_global_chunk_pool_stats().checked_out;
    check(live_checked_out >= baseline_checked_out + 24, "all 24 live chunks are checked out");

    kova_arena_attribution_report_t sr_rep = {0}, fr_rep = {0}, pr_rep = {0}, dr_rep = {0};
    check(kova_mem_arena_census(suspect, &sr_rep, NULL, 0), "census suspect");
    check(kova_mem_island_census(frozen, &fr_rep, NULL, 0), "census frozen");
    check(kova_mem_island_census(pinned, &pr_rep, NULL, 0), "census pinned");
    check(kova_mem_arena_census(dma, &dr_rep, NULL, 0), "census dma");
    kova_mem_attribution_classify(&sr_rep, 4 * KEEL_CHUNK_SIZE, 0, 0, 0);
    kova_mem_attribution_classify(&fr_rep, 4 * KEEL_CHUNK_SIZE, 0, 0, 0);
    kova_mem_attribution_classify(&pr_rep, 4 * KEEL_CHUNK_SIZE, 0, 0, 0);
    kova_mem_attribution_classify(&dr_rep, 4 * KEEL_CHUNK_SIZE, 0, 0, 0);

    check(sr_rep.retention_class == KOVA_ARENA_RETENTION_SUSPECT_GROWTH, "suspect classified");
    check(!sr_rep.is_reclamation_license && !fr_rep.is_reclamation_license &&
              !pr_rep.is_reclamation_license && !dr_rep.is_reclamation_license,
          "NO attribution report ever grants reclamation license");

    /* Invoke L0 (idle cache reclaim only) and L1 (reserved/unavailable). */
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, NULL) == KEEL_OBS_OK, "L0 reclaims idle cache only");
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, NULL) == KEEL_OBS_UNAVAILABLE, "L1 stays unavailable");

    /* Strictly assert ZERO live chunks were auto-reclaimed or corrupted! */
    check(keel_global_chunk_pool_stats().checked_out == live_checked_out,
          "checked_out live chunks unchanged after census + SAFE_RECLAIM + L0/L1");
    check(s_ptr[0] == 0x11 && s_ptr[60 * 1024 - 1] == 0x22, "suspect arena payload untouched");
    check(f_ptr[0] == 0x33 && f_ptr[60 * 1024 - 1] == 0x44, "frozen island payload untouched");
    check(p_ptr[0] == 0x55 && p_ptr[60 * 1024 - 1] == 0x66, "pinned island payload untouched");
    check(d_ptr[0] == 0x77 && d_ptr[60 * 1024 - 1] == 0x88, "DMA-pinned arena payload untouched");

    /* Explicit owner release restores baseline cleanly. */
    check(kova_arena_dma_unpin(dma, d_ptr), "unpin DMA arena");
    keel_chunk_mgr_dispose(dma);
    keel_island_unpin_mut(pinned, 555);
    keel_island_destroy(pinned);
    keel_island_release_frozen(frozen);
    keel_chunk_mgr_dispose(suspect);
    keel_chunk_pool_reclaim_idle();
    check(keel_global_chunk_pool_stats().checked_out == baseline_checked_out,
          "explicit owner disposal restores exact baseline");
    fprintf(stdout, "[PASS] Strict safety invariant: ZERO auto-reclaim / auto-free of suspect or live resources\n");
}

static void test_scenario_5d_stack_depot_overflow_uncertainty(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    /* Fill every remaining slot of the 2048-slot StackDepot (run last in process). */
    uint64_t pcs[KEEL_MEM_PC_DEPTH] = {0};
    for (uint64_t k = 1; k <= 4096; ++k) {
        pcs[0] = 0x70000000ULL + k;
        pcs[1] = 0x71000000ULL + (k * 3ULL);
        pcs[2] = 0x72000000ULL;
        pcs[3] = 0x73000000ULL;
        uint32_t id = keel_mem_pc_intern(pcs);
        if (id == KEEL_MEM_PC_OVERFLOW) break;
    }
    check(kova_mem_obs_depot_used() == KEEL_MEM_PC_SLOTS, "StackDepot is completely saturated at 2048 slots");

    keel_chunk_mgr_t* overflow_arena = keel_chunk_mgr_create(10 * KEEL_CHUNK_SIZE);
    check(overflow_arena != NULL, "create arena for StackDepot overflow test");
    /* Use a unique fresh caller site via keel_mem_alloc_from? Normal growth from a brand-new
     * helper or existing site: call a dedicated noinline wrapper never called before! */
    for (unsigned i = 0; i < 6; ++i) {
        /* Pass an uninterned synthetic caller_pc via keel_mem_alloc_from?
         * Even better: keel_chunk_mgr_alloc from this never-before-called function! */
        keel_managed_ref_t ref = keel_chunk_mgr_alloc(overflow_arena, 60 * 1024);
        check(ref.ptr != NULL, "grow arena with saturated StackDepot");
        TEST_BARRIER();
    }

    kova_arena_attribution_report_t rep = {0};
    check(kova_mem_arena_census(overflow_arena, &rep, NULL, 0), "census overflow arena");
    kova_mem_attribution_classify(&rep, 4 * KEEL_CHUNK_SIZE, 0, 0, 0);
    check(rep.depot_used_slots == KEEL_MEM_PC_SLOTS && rep.depot_capacity_slots == KEEL_MEM_PC_SLOTS,
          "Scenario 5d reports 2048/2048 depot utilization");
    check(rep.overflow_chunks == 5 && rep.unattributed_bytes == 6 * KEEL_CHUNK_SIZE,
          "Scenario 5d attributes all 5 overflow growth chunks to overflow/unattributed");
    check((rep.uncertainty_flags & KOVA_ARENA_UNCERTAINTY_STACK_OVERFLOW) != 0,
          "Scenario 5d flags STACK_OVERFLOW uncertainty");
    check(rep.retention_class == KOVA_ARENA_RETENTION_UNCERTAIN &&
              !rep.is_confirmed_leak && !rep.is_reclamation_license,
          "Scenario 5d classifies StackDepot overflow as UNCERTAIN, never confirmed leak");
    keel_chunk_mgr_dispose(overflow_arena);
    fprintf(stdout, "[PASS] Scenario 5d: StackDepot overflow (2048/2048) -> UNCERTAIN (overflow_chunks=%u)\n",
            rep.overflow_chunks);
}

int main(void) {
    test_metadata_budget_and_fast_path_zero_tax();
    test_scenario_1_normal_bounded_live_retention();
    test_scenario_2_long_lived_intentional_retention();
    test_scenario_3_generation_and_slot_reuse();
    test_scenario_4_cross_domain_and_cross_manager_handoff();
    test_scenario_5_missed_or_dropped_release_event();
    test_mixed_90_10_top1_leak_site_hit();
    test_strict_safety_never_auto_reclaim();
    test_scenario_5d_stack_depot_overflow_uncertainty();

    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    keel_chunk_pool_reclaim_idle();
    return 0;
}
