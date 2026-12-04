#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_mem.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string_view>

static void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "FAIL: %s\n", message);
    std::abort();
}

struct Node {
    Node* next;
    Node* alternate;
    char payload[32];
};

static constexpr uint32_t edges[] = {offsetof(Node, next), offsetof(Node, alternate)};
static constexpr keel_type_trace_info_t node_trace{"Node", sizeof(Node), alignof(Node), 2, edges, 0};

static Node* allocate(keel_local_gc_t* gc, uint32_t site, bool sensitive = false,
                      const keel_type_trace_info_t* trace = &node_trace) {
    auto* node = static_cast<Node*>(keel_local_gc_alloc_at(gc, trace, site, sensitive));
    check(node, "allocate a tagged node");
    return node;
}

static keel_obs_gc_retention_t retention(keel_local_gc_t* gc, uint32_t site) {
    keel_obs_gc_retention_t report{};
    check(keel_obs_gc_retention(gc, site, &report) == KEEL_OBS_OK, "query a public allocation site");
    return report;
}

static void test_slow_leak() {
    constexpr uint32_t root_site = 0x123456;
    constexpr uint32_t container_site = 0x234567;
    constexpr uint32_t leak_site = KEEL_LOCAL_GC_SITE_MAX;
    constexpr uint32_t oldest_site = 0x456789;
    constexpr uint32_t churn_site = 0x56789a;
    constexpr unsigned rounds = 100;
    constexpr unsigned churn_per_round = 3000;

    auto* gc = keel_local_gc_create(8 * KEEL_CHUNK_SIZE);
    auto* root = allocate(gc, root_site);
    auto* container = allocate(gc, container_site);
    auto* oldest = allocate(gc, oldest_site);
    root->next = container;
    container->next = oldest;
    oldest->alternate = root;
    root->alternate = container;
    keel_local_gc_set_root(gc, root, &node_trace);
    check(!keel_local_gc_alloc_at(gc, &node_trace, KEEL_LOCAL_GC_SITE_MAX + 1, false),
          "reject an out-of-range public site ID");

    for (unsigned round = 0; round < rounds; ++round) {
        for (unsigned i = 0; i < churn_per_round; ++i) {
            allocate(gc, churn_site)->next = root;
        }
        auto* retained = allocate(gc, leak_site);
        retained->next = container->next;
        container->next = retained;

        auto leak = retention(gc, leak_site);
        check(leak.reachable_objects == round + 1 && leak.reachable_bytes == (round + 1) * sizeof(Node) &&
                  leak.depth == 3 && leak.site_ids[0] == leak_site && leak.site_ids[1] == container_site &&
                  leak.site_ids[2] == root_site && !leak.truncated && !leak.redacted_mask,
              "attribute slow growth to its site and show the object-to-root path");
        check(retention(gc, churn_site).reachable_objects == 0, "exclude high-turnover unreachable allocations");
        keel_local_gc_collect(gc);
        auto stats = keel_local_gc_stats(gc);
        check(stats.live_objects == round + 4 &&
                  stats.total_reclaimed_objects == (round + 1) * churn_per_round,
              "sweep the churn without changing the retained graph");
    }

    auto deep = retention(gc, oldest_site);
    check(deep.reachable_objects == 1 && deep.depth == KEEL_MEM_GC_ROOT_DEPTH && deep.truncated &&
              deep.site_ids[0] == oldest_site, "limit a deep path to eight entries from the retained object");
    for (size_t i = 1; i < deep.depth; ++i) {
        check(deep.site_ids[i] == leak_site, "retain the nearest ancestors when truncating");
    }
    check(retention(gc, root_site).depth == 1, "report the root as a complete one-entry path");
    keel_local_gc_destroy(gc);
}

