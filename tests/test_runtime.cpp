#include <thread>
#include <vector>
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_io.h"
#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#else
#include <unistd.h>
#endif
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_alloc.h"
#include <cstring>
#include "keel/runtime/rt_sim.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_wasm.h"
#include <vector>

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#if !defined(_WIN32)
#include <csignal>
#endif

extern "C" {
int64_t keel_run_cmd(const char* cmd);
int64_t keel_remove_file(const char* path);
int64_t keel_remove_dir(const char* path);
const char* keel_path_dirname(const char* path);
const char* keel_path_join(const char* a, const char* b);
const char* keel_path_realpath(const char* path);
const char* keel_make_temp_dir(const char* prefix);
const char* keel_env_get(const char* name);
}

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

struct WasmWakerFrame {
    std::vector<int>* log;
    int value;
    uint32_t next_waker = 0;
};

void resume_wasm_frame(void* raw) {
    auto* frame = static_cast<WasmWakerFrame*>(raw);
    frame->log->push_back(frame->value);
}

void suspend_wasm_frame_again(void* raw) {
    auto* frame = static_cast<WasmWakerFrame*>(raw);
    resume_wasm_frame(frame);
    ++frame->value;
    frame->next_waker = keel_wasm_register_waker(frame, resume_wasm_frame);
    keel_wasm_wake(frame->next_waker);
    check(keel_wasm_step() == 0, "recursive host step must leave the queue to the outer step");
}

void test_wasm_host_bridge() {
    std::vector<int> log;
    WasmWakerFrame first{&log, 1};
    WasmWakerFrame second{&log, 2};
    auto first_id = keel_wasm_register_waker(&first, resume_wasm_frame);
    auto second_id = keel_wasm_register_waker(&second, suspend_wasm_frame_again);
    check(first_id && second_id && first_id != second_id, "live wakers have distinct nonzero IDs");
    check(keel_wasm_register_waker(nullptr, nullptr) == 0, "reject a missing resume callback");
    check(keel_wasm_step() == 0, "registration alone leaves frames suspended");

    keel_wasm_wake(second_id);
    keel_wasm_wake(second_id);
    keel_wasm_wake(0);
    keel_wasm_wake(first_id);
    check(log.empty(), "waking a frame queues it for the step");
    check(keel_wasm_step() == 2 && log == std::vector<int>{2, 1},
          "one step resumes each ready frame once in wake order");
    check(second.next_waker && second.next_waker != second_id, "resuspension returns a fresh ID");
    keel_wasm_wake(first_id);
    keel_wasm_wake(second_id);
    check(keel_wasm_step() == 1 && log == std::vector<int>{2, 1, 3},
          "the next step resumes the new ID and ignores consumed IDs");
    check(keel_wasm_step() == 0, "drained queue is idle");

    // Force the ring to wrap and reuse the slots of the consumed IDs.
    std::vector<uint32_t> ids;
    for (int i = 0; i < 256; ++i) {
        auto id = keel_wasm_register_waker(&first, resume_wasm_frame);
        check(id && id != first_id && id != second_id, "slot reuse keeps old IDs stale");
        ids.push_back(id);
    }
    check(keel_wasm_register_waker(&first, resume_wasm_frame) == 0,
          "full waker table reports exhaustion");
    keel_wasm_wake(first_id);
    keel_wasm_wake(second_id);
    check(keel_wasm_step() == 0, "stale IDs cannot wake a reused slot");
    for (auto id : ids) {
        keel_wasm_wake(id);
        keel_wasm_wake(id);
    }
    check(keel_wasm_step() == ids.size() && log.size() == 3 + ids.size(),
          "the queue holds every registered waker and wraps without dropping wakes");
    check(keel_wasm_step() == 0, "step empties a full ring");

    auto* bytes = static_cast<unsigned char*>(keel_wasm_alloc_bytes(64));
    check(bytes != nullptr, "host allocates a writable span");
    if (bytes) std::memset(bytes, 0xa5, 64);
    keel_wasm_free_bytes(bytes);
}

struct CoroTrace {
    std::vector<int> log;
};

void coro_worker_a(void* arg) {
    auto* t = static_cast<CoroTrace*>(arg);
    t->log.push_back(1);
    keel_coro_yield();
    t->log.push_back(3);
}

void coro_worker_b(void* arg) {
    auto* t = static_cast<CoroTrace*>(arg);
    t->log.push_back(2);
    keel_coro_yield();
    t->log.push_back(4);
}

void test_issue15_stackful_coro_and_task_mgr() {
    keel_task_mgr_t mgr;
    keel_task_mgr_init(&mgr, KEEL_CONC_LOCAL, 2);

    CoroTrace trace;
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_OK, "spawn A should succeed");
    check(keel_task_mgr_spawn(&mgr, coro_worker_b, &trace) == KEEL_SPAWN_OK, "spawn B should succeed");
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_OVERLOADED,
          "exceeding max_tasks must return KEEL_SPAWN_OVERLOADED backpressure");

    keel_task_mgr_run_all(&mgr);
    check(trace.log.size() == 4 && trace.log[0] == 1 && trace.log[1] == 2 &&
              trace.log[2] == 3 && trace.log[3] == 4,
          "x86_64 stackful coroutines must interleave [1, 2, 3, 4] via yield/resume");

    keel_task_mgr_shutdown(&mgr);
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_SHUTTING_DOWN,
          "spawn after shutdown must return KEEL_SPAWN_SHUTTING_DOWN");

    keel_chan_i64_t ch;
    keel_chan_i64_init(&ch, 2);
    check(keel_chan_i64_try_send(&ch, 10) && keel_chan_i64_try_send(&ch, 20), "channel send within cap");
    check(!keel_chan_i64_try_send(&ch, 30), "bounded channel must reject when full");
    int64_t v1 = 0, v2 = 0;
    check(keel_chan_i64_try_recv(&ch, &v1) && keel_chan_i64_try_recv(&ch, &v2) && v1 == 10 && v2 == 20,
          "channel recv FIFO order");
    keel_chan_i64_free(&ch);
}

void test_german_text() {
    static_assert(sizeof(keel_str_t) == 24);
    static_assert(sizeof(keel_german_bytes_t) == 24);
    bool ok = false;
    const uint8_t invalid[][4] = {{0xff}, {0xe0, 0x80, 0x80}, {0xed, 0xa0, 0x80},
                                  {0xf4, 0x90, 0x80, 0x80}};
    for (const auto& data : invalid) {
        (void)keel_str_from_utf8(data, sizeof(data), &ok);
        check(!ok, "reject invalid UTF-8, surrogates and out-of-range code points");
    }

    static const char text[] = "龙骨 Keel runtime string and immutable bytes";
    const auto* data = reinterpret_cast<const uint8_t*>(text);
    auto literal = keel_str_from_static(text, sizeof(text) - 1);
    check(keel_str_is_static(literal) && keel_str_data(&literal) == data,
          "static text borrows literal storage");
    auto dst = keel_chunk_mgr_create(65536);
    auto scratch = keel_chunk_mgr_create(65536);
    keel_mem_push(scratch);
    auto short_text = keel_str_from_utf8(data, 23, &ok);
    check(ok && keel_str_is_sso(short_text) && keel_str_len(short_text) == 23 &&
              std::memcmp(keel_str_data(&short_text), data, 23) == 0,
          "23 bytes fit inline");
    auto full_text = keel_str_from_utf8(data, sizeof(text) - 1, &ok);
    check(ok && keel_str_is_island(full_text) && full_text.u.view.owner_island == scratch &&
              keel_str_eq(full_text, literal), "long UTF-8 bytes belong to the active island");
    (void)keel_str_slice(full_text, 1, 6, &ok);
    check(!ok, "reject slices that split code points");
    auto short_slice = keel_str_slice(full_text, 0, 6, &ok);
    check(ok && keel_str_is_sso(short_slice) && keel_str_len(short_slice) == 6, "inline short slices");
    auto view = keel_str_slice(full_text, 3, sizeof(text) - 1, &ok);
    check(ok && keel_str_is_island(view) && keel_str_data(&view) == keel_str_data(&full_text) + 3,
          "long island slices are views");
    auto literal_view = keel_str_slice(literal, 3, sizeof(text) - 1, &ok);
    check(ok && keel_str_is_static(literal_view) && keel_str_data(&literal_view) == data + 3,
          "long static slices are views");
    auto retained = keel_str_retain(view);
    keel_str_release(view);
    check(keel_str_data(&retained) == keel_str_data(&view), "retain and release leave storage untouched");
    uint8_t binary[24] = {0xff, 0, 0xfe};
    auto bytes = keel_gbytes_from(binary, sizeof(binary));
    auto evacuated_bytes = keel_gbytes_evacuate(bytes, dst);
    auto evacuated_text = keel_str_evacuate(view, dst);
    auto root_text = keel_str_evacuate(full_text, nullptr);
    check(keel_str_data(&evacuated_text) != keel_str_data(&view) &&
              evacuated_text.u.view.owner_island == dst, "evacuation detaches an island view");
    keel_mem_pop();
    keel_chunk_mgr_dispose(scratch);

    check(keel_str_eq(evacuated_text, literal_view) && keel_str_eq(root_text, literal),
          "evacuated text survives source destruction");
    check(keel_gbytes_len(evacuated_bytes) == sizeof(binary) &&
              std::memcmp(keel_gbytes_data(&evacuated_bytes), binary, sizeof(binary)) == 0,
          "evacuated bytes preserve binary data");
    auto evacuated_literal = keel_str_evacuate(literal, dst);
    check(keel_str_data(&evacuated_literal) == data &&
              keel_str_eq(keel_str_evacuate(short_text, dst), short_text),
          "literal and inline evacuation are value copies");
    keel_chunk_mgr_dispose(dst);

}

void check_collection_trap(keel_isolated_fn action, void* arg, const char* message) {
    int64_t trapped = 0;
    keel_rt_trap_try_call(action, arg, nullptr, nullptr, &trapped);
    check(trapped == 1 && std::strcmp(keel_rt_last_trap_message(), message) == 0, message);
}

void test_collection_versions_and_pins() {
    const char* reentry = "collection mutation while iterator is pinned";
    const char* overflow = "collection iterator pin overflow";
    const char* changed = "collection changed during iteration";
    keel_vec_i64_t vec;
    keel_map_i64_t map;
    static_assert(sizeof(vec.version) == 4 && sizeof(vec.iter_pin) == 4);
    static_assert(sizeof(map.version) == 4 && sizeof(map.iter_pin) == 4);
    keel_vec_i64_init(&vec);
    check(keel_vec_i64_push(&vec, 10) && keel_vec_i64_push(&vec, 20) && vec.version == 2,
          "each Vec push advances the version");
    keel_vec_i64_iter_begin(&vec);
    keel_vec_i64_iter_begin(&vec);
    keel_vec_i64_iter_end(&vec);
    check_collection_trap([](void* arg) -> int64_t {
        return keel_vec_i64_push(static_cast<keel_vec_i64_t*>(arg), 30);
    }, &vec, reentry);
    check_collection_trap([](void* arg) -> int64_t {
        keel_vec_i64_free(static_cast<keel_vec_i64_t*>(arg));
        return 0;
    }, &vec, reentry);
    check(vec.len == 2 && vec.version == 2 && vec.iter_pin == 1,
          "trapped Vec mutations preserve storage, version, and the outer pin");
    keel_vec_i64_iter_end(&vec);
    check(keel_vec_i64_try_reserve(&vec, 64) && vec.version == 3 &&
              keel_vec_i64_try_reserve(&vec, 1) && vec.version == 3,
          "reserve versions actual Vec growth");
    check_collection_trap([](void* arg) -> int64_t {
        keel_vec_i64_check_version(static_cast<keel_vec_i64_t*>(arg), 2);
        return 0;
    }, &vec, changed);
    vec.iter_pin = UINT32_MAX;
    check_collection_trap([](void* arg) -> int64_t {
        keel_vec_i64_iter_begin(static_cast<keel_vec_i64_t*>(arg));
        return 0;
    }, &vec, overflow);
    check(vec.iter_pin == UINT32_MAX, "overflow leaves the Vec pin unchanged");
    vec.iter_pin = 0;
    keel_vec_i64_free(&vec);

    keel_map_i64_init(&map, 123);
    check(keel_map_i64_put(&map, 1, 41) && map.version == 1 &&
              keel_map_i64_put(&map, 1, 42) && map.version == 1,
          "Map versions new keys and permits in-place value updates when unpinned");
    keel_map_i64_iter_begin(&map);
    check_collection_trap([](void* arg) -> int64_t {
        return keel_map_i64_remove(static_cast<keel_map_i64_t*>(arg), 1);
    }, &map, reentry);
    check_collection_trap([](void* arg) -> int64_t {
        return keel_map_i64_put(static_cast<keel_map_i64_t*>(arg), 1, 100);
    }, &map, reentry);
    check_collection_trap([](void* arg) -> int64_t {
        keel_map_i64_free(static_cast<keel_map_i64_t*>(arg));
        return 0;
    }, &map, reentry);
    int64_t value = 0;
    check(keel_map_i64_get(&map, 1, &value) && value == 42 && map.version == 1,
          "Map remains readable and unchanged while pinned");
    keel_map_i64_iter_end(&map);
    for (int i = 2; i <= 512; ++i) {
        check(keel_map_i64_put(&map, i, i) && keel_map_i64_remove(&map, i),
              "Map reuses tombstones after sustained churn");
    }
    check(keel_map_i64_remove(&map, 1) && !keel_map_i64_remove(&map, 1) &&
              map.version == 1024, "only successful structural Map edits advance the version");
    check_collection_trap([](void* arg) -> int64_t {
        keel_map_i64_check_version(static_cast<keel_map_i64_t*>(arg), 1);
        return 0;
    }, &map, changed);
    map.iter_pin = UINT32_MAX;
    check_collection_trap([](void* arg) -> int64_t {
        keel_map_i64_iter_begin(static_cast<keel_map_i64_t*>(arg));
        return 0;
    }, &map, overflow);
    map.iter_pin = 0;
    keel_map_i64_free(&map);

    int64_t buffer = keel_typed_buf_create(sizeof(int64_t), alignof(int64_t), 0);
    check(buffer && keel_typed_buf_version(buffer) == 0 && keel_typed_buf_reserve(buffer, 4),
          "typed buffer starts unversioned and supports growth");
    const auto original = keel_typed_buf_version(buffer);
    keel_typed_buf_set_len(buffer, 1);
    keel_typed_buf_set_len(buffer, 1);
    check(keel_typed_buf_version(buffer) == original + 1, "typed lengths version real edits");
    keel_typed_buf_iter_begin(buffer);
    check_collection_trap([](void* arg) -> int64_t {
        return keel_typed_buf_reserve(*static_cast<int64_t*>(arg), 16);
    }, &buffer, reentry);
    check_collection_trap([](void* arg) -> int64_t {
        keel_typed_buf_clear(*static_cast<int64_t*>(arg));
        return 0;
    }, &buffer, reentry);
    check_collection_trap([](void* arg) -> int64_t {
        keel_typed_buf_destroy(*static_cast<int64_t*>(arg));
        return 0;
    }, &buffer, reentry);
    check(keel_typed_buf_len(buffer) == 1 && keel_typed_buf_cap(buffer) == 4 &&
              keel_typed_buf_version(buffer) == original + 1,
          "typed buffer traps leave its shape unchanged");
    keel_typed_buf_iter_end(buffer);
    keel_typed_buf_clear(buffer);
    check(keel_typed_buf_version(buffer) == original + 2, "typed buffer clear advances its version");
    keel_typed_buf_destroy(buffer);
}