static void test_reclaim_pools_and_schedule_gc() {
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, nullptr) == KEEL_OBS_OK,
          "clear existing caches");
    auto* arena = keel_island_create(KEEL_CHUNK_SIZE);
    check(arena && keel_chunk_mgr_alloc(arena->chunk_mgr, 64).ptr, "create idle arena cache work");
    keel_island_destroy(arena);
    check(keel_chunk_pool_cached_count() > 0, "arena destruction populated the cache");

    auto* gc = keel_local_gc_create(4 * KEEL_CHUNK_SIZE);
    auto* root = allocate(gc, 1);
    root->payload[0] = 42;
    keel_local_gc_set_root(gc, root, &node_trace);
    const keel_type_trace_info_t large{"Large", 60 * 1024, 8, 0, nullptr, 0};
    check(keel_local_gc_alloc_at(gc, &large, 2, false), "allocate a separate GC chunk");
    keel_local_gc_collect(gc);
    check(keel_local_gc_stats(gc).empty_chunks_returned == 1 &&
              keel_global_chunk_pool_stats().cached_chunks > 0, "populate the idle chunk pool");
    const auto checked_out = keel_global_chunk_pool_stats().checked_out;
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, nullptr) == KEEL_OBS_OK &&
              keel_global_chunk_pool_stats().cached_chunks == 0 &&
              keel_global_chunk_pool_stats().checked_out == checked_out && root->payload[0] == 42,
          "L0 releases idle arena and GC chunks while preserving live allocations");

    keel_local_gc_pin_mut(gc, 17);
    keel_local_gc_pin_mut(gc, 17);
    allocate(gc, 2);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, gc) == KEEL_OBS_OK &&
              keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, gc) == KEEL_OBS_OK,
          "coalesce L1 requests while the GC is pinned");
    keel_obs_gc_retention_t denied{};
    denied.depth = 1;
    check(keel_obs_gc_retention(gc, 1, &denied) == KEEL_OBS_PARTIAL && denied.depth == 0,
          "a pinned manager yields no retention data");
    keel_local_gc_maybe_collect(gc);
    keel_local_gc_unpin_mut(gc, 17);
    keel_local_gc_maybe_collect(gc);
    check(keel_local_gc_stats(gc).total_collections == 1 && keel_local_gc_live_objects(gc) == 2,
          "L1 waits through nested pins and owner polls");
    keel_local_gc_unpin_mut(gc, 17);
    keel_local_gc_maybe_collect(gc);
    check(keel_local_gc_stats(gc).total_collections == 2 && keel_local_gc_live_objects(gc) == 1 &&
              keel_local_gc_get_root(gc) == root, "final unpin runs the queued collection exactly once");

    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, gc) == KEEL_OBS_OK &&
              keel_local_gc_stats(gc).total_collections == 2, "L1 queues even on an unpinned manager");
    keel_local_gc_maybe_collect(gc);
    check(keel_local_gc_stats(gc).total_collections == 3, "the next unpinned poll services L1");
    keel_local_gc_destroy(gc);
}

struct CancelCase {
    keel_island_t* imported;
    keel_local_gc_t* gc;
    unsigned cleanup_step;
};

static void run_shielded_unpin_case(void* arg) {
    const bool queued = *static_cast<bool*>(arg);
    auto* gc = keel_local_gc_create((queued ? 4 : 2) * sizeof(Node));
    auto* root = allocate(gc, 1);
    keel_local_gc_set_root(gc, root, &node_trace);
    keel_local_gc_pin_mut(gc, 31);
    allocate(gc, 2);
    if (queued) {
        check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, gc) == KEEL_OBS_OK,
              "queue collection below the budget threshold");
    }

    auto shield = keel_cancel_shield_enter(1'000'000'000);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, nullptr) == KEEL_OBS_OK && !keel_task_is_canceled(),
          "latch L2 during the shield");
    if (!queued) {
        check(!keel_local_gc_alloc_at(gc, &node_trace, 3, false), "fill the pinned GC budget");
    }
    keel_local_gc_unpin_mut(gc, 31);
    check(keel_local_gc_stats(gc).total_collections == 1 && keel_local_gc_live_objects(gc) == 1 &&
              keel_local_gc_get_root(gc) == root, "collect on the final unpin while L2 is shielded");
    allocate(gc, 3);

    keel_cancel_shield_leave(shield);
    check(keel_task_is_canceled(), "deliver the sticky request after leaving the shield");
    keel_local_gc_destroy(gc);
}

static void unpin_on_cancel(void* arg, keel_cleanup_reason_t reason) {
    auto& test = *static_cast<CancelCase*>(arg);
    check(reason == KEEL_CLEANUP_CANCEL && test.cleanup_step == 0 && test.imported->island_refs.load() == 2,
          "unpin cleanup runs before destruction");
    keel_local_gc_unpin_mut_for_destroy(test.gc, 31);
    check(keel_local_gc_stats(test.gc).total_collections == 0, "skip a queued GC during cancel cleanup");
    ++test.cleanup_step;
}