void test_cold_error_packet() {
    auto scratch = keel_chunk_mgr_create(65536);
    keel_mem_push(scratch);
    const char* message = "message materialized inside scratch";
    char* temporary = keel_rt_alloc_cstr(std::strlen(message));
    std::strcpy(temporary, message);
    auto root = keel_cold_err_new("ROOT", temporary, 11);
    auto report = keel_cold_err_from_report("REPORT", "invalid input", temporary, 12);
    auto field = keel_cold_err_with_field(root, "phase", temporary, false);
    auto error = keel_cold_err_context(field, "OUTER", "failed", 13);
    auto branch = keel_cold_err_with_field(root, "", "x=a, b", true);
    const char* formatted = keel_cold_err_format_chain(error);
    keel_mem_pop();
    keel_chunk_mgr_dispose(scratch);

    check(keel_cold_err_live_count() == 2, "error views share one cold packet per error");
    check(std::strcmp(keel_cold_err_format_chain(report),
                      "[REPORT] invalid input (message materialized inside scratch) @ 12") == 0,
          "report payload is copied directly into the cold packet");
    keel_cold_err_free(report);
    check(std::strcmp(keel_cold_err_code(error), "OUTER") == 0 &&
              std::strcmp(keel_cold_err_message(error), "failed") == 0 &&
              std::strcmp(keel_cold_err_root_code(error), "ROOT") == 0 &&
              std::strcmp(keel_cold_err_root_message(error), message) == 0,
          "cold accessors survive scratch destruction");
    check(keel_cold_err_depth(error) == 2 && keel_cold_err_has_code(error, "ROOT") &&
              !keel_cold_err_has_code(error, "MISSING"), "cold chain preserves depth and codes");
    check(std::strcmp(formatted, "[OUTER] failed @ 13\n  [ROOT] message materialized inside scratch "
                                 "(phase=message materialized inside scratch) @ 11") == 0 &&
              formatted == keel_cold_err_format_chain(error),
          "a formatted cold string survives scratch and is reused");
    check(std::strcmp(keel_cold_err_format_chain(branch),
                      "[ROOT] message materialized inside scratch ([REDACTED]) @ 11") == 0 &&
              keel_cold_err_depth(root) == 1, "cold views preserve independent branches");
    keel_cold_err_free(error);
    check(keel_cold_err_live_count() == 0, "free releases the whole cold packet");

    auto first = keel_cold_err_new("FIRST", "original", 20);
    const char* original = keel_cold_err_message(first);
    first = keel_cold_err_context(first, "WRAP", "context", 21);
    auto second = keel_cold_err_new("SECOND", "a \"quoted\" value", 22);
    auto nested = keel_cold_err_aggregate("NEST", "nested", 23, &second, 1);
    const keel_cold_err_t children[] = {first, 0, nested};
    auto tree = keel_cold_err_aggregate("BOTH", "two causes", 24, children, 3);
    check(keel_cold_err_live_count() == 1 && keel_cold_err_depth(tree) == 3,
          "aggregation transfers ownership of child packets");
    check(keel_cold_err_root_message(tree) == original && keel_cold_err_has_code(tree, "SECOND"),
          "aggregation preserves original string storage and searches sibling subtrees");
    check(std::strcmp(keel_cold_err_format_chain(tree),
                      "[BOTH] two causes @ 24\n  [WRAP] context @ 21\n    [FIRST] original @ 20"
                      "\n  [NEST] nested @ 23\n    [SECOND] a \"quoted\" value @ 22") == 0,
          "aggregated frames are indented in preorder");
    check(std::strcmp(keel_cold_err_format_json(tree),
                      R"({"code":"BOTH","message":"two causes","site_id":24,"fields":[],"causes":[)"
                      R"({"code":"WRAP","message":"context","site_id":21,"fields":[],"causes":[)"
                      R"({"code":"FIRST","message":"original","site_id":20,"fields":[],"causes":[]}]},)"
                      R"({"code":"NEST","message":"nested","site_id":23,"fields":[],"causes":[)"
                      R"({"code":"SECOND","message":"a \"quoted\" value","site_id":22,"fields":[],"causes":[]}]}]})") == 0,
          "JSON preserves cause nesting and escapes messages");
    keel_cold_err_free(tree);
    check(keel_cold_err_live_count() == 0, "free releases all aggregated packets");

    auto a = keel_cold_err_new("A", "first", 31);
    auto b = keel_cold_err_new("B", "second", 32);
    const keel_cold_err_t leaves[] = {a, b};
    auto shared = keel_cold_err_aggregate("SHARED", "nested", 33, leaves, 2);
    auto left = keel_cold_err_context(shared, "LEFT", "context", 34);
    auto right = keel_cold_err_with_field(shared, "view", "right", false);
    auto separate = keel_cold_err_new("OTHER", "independent", 35);
    const keel_cold_err_t views[] = {left, separate, right, left};
    auto joined = keel_cold_err_aggregate("JOIN", "views", 36, views, 4);
    check(keel_cold_err_live_count() == 1 && keel_cold_err_depth(joined) == 4,
          "shared views and independent causes transfer their packets once");
    check(std::strcmp(keel_cold_err_format_chain(joined),
                      "[JOIN] views @ 36\n  [LEFT] context @ 34\n    [SHARED] nested @ 33"
                      "\n      [A] first @ 31\n      [B] second @ 32\n  [OTHER] independent @ 35"
                      "\n  [SHARED] nested (view=right) @ 33\n    [A] first @ 31\n    [B] second @ 32"
                      "\n  [LEFT] context @ 34\n    [SHARED] nested @ 33"
                      "\n      [A] first @ 31\n      [B] second @ 32") == 0,
          "each occurrence keeps its frame order, fields, and depth");
    keel_cold_err_free(joined);
    check(keel_cold_err_live_count() == 0, "free releases shared packets once");

    std::vector<keel_cold_err_t> packets;
    for (int i = 0; i < 150; ++i) packets.push_back(keel_cold_err_new("E", "short", 16));
    const std::string long_field(2048, 'x');
    auto large = keel_cold_err_with_field(packets.back(), "long", long_field.c_str(), false);
    check(std::strlen(keel_cold_err_format_chain(large)) == long_field.size() + std::strlen("[E] short (long=) @ 16"),
          "cold packets support fields larger than a slab cell");
    for (auto packet : packets) keel_cold_err_free(packet);
    check(keel_cold_err_live_count() == 0, "slab rollover leaves no live packets");
}

struct ColdGuardFaultScene {
    keel_cold_err_t root;
    keel_cold_err_t left;
    keel_cold_err_t right;
};

int64_t allocate_cold_error(void*) {
    auto error = keel_cold_err_new("COUNTER", "allocation counter", 0);
    keel_cold_err_free(error);
    return 1;
}

void test_cold_error_allocation_counter() {
    const int64_t limits[] = {INT64_MAX, INT64_MAX - 1, INT64_MIN, -1};
    for (auto limit : limits) {
        keel_cold_err_test_fail_alloc(limit);
        allocate_cold_error(nullptr);
        allocate_cold_error(nullptr);
        check(keel_cold_err_test_alloc_failures() == 0,
              "large and disabled allocation counters allow allocations without overflow");
    }
    for (int64_t limit = 0; limit <= 1; ++limit) {
        keel_cold_err_test_fail_alloc(limit);
        if (limit) allocate_cold_error(nullptr);
        int64_t trapped = 0;
        keel_rt_trap_try_call(allocate_cold_error, nullptr, nullptr, nullptr, &trapped);
        check(trapped == 1 && keel_cold_err_test_alloc_failures() == 1,
              "allocation countdown still injects exactly the requested failure");
        allocate_cold_error(nullptr);
        check(keel_cold_err_test_alloc_failures() == 1, "allocation failures are one-shot");
    }
    keel_cold_err_test_fail_alloc(-1);
    check(keel_cold_err_live_count() == 0, "counter boundary tests release every packet");
}

void test_cold_error_guard_aggregate_transfer() {
    // Dedicated blocks make an early free visible to ASan, even with slab reuse.
    const std::string message(512, 'g');
    auto guarded = keel_cold_err_new("GUARDED", message.c_str(), 40);
    auto other = keel_cold_err_new("OTHER", message.c_str(), 41);
    check(keel_cold_err_pin_packet(guarded) && keel_cold_err_pin_packet(guarded) &&
              keel_cold_err_pin_packet(other), "pin shared and independent aggregate children");
    auto left = keel_cold_err_context(guarded, "LEFT", "left view", 42);
    auto right = keel_cold_err_context(guarded, "RIGHT", "right view", 43);
    const keel_cold_err_t children[] = {left, other, right};
    auto tree = keel_cold_err_aggregate("TREE", "aggregate", 44, children, 3);
    auto nested = keel_cold_err_aggregate("NESTED", "aggregate", 45, &tree, 1);
    check(keel_cold_err_packet_pinned(nested) && keel_cold_err_same_packet(guarded, nested),
          "nested aggregation transfers pins and preserves guarded packet identity");
    keel_cold_err_free(nested);
    check(keel_cold_err_live_count() == 1 &&
              std::strcmp(keel_cold_err_message(guarded), message.c_str()) == 0,
          "destroying an aggregate cannot release armed guard storage");
    auto enriched = keel_cold_err_context(guarded, "AFTER", "still live", 46);
    check(std::strstr(keel_cold_err_format_chain(enriched), "[GUARDED]") != nullptr,
          "guarded views allocate and format through the current owner");
    auto again = keel_cold_err_aggregate("AGAIN", "guarded child", 47, &enriched, 1);
    check(keel_cold_err_live_count() == 1 && keel_cold_err_has_code(again, "AFTER"),
          "a surviving guarded view can be aggregated again");
    keel_cold_err_unpin_packet(guarded);
    keel_cold_err_free(guarded);
    keel_cold_err_unpin_packet(other);
    keel_cold_err_free(other);
    check(keel_cold_err_live_count() == 1 && keel_cold_err_packet_pinned(again),
          "every transferred pin protects the current aggregate");
    keel_cold_err_unpin_packet(guarded);
    keel_cold_err_free(guarded);
    check(keel_cold_err_live_count() == 0, "the final guard releases all aggregate storage");
}

void test_cold_error_overlapping_guarded_trees() {
    // Dedicated blocks let ASan see premature releases of either guarded view.
    const std::string message(512, 'g');
    auto a = keel_cold_err_new("A", message.c_str(), 48);
    check(keel_cold_err_pin_packet(a), "pin the first child");
    auto b = keel_cold_err_new("B", message.c_str(), 49);
    const keel_cold_err_t original_children[] = {a, b};
    auto tree = keel_cold_err_aggregate("TREE", message.c_str(), 50, original_children, 2);
    check(keel_cold_err_pin_packet(tree), "pin the original tree");

    auto c = keel_cold_err_new("C", message.c_str(), 51);
    const keel_cold_err_t new_children[] = {a, c};
    auto other = keel_cold_err_aggregate("OTHER", message.c_str(), 52, new_children, 2);
    check(keel_cold_err_has_code(tree, "A") && keel_cold_err_has_code(tree, "B") &&
              !keel_cold_err_has_code(tree, "C"), "the original guarded tree keeps A and B");
    check(keel_cold_err_has_code(other, "A") && keel_cold_err_has_code(other, "C") &&
              !keel_cold_err_has_code(other, "B"), "the new tree has its own A and C branch links");
    keel_cold_err_free(other);
    keel_cold_err_unpin_packet(a);
    keel_cold_err_free(a);
    check(keel_cold_err_packet_pinned(tree) && keel_cold_err_has_code(tree, "B") &&
              std::strstr(keel_cold_err_format_chain(tree), "\n  [B] ") != nullptr,
          "the tree guard keeps the original branch readable after child cleanup");
    keel_cold_err_unpin_packet(tree);
    keel_cold_err_free(tree);
    check(keel_cold_err_live_count() == 0, "the final guard releases both trees and their branches");
}

void test_cold_error_task_group() {
    auto first = keel_cold_err_new("FIRST", "first task", 53);
    auto second = keel_cold_err_new("SECOND", "second task", 54);
    auto nested = keel_cold_err_aggregate("NESTED", "second task wrapper", 55, &second, 1);
    keel_cold_err_link_cause(first, nested);
    auto group = keel_cold_err_group(first);
    auto context = keel_cold_err_context(group, "JOIN", "scope failed", 56);
    check(keel_cold_err_cause_count(context) == 2, "context preserves the task group cause count");

    auto tree = keel_cold_err_aggregate("OUTER", "outer aggregate", 57, &context, 1);
    std::vector<std::string> codes;
    for (auto cursor = keel_cold_err_first_frame(tree); cursor;
         cursor = keel_cold_err_next_frame(tree, cursor)) {
        codes.emplace_back(keel_cold_err_frame_code(cursor));
    }
    check(codes == std::vector<std::string>{"OUTER", "JOIN", "TASK_FAILED", "FIRST", "NESTED", "SECOND"},
          "task groups retain recorded cause order and nested aggregate frames");
    const char* ascii = keel_cold_err_format_chain(tree);
    check(std::strstr(ascii, "caused by: [FIRST]") && std::strstr(ascii, "caused by: [NESTED]"),
          "task causes retain their labels when rendered inside an aggregate");
    const char* json = keel_cold_err_format_json(tree);
    check(std::strstr(json, R"("causes":[{"code":"FIRST")") &&
              std::strstr(json, R"("causes":[{"code":"SECOND")"),
          "JSON renders the group and nested task causes");
    check(keel_cold_err_has_code(tree, "SECOND"), "outer aggregates can find nested task failures");
    keel_cold_err_free(tree);
    check(keel_cold_err_live_count() == 0, "free releases task causes with the aggregate");
}

int64_t group_causes_with_fault(void*) {
    auto first = keel_cold_err_new("FIRST", "first task", 58);
    auto second = keel_cold_err_new("SECOND", "second task", 59);
    keel_cold_err_link_cause(first, second);
    keel_cold_err_test_fail_alloc(0);
    return keel_cold_err_group(first);
}

void test_cold_error_task_group_allocation_failure() {
    int64_t trapped = 0;
    keel_rt_trap_try_call(group_causes_with_fault, nullptr, nullptr, nullptr, &trapped);
    check(trapped == 1 && keel_cold_err_test_alloc_failures() == 1 && keel_cold_err_live_count() == 0,
          "a task group allocation trap releases the detached cause list");
    keel_cold_err_test_fail_alloc(-1);
}

int64_t aggregate_shared_views_with_fault(void* arg) {
    auto* scene = static_cast<ColdGuardFaultScene*>(arg);
    scene->root = keel_cold_err_new("SHARED", "original packet", 40);
    scene->left = keel_cold_err_context(scene->root, "LEFT", "left view", 41);
    scene->right = keel_cold_err_context(scene->root, "RIGHT", "right view", 42);
    check(keel_cold_err_pin_packet(scene->root), "pin a guarded cold packet");
    keel_cold_err_test_fail_alloc(1);
    const keel_cold_err_t children[] = {scene->left, scene->right};
    keel_cold_err_aggregate("ARG", "aggregate", 43, children, 2);
    return 1;
}

void test_cold_error_guard_allocation_failure() {
    check(keel_cold_err_live_count() == 0, "cold guard fault starts without live packets");
    ColdGuardFaultScene scene{};
    int64_t trapped = 0;
    keel_rt_trap_try_call(aggregate_shared_views_with_fault, &scene, nullptr, nullptr, &trapped);
    check(trapped == 1 && keel_cold_err_test_alloc_failures() == 1 &&
              std::strcmp(keel_rt_last_trap_message(), "cold error branch allocation failed") == 0,
          "the branch-copy allocation failure traps after releasing its aggregate");
    check(keel_cold_err_live_count() == 1 && keel_cold_err_packet_pinned(scene.root),
          "the armed enrichment guard keeps the shared packet alive");

    // The aggregate child guard runs first, then the enrichment guard.
    keel_cold_err_free(scene.left);
    check(keel_cold_err_live_count() == 1,
          "child cleanup cannot free a packet pinned by an armed guard");
    keel_cold_err_unpin_packet(scene.root);
    keel_cold_err_free(scene.root);
    check(keel_cold_err_live_count() == 0,
          "the enrichment guard releases the shared packet exactly once");
    keel_cold_err_test_fail_alloc(-1);
}

void test_issue13_chunk_abi_and_borrow_guard() {
    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(65536);
    check(mgr != nullptr, "chunk mgr create should succeed");
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 64);
    check(ref.ptr != nullptr && keel_chunk_validate(ref), "allocated managed ref must validate");

    // O(1) bitmask header lookup
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ref.ptr);
    check(hdr != nullptr && hdr->mgr_id == mgr->mgr_id && hdr->live_objects == 1,
          "O(1) bitmask header lookup must recover chunk metadata");

    // Runtime RW borrow-count guard
    check(keel_borrow_read_begin(ref.ptr), "first shared read borrow should succeed");
    check(keel_borrow_read_begin(ref.ptr), "second shared read borrow should succeed");
    check(!keel_borrow_write_begin(ref.ptr), "mut write borrow during active read must conflict");
    keel_borrow_read_end(ref.ptr);
    keel_borrow_read_end(ref.ptr);

    check(keel_borrow_write_begin(ref.ptr), "exclusive write borrow should succeed once readers finish");
    check(!keel_borrow_read_begin(ref.ptr), "read borrow during active mut write must conflict");
    check(!keel_borrow_write_begin(ref.ptr), "reentrant mut write borrow must conflict");
    keel_borrow_write_end(ref.ptr);

    // Destroy advances generation and recycles chunk without munmap
    keel_chunk_mgr_destroy(mgr);
    check(!keel_chunk_validate(ref), "stale ref after destroy must fail generation validation");
    keel_chunk_mgr_dispose(mgr);
}