static void after_gc_cleanup(void* arg, keel_cleanup_reason_t reason) {
    auto& test = *static_cast<CancelCase*>(arg);
    check(reason == KEEL_CLEANUP_CANCEL && test.cleanup_step == 1 && test.imported->island_refs.load() == 1,
          "scoped GC releases its frozen import between the two cleanups");
    ++test.cleanup_step;
}

static void run_cancel_case(void* arg) {
    auto& test = *static_cast<CancelCase*>(arg);
    keel_cleanup_node_t after{}, unpin{};
    auto* mark = keel_cleanup_top();
    keel_cleanup_push(&after, KEEL_CLEANUP_KIND_DEFER, after_gc_cleanup, &test);
    test.gc = keel_local_gc_create_scoped(KEEL_CHUNK_SIZE);
    auto* root = allocate(test.gc, 1);
    keel_local_gc_set_root(test.gc, root, &node_trace);
    check(keel_local_gc_import_frozen(test.gc, test.imported) == keel_island_get_root(test.imported),
          "retain a frozen island from the scoped GC");
    keel_local_gc_pin_mut(test.gc, 31);
    keel_cleanup_push(&unpin, KEEL_CLEANUP_KIND_ISLAND_UNPIN, unpin_on_cancel, &test);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, test.gc) == KEEL_OBS_OK, "queue GC before cancellation");

    auto shield = keel_cancel_shield_enter(1'000'000'000);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, nullptr) == KEEL_OBS_OK &&
              !keel_task_is_canceled() && keel_cleanup_top() == &unpin && test.cleanup_step == 0,
          "L2 latches cancellation without modifying a pinned graph or bypassing the shield");
    keel_cancel_shield_leave(shield);
    check(keel_task_is_canceled() &&
              keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, nullptr) == KEEL_OBS_OK && keel_task_is_canceled(),
          "L2 remains sticky after leaving the shield and on repeat requests");
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_CANCEL);
    check(keel_cleanup_top() == mark && keel_task_is_canceled() && test.cleanup_step == 2,
          "owner delivers cancellation and restores the cleanup boundary");
}

static void test_cancel_and_cleanup() {
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, nullptr) == KEEL_OBS_UNAVAILABLE,
          "L2 requires a current execution");
    auto* island = keel_island_create(KEEL_CHUNK_SIZE);
    auto ref = keel_chunk_mgr_alloc(island->chunk_mgr, 64);
    check(ref.ptr, "create a frozen import for cleanup tracking");
    keel_island_set_root(island, ref.ptr);
    check(keel_island_freeze(island) == island, "freeze the cleanup fixture");
    CancelCase test{island, nullptr, 0};
    auto* scheduler = keel_local_sched_create(0);
    bool threshold = false;
    bool queued = true;
    check(scheduler && keel_local_sched_spawn(scheduler, run_shielded_unpin_case, &threshold) == KEEL_SPAWN_OK &&
              keel_local_sched_spawn(scheduler, run_shielded_unpin_case, &queued) == KEEL_SPAWN_OK &&
              keel_local_sched_spawn(scheduler, run_cancel_case, &test) == KEEL_SPAWN_OK &&
              keel_local_sched_wait_idle(scheduler, 0) && test.cleanup_step == 2,
          "run shielded and cleanup cancellation cases on real task carriers");
    keel_local_sched_destroy(scheduler);

    auto* mark = keel_cleanup_top();
    bool outer_ran = false;
    keel_cleanup_node_t outer{}, destroy{};
    keel_cleanup_push(&outer, KEEL_CLEANUP_KIND_DEFER, [](void* arg, keel_cleanup_reason_t) {
        *static_cast<bool*>(arg) = true;
    }, &outer_ran);
    auto* gc = keel_local_gc_create_scoped(KEEL_CHUNK_SIZE);
    auto* gc_mark = keel_cleanup_top();
    check(gc && gc_mark != &outer && keel_local_gc_import_frozen(gc, island) == ref.ptr &&
              island->island_refs.load() == 2, "save the scoped GC cleanup as an unwind mark");
    keel_cleanup_push(&destroy, KEEL_CLEANUP_KIND_DEFER, [](void* arg, keel_cleanup_reason_t) {
        keel_local_gc_destroy(static_cast<keel_local_gc_t*>(arg));
    }, gc);
    keel_cleanup_unwind_to(gc_mark, KEEL_CLEANUP_NORMAL);
    check(keel_cleanup_top() == gc_mark && !outer_ran && island->island_refs.load() == 1,
          "explicit destruction releases the import and preserves the active unwind mark");
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_NORMAL);
    check(keel_cleanup_top() == mark && outer_ran && island->island_refs.load() == 1,
          "unwind through the retained mark without destroying the GC twice");
    keel_island_release_frozen(island);
}