void test_issue12_runtime_core() {
    keel_domain_t dom;
    keel_domain_boot(&dom, 1, 1024, 42);
    check(dom.accepting_tasks && dom.rng_seed == 42, "domain should boot cleanly");

    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &dom, 0, 500000000LL, 512);
    check(scope.deadline_ns > 0, "task scope should compute monotonic deadline");
    check(keel_task_budget_charge(&scope, 300), "charge within budget should succeed");
    check(!keel_task_budget_charge(&scope, 300), "charge exceeding task budget should fail");
    check(dom.used_budget_bytes == 300, "domain ledger should reflect charged bytes");

    check(keel_rt_evaluate_trap("div_zero", "divide by 0") == KEEL_TRAP_ISOLATE_TASK,
          "normal trap must isolate single task");
    keel_rt_enter_shared_write_lock();
    check(keel_rt_evaluate_trap("oom", "budget") == KEEL_TRAP_POISON_AND_ABORT,
          "trap while holding shared write lock must escalate to PoisonAndAbort");
    keel_rt_exit_shared_write_lock();

    keel_domain_shutdown(&dom);
    check(!dom.accepting_tasks && dom.shutdown_count == 5 &&
              dom.shutdown_phases[0] == 1 && dom.shutdown_phases[4] == 5,
          "domain shutdown must execute all 5 reverse phases");
}

}  // namespace


static void test_rt_map_set_fixed_vec() {
    keel_map_i64_t m;
    keel_map_i64_init(&m, 0x123456789abcdef0ULL);
    for (int64_t i = 0; i < 40; ++i) check(keel_map_i64_put(&m, i, i * 10), "map put");
    int64_t out = 0;
    check(keel_map_i64_get(&m, 25, &out) && out == 250, "map get 25 == 250");
    check(keel_map_i64_remove(&m, 25) && !keel_map_i64_get(&m, 25, &out), "map remove 25");
    keel_map_i64_free(&m);

    keel_set_i64_t s;
    keel_set_i64_init(&s, 42);
    check(keel_set_i64_insert(&s, 7) && keel_set_i64_contains(&s, 7) && !keel_set_i64_contains(&s, 8), "set ops");
    keel_set_i64_free(&s);

    keel_fixed_vec_i64_t fv;
    keel_fixed_vec_i64_init(&fv, 2);
    check(keel_fixed_vec_i64_try_push(&fv, 10) && keel_fixed_vec_i64_try_push(&fv, 20), "fixed_vec push");
    check(!keel_fixed_vec_i64_try_push(&fv, 30), "fixed_vec rejects overflow");
    int64_t popped = 0;
    check(keel_fixed_vec_i64_pop(&fv, &popped) && popped == 20, "fixed_vec pop");
}


static void test_rt_atomic_mutex_rwlock() {
    keel_atomic_i64_t a = {0};
    keel_atomic_i64_store(&a, 10, KEEL_MEM_RELEASE);
    check(keel_atomic_i64_fetch_add(&a, 5, KEEL_MEM_ACQ_REL) == 10, "atomic fetch_add returns old");
    check(keel_atomic_i64_load(&a, KEEL_MEM_ACQUIRE) == 15, "atomic load == 15");
    int64_t exp = 15;
    check(keel_atomic_i64_cas(&a, &exp, 42, KEEL_MEM_SEQ_CST) && keel_atomic_i64_load(&a, KEEL_MEM_SEQ_CST) == 42, "atomic cas");

    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    check(keel_mutex_lock(&mtx), "mutex lock");
    keel_mutex_unlock(&mtx);
    keel_mutex_mark_poisoned(&mtx);
    check(!keel_mutex_lock(&mtx), "poisoned mutex rejects lock");

    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    check(keel_rwlock_read_lock(&rw) && keel_rwlock_read_lock(&rw), "rwlock multiple readers");
    keel_rwlock_read_unlock(&rw);
    keel_rwlock_read_unlock(&rw);
    check(keel_rwlock_write_lock(&rw), "rwlock write lock");
    keel_rwlock_write_unlock(&rw);
}


static int g_timer_fired_count = 0;
static void on_manual_timer(void* ctx) { (void)ctx; g_timer_fired_count++; }
static bool dummy_fuzz_target(const uint8_t* data, size_t len, keel_test_domain_t* td) {
    (void)data; (void)td;
    return len > 0;
}

static void test_rt_manual_clock_test_domain_fuzz_bench() {
    keel_test_domain_t td;
    keel_test_domain_init(&td, 1337);
    g_timer_fired_count = 0;
    check(keel_manual_clock_schedule(&td.clock, 500, on_manual_timer, nullptr), "schedule timer");
    check(keel_manual_clock_advance(&td.clock, 400) == 0 && g_timer_fired_count == 0, "timer not fired early");
    check(keel_manual_clock_advance(&td.clock, 100) == 1 && g_timer_fired_count == 1, "timer fires at 500ns");

    char err[128];
    check(keel_test_domain_audit(&td, err, sizeof(err)), "clean TestDomain passes audit");
    td.live_objects = 1;
    check(!keel_test_domain_audit(&td, err, sizeof(err)), "leaked object fails TestDomain audit");

    int64_t samples[10] = {50, 10, 90, 20, 80, 30, 70, 40, 60, 100};
    auto bstats = keel_bench_compute_percentiles(samples, 10);
    check(bstats.p50_ns == 60 && bstats.p99_ns == 100 && keel_black_box_i64(42) == 42, "bench percentiles + black_box");

    uint64_t fail_iter = 0;
    check(keel_fuzz_run(99, 32, dummy_fuzz_target, &fail_iter), "fuzz runner passes 32 clean iterations");
}


struct SimLog {
    int64_t payloads[16];
    size_t count = 0;
};
static void on_sim_msg(uint32_t dst, uint32_t src, int64_t payload, void* ctx) {
    (void)dst; (void)src;
    auto* log = (SimLog*)ctx;
    if (log->count < 16) log->payloads[log->count++] = payload;
}

static void test_rt_sim_universe_net_and_storage() {
    // 1. Deterministic replay: two universes with same seed produce identical delivery & timestamps
    auto run_sim = [](uint64_t seed, SimLog& log, int64_t& final_time) {
        keel_sim_universe_t u;
        keel_sim_universe_init(&u, seed, 50);
        auto n0 = keel_sim_spawn_node(&u, nullptr);
        auto n1 = keel_sim_spawn_node(&u, nullptr);
        // Asymmetric partition: n0 -> n1 blocked, n1 -> n0 allowed
        keel_sim_net_partition(&u, n0.node_id, n1.node_id, true);
        keel_sim_net_send(&u, n0.node_id, n1.node_id, 10, 5, 111, on_sim_msg, &log);  // dropped
        keel_sim_net_send(&u, n1.node_id, n0.node_id, 20, 15, 222, on_sim_msg, &log); // delivered
        keel_sim_net_send(&u, n1.node_id, n0.node_id, 5, 10, 333, on_sim_msg, &log);  // delivered earlier
        keel_sim_run_until_idle(&u);
        final_time = u.now_ns;
        check(u.dropped_count == 1 && u.delivered_count == 2, "asymmetric partition drops 1, delivers 2");
    };
    SimLog log1, log2;
    int64_t t1 = 0, t2 = 0;
    run_sim(20261125ULL, log1, t1);
    run_sim(20261125ULL, log2, t2);
    check(t1 == t2 && log1.count == 2 && log2.count == 2 &&
          log1.payloads[0] == log2.payloads[0] && log1.payloads[1] == log2.payloads[1],
          "SimUniverse deterministic replay matches bit-for-bit");

    // 2. POSIX 4KB SimStorage separated file-data fsync vs dir fsync power-loss crash model
    keel_sim_storage_t st;
    keel_sim_storage_init(&st);
    int fd1 = keel_sim_storage_create(&st, "wal.log");
    int fd2 = keel_sim_storage_create(&st, "unsynced.tmp");
    uint8_t page_a[KEEL_SIM_PAGE_SIZE], page_b[KEEL_SIM_PAGE_SIZE], rd[KEEL_SIM_PAGE_SIZE];
    memset(page_a, 0xAA, sizeof(page_a));
    memset(page_b, 0xBB, sizeof(page_b));
    check(keel_sim_storage_write_page(&st, fd1, 0, page_a), "write page 0");
    keel_sim_storage_fsync_file(&st, fd1);
    keel_sim_storage_fsync_dir(&st);  // makes wal.log & unsynced.tmp durable
    int fd3 = keel_sim_storage_create(&st, "lost_after_crash.log");  // NOT dir-fsync'd!
    (void)fd3;
    check(keel_sim_storage_write_page(&st, fd1, 0, page_b), "overwrite page 0 without fsync");
    keel_sim_storage_crash_and_reboot(&st);
    check(keel_sim_storage_file_exists(&st, "wal.log"), "dir-fsync'd file survives crash");
    check(!keel_sim_storage_file_exists(&st, "lost_after_crash.log"), "non-dir-fsync'd file lost on crash");
    check(keel_sim_storage_read_page(&st, fd1, 0, rd) && rd[0] == 0xAA && rd[4095] == 0xAA,
          "unflushed page write reverted to last fsync'd 4KB page");
    (void)fd2;
}


static void test_rt_std_alloc_and_chunk_pool() {
    // 1. FixedBufferAllocator (@no_alloc stack buffer)
    alignas(16) uint8_t stack_buf[65];
    keel_fixed_buf_alloc_t fba;
    keel_fixed_buf_alloc_init(&fba, stack_buf + 1, sizeof(stack_buf) - 1);
    keel_allocator_t fa = keel_fixed_buf_allocator(&fba);
    keel_alloc_err_t err = KEEL_ALLOC_OK;
    void* p1 = fa.alloc(fa.ctx, {32, 16}, &err);
    check(p1 == stack_buf + 16 && err == KEEL_ALLOC_OK,
          "FixedBufferAllocator aligns allocations from an unaligned base");
    void* p2 = fa.alloc(fa.ctx, {48, 8}, &err);
    check(p2 == nullptr && err == KEEL_ALLOC_OOM, "FixedBufferAllocator returns OOM when full");

    // 2. FaultInjectAllocator deterministic OOM injection
    keel_fault_alloc_t fault;
    keel_fault_alloc_init(&fault, keel_system_allocator(), 1, 0);
    keel_allocator_t fla = keel_fault_allocator(&fault);
    void* okp = fla.alloc(fla.ctx, {64, 8}, &err);
    check(okp != nullptr && err == KEEL_ALLOC_OK, "FaultInjectAllocator allows first alloc");
    void* failp = fla.alloc(fla.ctx, {64, 8}, &err);
    check(failp == nullptr && err == KEEL_ALLOC_OOM && fault.injected_failures == 1, "FaultInjectAllocator injects OOM on 2nd alloc");
    fla.free(fla.ctx, okp, 64, 8);

    // 3. 64KB ChunkPool reuse + freeze_chunk isolation
    keel_chunk_pool_t pool;
    keel_chunk_pool_init(&pool);
    void* c1 = keel_chunk_pool_acquire_64k(&pool);
    check(c1 != nullptr && (((uintptr_t)c1) & (KEEL_CHUNK_SIZE - 1)) == 0, "ChunkPool 64KB alignment");
    keel_chunk_pool_release_64k(&pool, c1, true);
    void* c2 = keel_chunk_pool_acquire_64k(&pool);
    check(c2 == c1 && pool.total_reused == 1, "ChunkPool reuses released 64KB chunk");
    keel_chunk_pool_freeze_64k(&pool, c2);
    keel_chunk_pool_release_64k(&pool, c2, false);
    check(pool.free_count == 0 && keel_chunk_pool_is_frozen(&pool, c2), "Frozen chunk is never recycled");
    keel_chunk_pool_destroy(&pool);
}


static int g_waker_hits = 0;
static void on_sync_wake(void* ctx) { (void)ctx; g_waker_hits++; }
static int g_sf_loader_runs = 0;
static int64_t sf_load(int64_t key, void* ctx) { (void)ctx; g_sf_loader_runs++; return key * 100; }

static void test_rt_std_sync_primitives() {
    // 1. WaitQueue + Waker
    g_waker_hits = 0;
    keel_wait_queue_t q;
    keel_wait_queue_init(&q);
    keel_wait_node_t n1 = {{nullptr, on_sync_wake}, 1, 0, false, nullptr};
    keel_wait_node_t n2 = {{nullptr, on_sync_wake}, 2, 0, false, nullptr};
    keel_wait_queue_push(&q, &n1);
    keel_wait_queue_push(&q, &n2);
    check(keel_wait_queue_remove(&q, &n1) && q.count == 1, "WaitQueue removes canceled node cleanly");
    check(keel_wait_queue_wake_all(&q) == 1 && g_waker_hits == 1 && n2.woken, "WaitQueue wakes remaining waiter");

    // 2. oneshot / watch / broadcast (with Lagged)
    keel_oneshot_i64_t os;
    keel_oneshot_i64_init(&os);
    int64_t v = 0;
    check(keel_oneshot_i64_send(&os, 77) && !keel_oneshot_i64_send(&os, 88), "oneshot single-send");
    check(keel_oneshot_i64_try_recv(&os, &v) && v == 77, "oneshot recv");

    keel_watch_i64_t wt;
    keel_watch_i64_init(&wt, 10);
    uint64_t ver = 0;
    check(keel_watch_i64_changed(&wt, &ver, &v) && v == 10, "watch initial");
    check(!keel_watch_i64_changed(&wt, &ver, &v), "watch unchanged");
    keel_watch_i64_send(&wt, 20);
    check(keel_watch_i64_changed(&wt, &ver, &v) && v == 20, "watch updated");

    keel_broadcast_i64_t bc;
    keel_broadcast_i64_init(&bc);
    for (int64_t i = 0; i < 20; ++i) keel_broadcast_i64_send(&bc, i);
    uint64_t cur = 0, skipped = 0;
    check(keel_broadcast_i64_try_recv(&bc, &cur, &v, &skipped) == KEEL_BCAST_LAGGED && skipped == 4, "broadcast detects Lagged");
    check(keel_broadcast_i64_try_recv(&bc, &cur, &v, &skipped) == KEEL_BCAST_OK && v == 4, "broadcast resumes at oldest");

    // 3. UpgradableRwLock & SingleFlight
    keel_upgradable_rwlock_t urw;
    keel_upgradable_rwlock_init(&urw);
    check(keel_upgradable_rwlock_try_read(&urw) && keel_upgradable_rwlock_try_upgradable(&urw), "reader + upgrader coexist");
    check(!keel_upgradable_rwlock_upgrade_to_write(&urw), "cannot upgrade while reader active");
    keel_upgradable_rwlock_read_unlock(&urw);
    check(keel_upgradable_rwlock_upgrade_to_write(&urw), "upgrade succeeds when readers == 0");
    keel_upgradable_rwlock_write_unlock(&urw);

    keel_singleflight_t sf;
    keel_singleflight_init(&sf);
    g_sf_loader_runs = 0;
    bool sh1 = true, sh2 = false;
    check(keel_singleflight_do(&sf, 7, sf_load, nullptr, &sh1) == 700 && !sh1, "singleflight leader runs loader");
    check(keel_singleflight_do(&sf, 7, sf_load, nullptr, &sh2) == 700 && sh2 && g_sf_loader_runs == 1, "singleflight coalesces");
}


static int dash_fail_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    (void)c; (void)arg; (void)out;
    return 503;  // Business error triggers Fail-Fast
}
static int dash_slow_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    auto* saw_cancel = (bool*)arg;
    *saw_cancel = keel_cancel_is_canceled(c);
    *out = *saw_cancel ? -1 : 99;
    return *saw_cancel ? -1 : 0;
}
static int race_fast_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    (void)c; (void)arg;
    *out = 777;
    return 0;
}