static void test_sensitive_retention() {
    constexpr uint32_t sensitive_site = 0x765432;
    static constexpr char secret_type[] = "CustomerCredentialType";
    static constexpr char secret_value[] = "private-credential=8370";
    static constexpr keel_type_trace_info_t sensitive_trace{
        secret_type, sizeof(Node), alignof(Node), 2, edges, 0};
    auto* gc = keel_local_gc_create(KEEL_CHUNK_SIZE);
    auto* root = allocate(gc, 1);
    auto* secret = allocate(gc, sensitive_site, true, &sensitive_trace);
    auto* leaf = allocate(gc, 2);
    root->next = secret;
    secret->next = leaf;
    std::memcpy(secret->payload, secret_value, sizeof(secret_value));
    keel_local_gc_set_root(gc, root, &node_trace);

    auto report = retention(gc, 2);
    check(report.depth == 3 && report.site_ids[0] == 2 && report.site_ids[1] == 0 &&
              report.site_ids[2] == 1 && report.redacted_mask == 2,
          "sensitive ancestors preserve reachability with a redacted site");
    std::string_view bytes(reinterpret_cast<const char*>(&report), sizeof(report));
    check(bytes.find(secret_type) == std::string_view::npos && bytes.find(secret_value) == std::string_view::npos &&
              std::strcmp(secret->payload, secret_value) == 0, "emit only sanitized metadata and preserve payload bytes");
    report = retention(gc, sensitive_site);
    check(report.depth == 0 && report.reachable_objects == 0 && report.reachable_bytes == 0,
          "the sensitive ID cannot be used to count or discover a secret object");

    root->next = leaf;
    keel_local_gc_collect(gc);
    root->alternate = allocate(gc, sensitive_site);
    report = retention(gc, sensitive_site);
    check(report.depth == 2 && report.site_ids[0] == sensitive_site && !report.redacted_mask,
          "reused slots carry their new attribution and sensitivity");
    keel_local_gc_destroy(gc);
}

static void test_sensitive_payload_reuse(bool sweep) {
    keel_mem_set_sanitize(false);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, nullptr) == KEEL_OBS_OK &&
              keel_global_chunk_pool_stats().cached_chunks == 0, "start with empty chunk caches");

    static constexpr keel_type_trace_info_t secret_trace{"Secret", 257, 256, 0, nullptr, 0};
    auto* gc = keel_local_gc_create(KEEL_CHUNK_SIZE);
    void* secret = keel_local_gc_alloc_at(gc, &secret_trace, 1, true);
    check(secret, "allocate a sensitive GC payload");
    std::memset(secret, 0x5a, secret_trace.size);
    const auto secret_address = reinterpret_cast<uintptr_t>(secret);
    const auto chunk_address = reinterpret_cast<uintptr_t>(keel_chunk_from_ptr(secret));

    if (sweep) {
        keel_local_gc_collect(gc);
        check(keel_local_gc_stats(gc).empty_chunks_returned == 1, "sweep returns the sensitive chunk");
    }
    keel_local_gc_destroy(gc);

    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    constexpr size_t arena_size = 4096;
    auto* bytes = static_cast<const unsigned char*>(keel_chunk_mgr_alloc(arena, arena_size).ptr);
    check(bytes && reinterpret_cast<uintptr_t>(keel_chunk_from_ptr(bytes)) == chunk_address,
          "the arena reuses the exact GC chunk");
    const auto arena_address = reinterpret_cast<uintptr_t>(bytes);
    check(secret_address >= arena_address && secret_address - arena_address <= arena_size - secret_trace.size,
          "the arena allocation covers the entire former sensitive payload");
    const unsigned char zeros[secret_trace.size]{};
    check(std::memcmp(bytes + (secret_address - arena_address), zeros, sizeof(zeros)) == 0,
          sweep ? "sweep scrubs the payload before arena reuse" : "destroy scrubs the payload before arena reuse");
    keel_chunk_mgr_destroy(arena);
}

int main() {
    test_slow_leak();
    test_reclaim_pools_and_schedule_gc();
    test_cancel_and_cleanup();
    test_sensitive_retention();
    test_sensitive_payload_reuse(false);
    test_sensitive_payload_reuse(true);
    keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, nullptr);
}