static void test_rt_task_scope_cancel_and_supervisor() {
    // 1. Fail-Fast task.scope (Appendix A.5 fetch_dashboard pattern)
    keel_task_scope_group_t grp;
    keel_task_scope_group_init(&grp, nullptr, 0);
    bool sibling_canceled = false;
    check(keel_task_scope_spawn(&grp, dash_fail_branch, nullptr) == 0 &&
              keel_task_scope_spawn(&grp, dash_slow_branch, &sibling_canceled) == 1,
          "untimed scope admits both fail-fast branches");
    int err = keel_task_scope_join_all(&grp);
    check(err == 503 && grp.fail_fast_triggered && sibling_canceled, "task.scope Fail-Fast cancels sibling immediately");

    // 2. CancelSource nested propagation + .shielded immunity
    keel_cancel_source_t src;
    keel_cancel_source_init(&src);
    keel_cancel_state_t child, shielded;
    keel_cancel_init(&child, keel_cancel_source_token(&src), 0);
    keel_cancel_init_shielded(&shielded, 5000);
    keel_cancel_source_cancel(&src);
    check(keel_cancel_is_canceled(&child), "CancelSource cancels nested child");
    check(!keel_cancel_is_canceled(&shielded), ".shielded scope ignores parent cancellation");

    // 3. task.race cancels losing branch
    keel_task_scope_group_t rgrp;
    keel_task_scope_group_init(&rgrp, nullptr, 0);
    bool loser_canceled = false;
    keel_task_scope_spawn(&rgrp, race_fast_branch, nullptr);
    keel_task_scope_spawn(&rgrp, dash_slow_branch, &loser_canceled);
    size_t widx = 99;
    int64_t wval = 0;
    check(keel_task_scope_race(&rgrp, &widx, &wval) == 0 && widx == 0 && wval == 777 && loser_canceled,
          "task.race picks winner and cancels loser");

    // 4. Supervisor detached pool backpressure & frozen-chunk alert
    keel_supervisor_t sup;
    keel_supervisor_init(&sup, 1);
    keel_chunk_pool_t pool;
    keel_chunk_pool_init(&pool);
    void* ch = keel_chunk_pool_acquire_64k(&pool);
    keel_supervisor_shutdown_and_drain(&sup, &pool, ch);
    check(sup.stopping && sup.frozen_chunk_alerts == 1 && keel_chunk_pool_is_frozen(&pool, ch),
          "Supervisor shutdown freezes stuck I/O chunk");
    check(keel_supervisor_spawn_detached(&sup, nullptr, nullptr) == KEEL_SPAWN_SHUTTING_DOWN,
          "Stopped Supervisor rejects new detached tasks");
    // The simulated native I/O owner has finished with its frozen chunk.
    keel_chunk_pool_release_64k(&pool, ch, false);
    keel_chunk_pool_destroy(&pool);
}


struct MemReaderCtx { const uint8_t* data; size_t len; size_t pos; };
static keel_io_err_t mem_read_fn(void* ctx, uint8_t* buf, size_t len, size_t* out_n) {
    auto* m = (MemReaderCtx*)ctx;
    if (m->pos >= m->len) { *out_n = 0; return KEEL_IO_EOF; }
    size_t n = (m->len - m->pos) < len ? (m->len - m->pos) : len;
    memcpy(buf, m->data + m->pos, n);
    m->pos += n;
    *out_n = n;
    return KEEL_IO_OK;
}

struct PartialWriterCtx { size_t max_before_cancel; size_t written; keel_cancel_state_t* cancel; };
static keel_io_err_t partial_write_fn(void* ctx, const uint8_t* buf, size_t len, size_t* out_n) {
    (void)buf;
    auto* w = (PartialWriterCtx*)ctx;
    size_t chunk = len < 4 ? len : 4;
    w->written += chunk;
    *out_n = chunk;
    if (w->written >= w->max_before_cancel && w->cancel) keel_cancel_trigger(w->cancel);
    return KEEL_IO_OK;
}

static int g_conn_destroyed_count = 0;
static void on_conn_destroy(int fd) { (void)fd; g_conn_destroyed_count++; }

static void test_rt_io_epoll_transfer_and_connpool() {
    // 1. Real Linux epoll IoEngine over OS pipe + idempotent shielded close
    keel_io_engine_t eng;
    check(keel_io_engine_init(&eng), "epoll IoEngine init");
    int fds[2] = {-1, -1};
#if defined(_WIN32)
    check(_pipe(fds, 256, _O_BINARY) == 0, "create OS pipe");
#else
    check(pipe(fds) == 0, "create OS pipe");
#endif
    int tag_val = 42;
    check(keel_io_engine_watch_read(&eng, fds[0], &tag_val), "epoll watch read fd");
    const char msg[] = "ping";
#if defined(_WIN32)
    check(_write(fds[1], msg, 4) == 4, "write to pipe");
#else
    check(write(fds[1], msg, 4) == 4, "write to pipe");
#endif
    void* ready[4] = {};
    check(keel_io_engine_poll(&eng, ready, 4, 100) == 1 && ready[0] == &tag_val, "epoll wakes on readable pipe");
#if defined(_WIN32)
    check(keel_io_engine_watch_read(&eng, fds[0], &tag_val), "watch the same fd twice");
    check(keel_io_engine_watch_read(&eng, fds[1], nullptr), "watch another fd");
#endif
    check(keel_io_engine_close_shielded(&eng, &fds[0]) == KEEL_IO_OK && fds[0] == -1, "shielded close fd0");
#if defined(_WIN32)
    check(eng.watch_count == 1 && eng.watches[0].fd == fds[1], "close removes all watches for the fd");
#endif
    check(keel_io_engine_close_shielded(&eng, &fds[0]) == KEEL_IO_OK, "shielded close is idempotent");
    keel_io_engine_close_shielded(&eng, &fds[1]);
    keel_io_engine_destroy(&eng);

    // 2. read_all_bounded enforces max_bytes with LimitExceeded
    const uint8_t payload[21] = "0123456789abcdefghij";
    MemReaderCtx rctx{payload, 20, 0};
    uint8_t out[16];
    size_t out_n = 0;
    check(keel_io_read_all_bounded({&rctx, mem_read_fn}, out, 10, &out_n) == KEEL_IO_LIMIT_EXCEEDED,
          "read_all_bounded returns LimitExceeded");

    // 3. write_all returns exact partial transferred count on mid-write cancel + ConnPool Tainted eviction
    keel_cancel_state_t cs;
    keel_cancel_init(&cs, nullptr, 0);
    PartialWriterCtx wctx{8, 0, &cs};
    auto te = keel_io_write_all({&wctx, partial_write_fn}, payload, 20, &cs);
    check(te.cause == KEEL_IO_CANCELED && te.transferred == 8, "TransferErr preserves exact transferred=8 on cancel");

    keel_conn_pool_t cp;
    keel_conn_pool_init(&cp, 4);
    g_conn_destroyed_count = 0;
    int s0 = keel_conn_pool_acquire(&cp, nullptr);
    keel_conn_pool_mark_tainted(&cp, s0);
    keel_conn_pool_release(&cp, s0, on_conn_destroy);
    check(cp.evicted_tainted_count == 1 && g_conn_destroyed_count == 1, "ConnPool evicts tainted connection");
}


static void test_rt_std_fs_path_mem_embed_sim_mount() {
    // 1. PathView NUL & traversal security guards
    check(keel_path_validate({"../etc/passwd", 13}) == KEEL_IO_PERMISSION_DENIED, "PathView blocks `..` traversal");
    check(keel_path_validate({"/etc/passwd", 11}) == KEEL_IO_PERMISSION_DENIED, "PathView blocks absolute path escape");
    check(keel_path_validate({"bad\0name", 8}) == KEEL_IO_INVALID_PATH, "PathView rejects embedded NUL");
    check(keel_path_validate({"data/cfg.json", 13}) == KEEL_IO_OK, "PathView accepts clean relative UTF-8 path");

    // 2. MemFs + monotonic read_only() narrowing
    keel_memfs_t mfs;
    keel_memfs_init(&mfs);
    keel_fs_t fs = keel_memfs_as_fs(&mfs);
    const uint8_t hello[] = "keel-fs";
    check(fs.write_atomic(fs.ctx, fs.read_only, {"a.txt", 5}, hello, 7) == KEEL_IO_OK, "MemFs write_atomic");
    keel_fs_t ro = keel_fs_read_only(fs);
    check(ro.write_atomic(ro.ctx, ro.read_only, {"b.txt", 5}, hello, 7) == KEEL_IO_READ_ONLY, "read_only() blocks writes");
    uint8_t buf[32]; size_t n = 0;
    check(ro.read_bounded(ro.ctx, {"a.txt", 5}, buf, sizeof(buf), &n) == KEEL_IO_OK && n == 7 && memcmp(buf, "keel-fs", 7) == 0,
          "read_only() reads cleanly");

    // 3. EmbedFs + MountFs VFS routing
    static const uint8_t asset_bytes[] = "v0.1";
    keel_embed_entry_t e_entries[1] = {{"ver.txt", asset_bytes, 4}};
    keel_embedfs_t efs = {e_entries, 1};
    keel_mountfs_t mnt;
    keel_mountfs_init(&mnt);
    check(keel_mountfs_mount(&mnt, "assets", keel_embedfs_as_fs(&efs)), "mount EmbedFs at /assets");
    check(keel_mountfs_mount(&mnt, "tmp", fs), "mount MemFs at /tmp");
    keel_fs_t vfs = keel_mountfs_as_fs(&mnt);
    check(vfs.read_bounded(vfs.ctx, {"assets/ver.txt", 14}, buf, sizeof(buf), &n) == KEEL_IO_OK && n == 4, "MountFs routes assets");
    check(vfs.write_atomic(vfs.ctx, vfs.read_only, {"assets/x", 8}, hello, 7) == KEEL_IO_READ_ONLY, "MountFs preserves EmbedFs read-only");

    // 4. SimFs AtomicFile commit survives crash
    keel_sim_storage_t st;
    keel_sim_storage_init(&st);
    keel_simfs_t sfs = {&st};
    keel_fs_t sf = keel_simfs_as_fs(&sfs);
    check(sf.write_atomic(sf.ctx, sf.read_only, {"state.bin", 9}, hello, 7) == KEEL_IO_OK, "SimFs write_atomic");
    keel_sim_storage_crash_and_reboot(&st);
    check(sf.read_bounded(sf.ctx, {"state.bin", 9}, buf, 7, &n) == KEEL_IO_OK && memcmp(buf, "keel-fs", 7) == 0,
          "SimFs AtomicFile commit survives power-loss crash");

    keel_memfs_destroy(&mfs);
}


static void test_rt_multithreaded_atomic_and_mutex() {
    keel_atomic_i64_t counter = {0};
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    int64_t guarded_sum = 0;

    std::vector<std::thread> threads;
    for (int t = 0; t < 4; ++t) {
        threads.emplace_back([&]() {
            for (int i = 0; i < 1000; ++i) {
                keel_atomic_i64_fetch_add(&counter, 1, KEEL_MEM_RELAXED);
                check(keel_mutex_lock(&mtx), "mt mutex lock");
                guarded_sum += 1;
                keel_mutex_unlock(&mtx);
            }
        });
    }
    for (auto& th : threads) th.join();
    check(keel_atomic_i64_load(&counter, KEEL_MEM_SEQ_CST) == 4000, "4-thread Atomic fetch_add == 4000");
    check(guarded_sum == 4000, "4-thread Mutex guarded_sum == 4000");
}

static void test_stage1_cli_helpers() {
    const auto check_allocated_path = [](const char* path, const char* expected, const char* message) {
        check(path && std::strcmp(path, expected) == 0, message);
        std::free(const_cast<char*>(path));
    };
    check_allocated_path(keel_path_dirname("file.kir"), ".", "dirname of a basename");
    check_allocated_path(keel_path_dirname(""), ".", "dirname of an empty path");
    check_allocated_path(keel_path_dirname("a/b/file.kir"), "a/b", "dirname with forward slashes");
    check_allocated_path(keel_path_dirname("a\\b\\file.kir"), "a\\b", "dirname with backslashes");
    check_allocated_path(keel_path_dirname("a/b///"), "a", "dirname ignores trailing separators");
    check_allocated_path(keel_path_dirname("/file.kir"), "/", "dirname preserves POSIX root");
    check_allocated_path(keel_path_dirname("C:\\file.kir"), "C:\\", "dirname preserves drive root");

    check_allocated_path(keel_path_join("a", "b"), "a/b", "join relative paths");
    check_allocated_path(keel_path_join("a///", "b"), "a/b", "join removes duplicate separators");
    check_allocated_path(keel_path_join("a\\", "b"), "a/b", "join uses forward slash after a backslash");
    check_allocated_path(keel_path_join("", "b"), "b", "join with empty base");
    check_allocated_path(keel_path_join("a", ""), "a", "join with empty suffix");
    check_allocated_path(keel_path_join("/", "b"), "/b", "join preserves POSIX root");
    check_allocated_path(keel_path_join("C:\\", "b"), "C:/b", "join preserves drive root");
    check_allocated_path(keel_path_join("a", "/b"), "/b", "absolute suffix replaces base");
    check_allocated_path(keel_path_join("a", "C:\\b"), "C:\\b", "absolute drive suffix replaces base");
    check_allocated_path(keel_path_join("a", "\\\\server\\share"), "\\\\server\\share",
                         "absolute UNC suffix replaces base");

#if defined(_WIN32)
    check(keel_run_cmd("exit /b 0") == 0, "run command reports success");
    check(keel_run_cmd("exit /b 7") == 7, "run command reports nonzero exit");
#else
    check(keel_run_cmd("exit 0") == 0, "run command reports success");
    check(keel_run_cmd("exit 7") == 7, "run command decodes nonzero exit");
    check(keel_run_cmd("kill -TERM $$") == 128 + SIGTERM, "run command decodes signal termination");
#endif

    const std::string file = ".keel_runtime_remove_file_test";
    {
        std::ofstream stream(file);
        stream << "keel";
        check(stream.good(), "create a file for remove_file");
    }
    check(keel_remove_file(file.c_str()) == 0 && !std::filesystem::exists(file), "remove an existing file");
    check(keel_remove_file(file.c_str()) == -1, "removing a missing file reports failure");

    const char* name = "KEEL_WAVE1_TEST_ENV";
#if defined(_WIN32)
    check(_putenv_s(name, "stage1-value") == 0, "set runtime test environment value");
#else
    check(setenv(name, "stage1-value", 1) == 0, "set runtime test environment value");
#endif
    check(std::strcmp(keel_env_get(name), "stage1-value") == 0, "read environment value");
#if defined(_WIN32)
    check(_putenv_s(name, "") == 0, "unset runtime test environment value");
#else
    check(unsetenv(name) == 0, "unset runtime test environment value");
#endif
    check(std::strcmp(keel_env_get(name), "") == 0, "missing environment value is empty");
    check(std::strcmp(keel_env_get(nullptr), "") == 0, "null environment name is empty");
}

static void test_stage1_path_realpath_and_temp_dir() {
    namespace fs = std::filesystem;
    const char* cwd = keel_path_realpath(".");
    check(*cwd && fs::path(cwd).is_absolute() && fs::equivalent(cwd, fs::current_path()),
          "realpath resolves the current directory to an absolute path");
    if (*cwd) std::free(const_cast<char*>(cwd));
    check(!*keel_path_realpath(nullptr) && !*keel_path_realpath(""), "realpath rejects missing input");

    const char* prefix = "keel runtime test-";
    const char* first = keel_make_temp_dir(prefix);
    const char* second = keel_make_temp_dir(prefix);
    check(*first && *second && std::strcmp(first, second) != 0, "temporary directories have unique names");
    for (const char* path : {first, second}) {
        if (!*path) continue;
        check(fs::is_directory(path) && fs::path(path).filename().string().starts_with(prefix),
              "temporary directory exists and starts with the requested prefix");
        const auto parent = fs::path(path).parent_path();
#if defined(_WIN32)
        check(fs::equivalent(parent, fs::temp_directory_path()), "temporary directory uses the Windows temp path");
#else
        const char* tmpdir = std::getenv("TMPDIR");
        check(fs::equivalent(parent, tmpdir && *tmpdir ? tmpdir : "/tmp"), "temporary directory uses TMPDIR or /tmp");
#endif
        check(keel_remove_dir(path) == 0 && !fs::exists(path), "remove an empty temporary directory");
        std::free(const_cast<char*>(path));
    }
}

int main() {
    test_wasm_host_bridge();
    test_issue12_runtime_core();
    test_issue13_chunk_abi_and_borrow_guard();
    test_german_text();
    test_collection_versions_and_pins();
    test_cold_error_packet();
    test_cold_error_allocation_counter();
    test_cold_error_guard_aggregate_transfer();
    test_cold_error_overlapping_guarded_trees();
    test_cold_error_task_group();
    test_cold_error_task_group_allocation_failure();
    test_cold_error_guard_allocation_failure();
    test_issue15_stackful_coro_and_task_mgr();

    test_rt_map_set_fixed_vec();
    test_rt_atomic_mutex_rwlock();
    test_rt_manual_clock_test_domain_fuzz_bench();
    test_rt_sim_universe_net_and_storage();
    test_rt_std_alloc_and_chunk_pool();
    test_rt_std_sync_primitives();
    test_rt_task_scope_cancel_and_supervisor();
    test_rt_io_epoll_transfer_and_connpool();
    test_rt_std_fs_path_mem_embed_sim_mount();
    test_rt_multithreaded_atomic_and_mutex();
    test_stage1_cli_helpers();
    test_stage1_path_realpath_and_temp_dir();
    if (g_failed == 0) {
        std::cout << "All keel runtime tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " runtime test(s) failed.\n";
    return 1;
}
