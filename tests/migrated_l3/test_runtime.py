"""Port the 25 cases in tests/test_runtime.cpp to a keelc-built C99 ABI probe.

Run with python3 tests/migrated_l3/test_runtime.py /path/to/keelc.
The C99 cases preserve the original runtime checks and the four compile-time
layout assertions. This gate exercises the C declarations of the runtime ABI.
The original also compiled their C++ declarations and had an optional CMake
target that ran the cold-packet lifetime checks under native sanitizers.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


INCLUDE_DIR = Path(__file__).resolve().parents[2] / "include"
SUCCESS = "All keel runtime tests passed!"

KEEL_MAIN = """\
package runtime_probe

extern "c" fn keel_test_runtime_cases() -> i64

fn main() -> i64 {
    return unsafe { keel_test_runtime_cases() }
}
"""

C_PROBE = r"""#define _POSIX_C_SOURCE 200809L
#define _DARWIN_C_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <process.h>
#include <windows.h>
#else
#include <pthread.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>
#endif
/* The public runtime headers use C11 atomics and alignment in their ABI.
 * Keep those declarations intact in the C99 caller. */
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_sim.h"
#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_wasm.h"
#pragma clang diagnostic pop
/* Stage-1 helpers declared as foreign functions by the compiler itself. */
int64_t keel_run_cmd(const char* cmd);
int64_t keel_remove_file(const char* path);
int64_t keel_remove_dir(const char* path);
int64_t keel_file_exists(const char* path);
const char* keel_path_dirname(const char* path);
const char* keel_path_join(const char* a, const char* b);
const char* keel_path_realpath(const char* path);
const char* keel_make_temp_dir(const char* prefix);
const char* keel_env_get(const char* name);
#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))
/* These typedefs fail compilation on an ABI change, including release builds. */
typedef char keel_str_must_be_24_bytes[sizeof(keel_str_t) == 24 ? 1 : -1];
typedef char keel_gbytes_must_be_24_bytes[sizeof(keel_german_bytes_t) == 24 ? 1 : -1];
typedef char vec_version_and_pin_must_be_32_bits[
    sizeof(((keel_vec_i64_t*)0)->version) == 4 && sizeof(((keel_vec_i64_t*)0)->iter_pin) == 4 ? 1 : -1];
typedef char map_version_and_pin_must_be_32_bits[
    sizeof(((keel_map_i64_t*)0)->version) == 4 && sizeof(((keel_map_i64_t*)0)->iter_pin) == 4 ? 1 : -1];
typedef struct { char prefix; int64_t value; } I64Alignment;
/* Fail before dereferencing an invalid result or making a dependent runtime call. */
static void check(bool condition, const char* message, int line) {
    if (condition) return;
    fprintf(stderr, "[FAIL] runtime_probe.c:%d: %s\n", line, message);
    exit(EXIT_FAILURE);
}
#define CHECK(condition) check((condition), #condition, __LINE__)
typedef struct { int values[259]; size_t count; } WakerLog;
typedef struct { WakerLog* log; int value; uint32_t next_waker; } WasmWakerFrame;
static void resume_wasm_frame(void* raw) {
    WasmWakerFrame* frame = raw;
    CHECK(frame->log->count < ARRAY_COUNT(frame->log->values));
    frame->log->values[frame->log->count++] = frame->value;
}
static void suspend_wasm_frame_again(void* raw) {
    WasmWakerFrame* frame = raw;
    resume_wasm_frame(frame);
    ++frame->value;
    frame->next_waker = keel_wasm_register_waker(frame, resume_wasm_frame);
    keel_wasm_wake(frame->next_waker);
    CHECK(keel_wasm_step() == 0);
}

static void test_wasm_host_bridge(void) {
    WakerLog log = {0};
    WasmWakerFrame first = {&log, 1, 0};
    WasmWakerFrame second = {&log, 2, 0};
    uint32_t first_id = keel_wasm_register_waker(&first, resume_wasm_frame);
    uint32_t second_id = keel_wasm_register_waker(&second, suspend_wasm_frame_again);
    CHECK(first_id && second_id && first_id != second_id);
    CHECK(keel_wasm_register_waker(NULL, NULL) == 0);
    CHECK(keel_wasm_step() == 0);
    keel_wasm_wake(second_id);
    keel_wasm_wake(second_id);
    keel_wasm_wake(0);
    keel_wasm_wake(first_id);
    CHECK(log.count == 0);
    CHECK(keel_wasm_step() == 2 && log.count == 2 && log.values[0] == 2 && log.values[1] == 1);
    CHECK(second.next_waker && second.next_waker != second_id);
    keel_wasm_wake(first_id);
    keel_wasm_wake(second_id);
    CHECK(keel_wasm_step() == 1 && log.count == 3 && log.values[0] == 2 && log.values[1] == 1 && log.values[2] == 3);
    CHECK(keel_wasm_step() == 0);
    // Force the ring to wrap and reuse the slots of the consumed IDs.
    uint32_t ids[256];
    for (size_t i = 0; i < ARRAY_COUNT(ids); ++i) {
        uint32_t id = keel_wasm_register_waker(&first, resume_wasm_frame);
        CHECK(id && id != first_id && id != second_id);
        ids[i] = id;
    }
    CHECK(keel_wasm_register_waker(&first, resume_wasm_frame) == 0);
    keel_wasm_wake(first_id);
    keel_wasm_wake(second_id);
    CHECK(keel_wasm_step() == 0);
    for (size_t i = 0; i < ARRAY_COUNT(ids); ++i) {
        keel_wasm_wake(ids[i]);
        keel_wasm_wake(ids[i]);
    }
    CHECK(keel_wasm_step() == ARRAY_COUNT(ids) && log.count == 3 + ARRAY_COUNT(ids));
    CHECK(keel_wasm_step() == 0);
    unsigned char* bytes = keel_wasm_alloc_bytes(64);
    CHECK(bytes != NULL);
    memset(bytes, 0xa5, 64);
    keel_wasm_free_bytes(bytes);
}
typedef struct { int log[4]; size_t count; } CoroTrace;
typedef struct { CoroTrace* trace; int value; } CoroWork;
static void coro_worker(void* arg) {
    CoroWork* work = arg;
    CoroTrace* trace = work->trace;
    CHECK(trace->count < ARRAY_COUNT(trace->log));
    trace->log[trace->count++] = work->value;
    keel_coro_yield();
    CHECK(trace->count < ARRAY_COUNT(trace->log));
    trace->log[trace->count++] = work->value + 2;
}

static void test_issue15_stackful_coro_and_task_mgr(void) {
    keel_task_mgr_t mgr;
    keel_task_mgr_init(&mgr, KEEL_CONC_LOCAL, 2);
    CoroTrace trace = {0};
    CoroWork first = {&trace, 1}, second = {&trace, 2};
    CHECK(keel_task_mgr_spawn(&mgr, coro_worker, &first) == KEEL_SPAWN_OK);
    CHECK(keel_task_mgr_spawn(&mgr, coro_worker, &second) == KEEL_SPAWN_OK);
    CHECK(keel_task_mgr_spawn(&mgr, coro_worker, &first) == KEEL_SPAWN_OVERLOADED);
    keel_task_mgr_run_all(&mgr);
    CHECK(trace.count == 4 && trace.log[0] == 1 && trace.log[1] == 2 && trace.log[2] == 3 && trace.log[3] == 4);
    keel_task_mgr_shutdown(&mgr);
    CHECK(keel_task_mgr_spawn(&mgr, coro_worker, &first) == KEEL_SPAWN_SHUTTING_DOWN);
    keel_chan_i64_t ch;
    keel_chan_i64_init(&ch, 2);
    CHECK(keel_chan_i64_try_send(&ch, 10) && keel_chan_i64_try_send(&ch, 20));
    CHECK(!keel_chan_i64_try_send(&ch, 30));
    int64_t v1 = 0, v2 = 0;
    CHECK(keel_chan_i64_try_recv(&ch, &v1) && keel_chan_i64_try_recv(&ch, &v2) && v1 == 10 && v2 == 20);
    keel_chan_i64_free(&ch);
}

static void test_german_text(void) {
    bool ok = false;
    const uint8_t invalid[][4] = {{0xff}, {0xe0, 0x80, 0x80}, {0xed, 0xa0, 0x80},
                                  {0xf4, 0x90, 0x80, 0x80}};
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        (void)keel_str_from_utf8(invalid[i], sizeof(invalid[i]), &ok);
        CHECK(!ok);
    }
    static const char text[] = "龙骨 Keel runtime string and immutable bytes";
    const uint8_t* data = (const uint8_t*)text;
    keel_str_t literal = keel_str_from_static(text, sizeof(text) - 1);
    CHECK(keel_str_is_static(literal) && keel_str_data(&literal) == data);
    keel_chunk_mgr_t* dst = keel_chunk_mgr_create(65536);
    keel_chunk_mgr_t* scratch = keel_chunk_mgr_create(65536);
    keel_mem_push(scratch);
    keel_str_t short_text = keel_str_from_utf8(data, 23, &ok);
    CHECK(ok && keel_str_is_sso(short_text) && keel_str_len(short_text) == 23 &&
              memcmp(keel_str_data(&short_text), data, 23) == 0);
    keel_str_t full_text = keel_str_from_utf8(data, sizeof(text) - 1, &ok);
    CHECK(ok && keel_str_is_island(full_text) && full_text.u.view.owner_island == scratch && keel_str_eq(full_text, literal));
    (void)keel_str_slice(full_text, 1, 6, &ok);
    CHECK(!ok);
    keel_str_t short_slice = keel_str_slice(full_text, 0, 6, &ok);
    CHECK(ok && keel_str_is_sso(short_slice) && keel_str_len(short_slice) == 6);
    keel_str_t view = keel_str_slice(full_text, 3, sizeof(text) - 1, &ok);
    CHECK(ok && keel_str_is_island(view) && keel_str_data(&view) == keel_str_data(&full_text) + 3);
    keel_str_t literal_view = keel_str_slice(literal, 3, sizeof(text) - 1, &ok);
    CHECK(ok && keel_str_is_static(literal_view) && keel_str_data(&literal_view) == data + 3);
    keel_str_t retained = keel_str_retain(view);
    keel_str_release(view);
    CHECK(keel_str_data(&retained) == keel_str_data(&view));
    uint8_t binary[24] = {0xff, 0, 0xfe};
    keel_german_bytes_t bytes = keel_gbytes_from(binary, sizeof(binary));
    keel_german_bytes_t evacuated_bytes = keel_gbytes_evacuate(bytes, dst);
    keel_str_t evacuated_text = keel_str_evacuate(view, dst);
    keel_str_t root_text = keel_str_evacuate(full_text, NULL);
    CHECK(keel_str_data(&evacuated_text) != keel_str_data(&view) && evacuated_text.u.view.owner_island == dst);
    keel_mem_pop();
    keel_chunk_mgr_dispose(scratch);
    CHECK(keel_str_eq(evacuated_text, literal_view) && keel_str_eq(root_text, literal));
    CHECK(keel_gbytes_len(evacuated_bytes) == sizeof(binary) &&
              memcmp(keel_gbytes_data(&evacuated_bytes), binary, sizeof(binary)) == 0);
    keel_str_t evacuated_literal = keel_str_evacuate(literal, dst);
    CHECK(keel_str_data(&evacuated_literal) == data && keel_str_eq(keel_str_evacuate(short_text, dst), short_text));
    keel_chunk_mgr_dispose(dst);
}
static void check_collection_trap(keel_isolated_fn action, void* arg, const char* message) {
    int64_t trapped = 0;
    keel_rt_trap_try_call(action, arg, NULL, NULL, &trapped);
    check(trapped == 1 && strcmp(keel_rt_last_trap_message(), message) == 0, message, __LINE__);
}

// The trap harness uses the trap flag and message, so the action result is unused.
#define TRAP_ACTION(name, call) \
    static int64_t name(void* arg) { \
        call; \
        return 0; \
    }
TRAP_ACTION(vec_push, keel_vec_i64_push(arg, 30))
TRAP_ACTION(vec_free, keel_vec_i64_free(arg))
TRAP_ACTION(vec_check_version, keel_vec_i64_check_version(arg, 2))
TRAP_ACTION(vec_iter_begin, keel_vec_i64_iter_begin(arg))
TRAP_ACTION(map_remove, keel_map_i64_remove(arg, 1))
TRAP_ACTION(map_put, keel_map_i64_put(arg, 1, 100))
TRAP_ACTION(map_free, keel_map_i64_free(arg))
TRAP_ACTION(map_check_version, keel_map_i64_check_version(arg, 1))
TRAP_ACTION(map_iter_begin, keel_map_i64_iter_begin(arg))
TRAP_ACTION(buffer_reserve, keel_typed_buf_reserve(*(const int64_t*)arg, 16))
TRAP_ACTION(buffer_clear, keel_typed_buf_clear(*(const int64_t*)arg))
TRAP_ACTION(buffer_destroy, keel_typed_buf_destroy(*(const int64_t*)arg))
#undef TRAP_ACTION

static void test_collection_versions_and_pins(void) {
    const char* reentry = "collection mutation while iterator is pinned";
    const char* overflow = "collection iterator pin overflow";
    const char* changed = "collection changed during iteration";
    keel_vec_i64_t vec;
    keel_map_i64_t map;
    keel_vec_i64_init(&vec);
    CHECK(keel_vec_i64_push(&vec, 10) && keel_vec_i64_push(&vec, 20) && vec.version == 2);
    keel_vec_i64_iter_begin(&vec);
    keel_vec_i64_iter_begin(&vec);
    keel_vec_i64_iter_end(&vec);
    check_collection_trap(vec_push, &vec, reentry);
    check_collection_trap(vec_free, &vec, reentry);
    CHECK(vec.len == 2 && vec.version == 2 && vec.iter_pin == 1);
    keel_vec_i64_iter_end(&vec);
    CHECK(keel_vec_i64_try_reserve(&vec, 64) && vec.version == 3 && keel_vec_i64_try_reserve(&vec, 1) && vec.version == 3);
    check_collection_trap(vec_check_version, &vec, changed);
    vec.iter_pin = UINT32_MAX;
    check_collection_trap(vec_iter_begin, &vec, overflow);
    CHECK(vec.iter_pin == UINT32_MAX);
    vec.iter_pin = 0;
    keel_vec_i64_free(&vec);
    keel_map_i64_init(&map, 123);
    CHECK(keel_map_i64_put(&map, 1, 41) && map.version == 1 && keel_map_i64_put(&map, 1, 42) && map.version == 1);
    keel_map_i64_iter_begin(&map);
    check_collection_trap(map_remove, &map, reentry);
    check_collection_trap(map_put, &map, reentry);
    check_collection_trap(map_free, &map, reentry);
    int64_t value = 0;
    CHECK(keel_map_i64_get(&map, 1, &value) && value == 42 && map.version == 1);
    keel_map_i64_iter_end(&map);
    for (int i = 2; i <= 512; ++i) {
        CHECK(keel_map_i64_put(&map, i, i) && keel_map_i64_remove(&map, i));
    }
    CHECK(keel_map_i64_remove(&map, 1) && !keel_map_i64_remove(&map, 1) && map.version == 1024);
    check_collection_trap(map_check_version, &map, changed);
    map.iter_pin = UINT32_MAX;
    check_collection_trap(map_iter_begin, &map, overflow);
    map.iter_pin = 0;
    keel_map_i64_free(&map);
    int64_t buffer = keel_typed_buf_create(sizeof(int64_t), offsetof(I64Alignment, value), 0);
    CHECK(buffer && keel_typed_buf_version(buffer) == 0 && keel_typed_buf_reserve(buffer, 4));
    const uint32_t original = keel_typed_buf_version(buffer);
    keel_typed_buf_set_len(buffer, 1);
    keel_typed_buf_set_len(buffer, 1);
    CHECK(keel_typed_buf_version(buffer) == original + 1);
    keel_typed_buf_iter_begin(buffer);
    check_collection_trap(buffer_reserve, &buffer, reentry);
    check_collection_trap(buffer_clear, &buffer, reentry);
    check_collection_trap(buffer_destroy, &buffer, reentry);
    CHECK(keel_typed_buf_len(buffer) == 1 && keel_typed_buf_cap(buffer) == 4 &&
              keel_typed_buf_version(buffer) == original + 1);
    keel_typed_buf_iter_end(buffer);
    keel_typed_buf_clear(buffer);
    CHECK(keel_typed_buf_version(buffer) == original + 2);
    keel_typed_buf_destroy(buffer);
}

static void test_cold_error_packet(void) {
    keel_chunk_mgr_t* scratch = keel_chunk_mgr_create(65536);
    keel_mem_push(scratch);
    const char* message = "message materialized inside scratch";
    char* temporary = keel_rt_alloc_cstr(strlen(message));
    strcpy(temporary, message);
    keel_cold_err_t root = keel_cold_err_new("ROOT", temporary, 11);
    keel_cold_err_t report = keel_cold_err_from_report("REPORT", "invalid input", temporary, 12);
    keel_cold_err_t field = keel_cold_err_with_field(root, "phase", temporary, false);
    keel_cold_err_t error = keel_cold_err_context(field, "OUTER", "failed", 13);
    keel_cold_err_t branch = keel_cold_err_with_field(root, "", "x=a, b", true);
    const char* formatted = keel_cold_err_format_chain(error);
    keel_mem_pop();
    keel_chunk_mgr_dispose(scratch);
    CHECK(keel_cold_err_live_count() == 2);
    CHECK(strcmp(keel_cold_err_format_chain(report),
                      "[REPORT] invalid input (message materialized inside scratch) @ 12") == 0);
    keel_cold_err_free(report);
    CHECK(strcmp(keel_cold_err_code(error), "OUTER") == 0 &&
              strcmp(keel_cold_err_message(error), "failed") == 0 &&
              strcmp(keel_cold_err_root_code(error), "ROOT") == 0 &&
              strcmp(keel_cold_err_root_message(error), message) == 0);
    CHECK(keel_cold_err_depth(error) == 2 && keel_cold_err_has_code(error, "ROOT") &&
              !keel_cold_err_has_code(error, "MISSING"));
    CHECK(strcmp(formatted, "[OUTER] failed @ 13\n  [ROOT] message materialized inside scratch "
                                 "(phase=message materialized inside scratch) @ 11") == 0 &&
              formatted == keel_cold_err_format_chain(error));
    CHECK(strcmp(keel_cold_err_format_chain(branch),
                      "[ROOT] message materialized inside scratch ([REDACTED]) @ 11") == 0 &&
              keel_cold_err_depth(root) == 1);
    keel_cold_err_free(error);
    CHECK(keel_cold_err_live_count() == 0);
    keel_cold_err_t first = keel_cold_err_new("FIRST", "original", 20);
    const char* original = keel_cold_err_message(first);
    first = keel_cold_err_context(first, "WRAP", "context", 21);
    keel_cold_err_t second = keel_cold_err_new("SECOND", "a \"quoted\" value", 22);
    keel_cold_err_t nested = keel_cold_err_aggregate("NEST", "nested", 23, &second, 1);
    const keel_cold_err_t children[] = {first, 0, nested};
    keel_cold_err_t tree = keel_cold_err_aggregate("BOTH", "two causes", 24, children, 3);
    CHECK(keel_cold_err_live_count() == 1 && keel_cold_err_depth(tree) == 3);
    CHECK(keel_cold_err_root_message(tree) == original && keel_cold_err_has_code(tree, "SECOND"));
    CHECK(strcmp(keel_cold_err_format_chain(tree),
                      "[BOTH] two causes @ 24\n  [WRAP] context @ 21\n    [FIRST] original @ 20"
                      "\n  [NEST] nested @ 23\n    [SECOND] a \"quoted\" value @ 22") == 0);
    CHECK(strcmp(keel_cold_err_format_json(tree),
                      "{\"code\":\"BOTH\",\"message\":\"two causes\",\"site_id\":24,\"fields\":[],\"causes\":["
                      "{\"code\":\"WRAP\",\"message\":\"context\",\"site_id\":21,\"fields\":[],\"causes\":["
                      "{\"code\":\"FIRST\",\"message\":\"original\",\"site_id\":20,\"fields\":[],\"causes\":[]}]},"
                      "{\"code\":\"NEST\",\"message\":\"nested\",\"site_id\":23,\"fields\":[],\"causes\":["
                      "{\"code\":\"SECOND\",\"message\":\"a \\\"quoted\\\" value\",\"site_id\":22,\"fields\":[],\"causes\":[]}]}]}") == 0);
    keel_cold_err_free(tree);
    CHECK(keel_cold_err_live_count() == 0);
    keel_cold_err_t a = keel_cold_err_new("A", "first", 31);
    keel_cold_err_t b = keel_cold_err_new("B", "second", 32);
    const keel_cold_err_t leaves[] = {a, b};
    keel_cold_err_t shared = keel_cold_err_aggregate("SHARED", "nested", 33, leaves, 2);
    keel_cold_err_t left = keel_cold_err_context(shared, "LEFT", "context", 34);
    keel_cold_err_t right = keel_cold_err_with_field(shared, "view", "right", false);
    keel_cold_err_t separate = keel_cold_err_new("OTHER", "independent", 35);
    const keel_cold_err_t views[] = {left, separate, right, left};
    keel_cold_err_t joined = keel_cold_err_aggregate("JOIN", "views", 36, views, 4);
    CHECK(keel_cold_err_live_count() == 1 && keel_cold_err_depth(joined) == 4);
    CHECK(strcmp(keel_cold_err_format_chain(joined),
                      "[JOIN] views @ 36\n  [LEFT] context @ 34\n    [SHARED] nested @ 33"
                      "\n      [A] first @ 31\n      [B] second @ 32\n  [OTHER] independent @ 35"
                      "\n  [SHARED] nested (view=right) @ 33\n    [A] first @ 31\n    [B] second @ 32"
                      "\n  [LEFT] context @ 34\n    [SHARED] nested @ 33"
                      "\n      [A] first @ 31\n      [B] second @ 32") == 0);
    keel_cold_err_free(joined);
    CHECK(keel_cold_err_live_count() == 0);
    keel_cold_err_t packets[150];
    for (size_t i = 0; i < ARRAY_COUNT(packets); ++i) {
        packets[i] = keel_cold_err_new("E", "short", 16);
    }
    char long_field[2049];
    memset(long_field, 'x', sizeof(long_field) - 1);
    long_field[sizeof(long_field) - 1] = '\0';
    keel_cold_err_t large = keel_cold_err_with_field(packets[ARRAY_COUNT(packets) - 1], "long", long_field, false);
    CHECK(strlen(keel_cold_err_format_chain(large)) == sizeof(long_field) - 1 + strlen("[E] short (long=) @ 16"));
    for (size_t i = 0; i < ARRAY_COUNT(packets); ++i) keel_cold_err_free(packets[i]);
    CHECK(keel_cold_err_live_count() == 0);
}
typedef struct { keel_cold_err_t root; keel_cold_err_t left; keel_cold_err_t right; } ColdGuardFaultScene;
static int64_t allocate_cold_error(void* arg) {
    (void)arg;
    keel_cold_err_t error = keel_cold_err_new("COUNTER", "allocation counter", 0);
    keel_cold_err_free(error);
    return 1;
}

static void test_cold_error_allocation_counter(void) {
    const int64_t limits[] = {INT64_MAX, INT64_MAX - 1, INT64_MIN, -1};
    for (size_t i = 0; i < ARRAY_COUNT(limits); ++i) {
        keel_cold_err_test_fail_alloc(limits[i]);
        allocate_cold_error(NULL);
        allocate_cold_error(NULL);
        CHECK(keel_cold_err_test_alloc_failures() == 0);
    }
    for (int64_t limit = 0; limit <= 1; ++limit) {
        keel_cold_err_test_fail_alloc(limit);
        if (limit) allocate_cold_error(NULL);
        int64_t trapped = 0;
        keel_rt_trap_try_call(allocate_cold_error, NULL, NULL, NULL, &trapped);
        CHECK(trapped == 1 && keel_cold_err_test_alloc_failures() == 1);
        allocate_cold_error(NULL);
        CHECK(keel_cold_err_test_alloc_failures() == 1);
    }
    keel_cold_err_test_fail_alloc(-1);
    CHECK(keel_cold_err_live_count() == 0);
}

static void test_cold_error_guard_aggregate_transfer(void) {
    // Dedicated blocks make an early free visible to ASan, even with slab reuse.
    char message[513];
    memset(message, 'g', sizeof(message) - 1);
    message[sizeof(message) - 1] = '\0';
    keel_cold_err_t guarded = keel_cold_err_new("GUARDED", message, 40);
    keel_cold_err_t other = keel_cold_err_new("OTHER", message, 41);
    CHECK(keel_cold_err_pin_packet(guarded) && keel_cold_err_pin_packet(guarded) && keel_cold_err_pin_packet(other));
    keel_cold_err_t left = keel_cold_err_context(guarded, "LEFT", "left view", 42);
    keel_cold_err_t right = keel_cold_err_context(guarded, "RIGHT", "right view", 43);
    const keel_cold_err_t children[] = {left, other, right};
    keel_cold_err_t tree = keel_cold_err_aggregate("TREE", "aggregate", 44, children, 3);
    keel_cold_err_t nested = keel_cold_err_aggregate("NESTED", "aggregate", 45, &tree, 1);
    CHECK(keel_cold_err_packet_pinned(nested) && keel_cold_err_same_packet(guarded, nested));
    keel_cold_err_free(nested);
    CHECK(keel_cold_err_live_count() == 1 && strcmp(keel_cold_err_message(guarded), message) == 0);
    keel_cold_err_t enriched = keel_cold_err_context(guarded, "AFTER", "still live", 46);
    CHECK(strstr(keel_cold_err_format_chain(enriched), "[GUARDED]") != NULL);
    keel_cold_err_t again = keel_cold_err_aggregate("AGAIN", "guarded child", 47, &enriched, 1);
    CHECK(keel_cold_err_live_count() == 1 && keel_cold_err_has_code(again, "AFTER"));
    keel_cold_err_unpin_packet(guarded);
    keel_cold_err_free(guarded);
    keel_cold_err_unpin_packet(other);
    keel_cold_err_free(other);
    CHECK(keel_cold_err_live_count() == 1 && keel_cold_err_packet_pinned(again));
    keel_cold_err_unpin_packet(guarded);
    keel_cold_err_free(guarded);
    CHECK(keel_cold_err_live_count() == 0);
}

static void test_cold_error_overlapping_guarded_trees(void) {
    // Dedicated blocks let ASan see premature releases of either guarded view.
    char message[513];
    memset(message, 'g', sizeof(message) - 1);
    message[sizeof(message) - 1] = '\0';
    keel_cold_err_t a = keel_cold_err_new("A", message, 48);
    CHECK(keel_cold_err_pin_packet(a));
    keel_cold_err_t b = keel_cold_err_new("B", message, 49);
    const keel_cold_err_t original_children[] = {a, b};
    keel_cold_err_t tree = keel_cold_err_aggregate("TREE", message, 50, original_children, 2);
    CHECK(keel_cold_err_pin_packet(tree));
    keel_cold_err_t c = keel_cold_err_new("C", message, 51);
    const keel_cold_err_t new_children[] = {a, c};
    keel_cold_err_t other = keel_cold_err_aggregate("OTHER", message, 52, new_children, 2);
    CHECK(keel_cold_err_has_code(tree, "A") && keel_cold_err_has_code(tree, "B") && !keel_cold_err_has_code(tree, "C"));
    CHECK(keel_cold_err_has_code(other, "A") && keel_cold_err_has_code(other, "C") && !keel_cold_err_has_code(other, "B"));
    keel_cold_err_free(other);
    keel_cold_err_unpin_packet(a);
    keel_cold_err_free(a);
    CHECK(keel_cold_err_packet_pinned(tree) && keel_cold_err_has_code(tree, "B") &&
              strstr(keel_cold_err_format_chain(tree), "\n  [B] ") != NULL);
    keel_cold_err_unpin_packet(tree);
    keel_cold_err_free(tree);
    CHECK(keel_cold_err_live_count() == 0);
}

static void test_cold_error_task_group(void) {
    keel_cold_err_t first = keel_cold_err_new("FIRST", "first task", 53);
    keel_cold_err_t second = keel_cold_err_new("SECOND", "second task", 54);
    keel_cold_err_t nested = keel_cold_err_aggregate("NESTED", "second task wrapper", 55, &second, 1);
    keel_cold_err_link_cause(first, nested);
    keel_cold_err_t group = keel_cold_err_group(first);
    keel_cold_err_t context = keel_cold_err_context(group, "JOIN", "scope failed", 56);
    CHECK(keel_cold_err_cause_count(context) == 2);
    keel_cold_err_t tree = keel_cold_err_aggregate("OUTER", "outer aggregate", 57, &context, 1);
    const char* codes[] = {"OUTER", "JOIN", "TASK_FAILED", "FIRST", "NESTED", "SECOND"};
    size_t count = 0;
    for (keel_cold_err_cursor_t cursor = keel_cold_err_first_frame(tree); cursor;
         cursor = keel_cold_err_next_frame(tree, cursor)) {
        CHECK(count < ARRAY_COUNT(codes) && strcmp(keel_cold_err_frame_code(cursor), codes[count]) == 0);
        ++count;
    }
    CHECK(count == ARRAY_COUNT(codes));
    const char* ascii = keel_cold_err_format_chain(tree);
    CHECK(strstr(ascii, "caused by: [FIRST]") && strstr(ascii, "caused by: [NESTED]"));
    const char* json = keel_cold_err_format_json(tree);
    CHECK(strstr(json, "\"causes\":[{\"code\":\"FIRST\"") && strstr(json, "\"causes\":[{\"code\":\"SECOND\""));
    CHECK(keel_cold_err_has_code(tree, "SECOND"));
    keel_cold_err_free(tree);
    CHECK(keel_cold_err_live_count() == 0);
}
static int64_t group_causes_with_fault(void* arg) {
    (void)arg;
    keel_cold_err_t first = keel_cold_err_new("FIRST", "first task", 58);
    keel_cold_err_t second = keel_cold_err_new("SECOND", "second task", 59);
    keel_cold_err_link_cause(first, second);
    keel_cold_err_test_fail_alloc(0);
    return keel_cold_err_group(first);
}

static void test_cold_error_task_group_allocation_failure(void) {
    int64_t trapped = 0;
    keel_rt_trap_try_call(group_causes_with_fault, NULL, NULL, NULL, &trapped);
    CHECK(trapped == 1 && keel_cold_err_test_alloc_failures() == 1 && keel_cold_err_live_count() == 0);
    keel_cold_err_test_fail_alloc(-1);
}
static int64_t aggregate_shared_views_with_fault(void* arg) {
    ColdGuardFaultScene* scene = arg;
    scene->root = keel_cold_err_new("SHARED", "original packet", 40);
    scene->left = keel_cold_err_context(scene->root, "LEFT", "left view", 41);
    scene->right = keel_cold_err_context(scene->root, "RIGHT", "right view", 42);
    CHECK(keel_cold_err_pin_packet(scene->root));
    keel_cold_err_test_fail_alloc(1);
    const keel_cold_err_t children[] = {scene->left, scene->right};
    keel_cold_err_aggregate("ARG", "aggregate", 43, children, 2);
    return 1;
}

static void test_cold_error_guard_allocation_failure(void) {
    CHECK(keel_cold_err_live_count() == 0);
    ColdGuardFaultScene scene = {0};
    int64_t trapped = 0;
    keel_rt_trap_try_call(aggregate_shared_views_with_fault, &scene, NULL, NULL, &trapped);
    CHECK(trapped == 1 && keel_cold_err_test_alloc_failures() == 1 &&
              strcmp(keel_rt_last_trap_message(), "cold error branch allocation failed") == 0);
    CHECK(keel_cold_err_live_count() == 1 && keel_cold_err_packet_pinned(scene.root));
    // The aggregate child guard runs first, then the enrichment guard.
    keel_cold_err_free(scene.left);
    CHECK(keel_cold_err_live_count() == 1);
    keel_cold_err_unpin_packet(scene.root);
    keel_cold_err_free(scene.root);
    CHECK(keel_cold_err_live_count() == 0);
    keel_cold_err_test_fail_alloc(-1);
}

static void test_issue13_chunk_abi_and_borrow_guard(void) {
    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(65536);
    CHECK(mgr != NULL);
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 64);
    CHECK(ref.ptr != NULL && keel_chunk_validate(ref));
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ref.ptr);
    CHECK(hdr != NULL && hdr->mgr_id == mgr->mgr_id && hdr->live_objects == 1);
    CHECK(keel_borrow_read_begin(ref.ptr));
    CHECK(keel_borrow_read_begin(ref.ptr));
    CHECK(!keel_borrow_write_begin(ref.ptr));
    keel_borrow_read_end(ref.ptr);
    keel_borrow_read_end(ref.ptr);
    CHECK(keel_borrow_write_begin(ref.ptr));
    CHECK(!keel_borrow_read_begin(ref.ptr));
    CHECK(!keel_borrow_write_begin(ref.ptr));
    keel_borrow_write_end(ref.ptr);
    // Destroy advances generation and recycles chunk without munmap
    keel_chunk_mgr_destroy(mgr);
    CHECK(!keel_chunk_validate(ref));
    keel_chunk_mgr_dispose(mgr);
}

static void test_issue12_runtime_core(void) {
    keel_domain_t dom;
    keel_domain_boot(&dom, 1, 1024, 42);
    CHECK(dom.accepting_tasks && dom.rng_seed == 42);
    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &dom, 0, 500000000LL, 512);
    CHECK(scope.deadline_ns > 0);
    CHECK(keel_task_budget_charge(&scope, 300));
    CHECK(!keel_task_budget_charge(&scope, 300));
    CHECK(dom.used_budget_bytes == 300);
    CHECK(keel_rt_evaluate_trap("div_zero", "divide by 0") == KEEL_TRAP_ISOLATE_TASK);
    keel_rt_enter_shared_write_lock();
    CHECK(keel_rt_evaluate_trap("oom", "budget") == KEEL_TRAP_POISON_AND_ABORT);
    keel_rt_exit_shared_write_lock();
    keel_domain_shutdown(&dom);
    CHECK(!dom.accepting_tasks && dom.shutdown_count == 5 && dom.shutdown_phases[0] == 1 && dom.shutdown_phases[4] == 5);
}

static void test_rt_map_set_fixed_vec(void) {
    keel_map_i64_t m;
    keel_map_i64_init(&m, 0x123456789abcdef0ULL);
    for (int64_t i = 0; i < 40; ++i) CHECK(keel_map_i64_put(&m, i, i * 10));
    int64_t out = 0;
    CHECK(keel_map_i64_get(&m, 25, &out) && out == 250);
    CHECK(keel_map_i64_remove(&m, 25) && !keel_map_i64_get(&m, 25, &out));
    keel_map_i64_free(&m);
    keel_set_i64_t s;
    keel_set_i64_init(&s, 42);
    CHECK(keel_set_i64_insert(&s, 7) && keel_set_i64_contains(&s, 7) && !keel_set_i64_contains(&s, 8));
    keel_set_i64_free(&s);
    keel_fixed_vec_i64_t fv;
    keel_fixed_vec_i64_init(&fv, 2);
    CHECK(keel_fixed_vec_i64_try_push(&fv, 10) && keel_fixed_vec_i64_try_push(&fv, 20));
    CHECK(!keel_fixed_vec_i64_try_push(&fv, 30));
    int64_t popped = 0;
    CHECK(keel_fixed_vec_i64_pop(&fv, &popped) && popped == 20);
}

static void test_rt_atomic_mutex_rwlock(void) {
    keel_atomic_i64_t a = {0};
    keel_atomic_i64_store(&a, 10, KEEL_MEM_RELEASE);
    CHECK(keel_atomic_i64_fetch_add(&a, 5, KEEL_MEM_ACQ_REL) == 10);
    CHECK(keel_atomic_i64_load(&a, KEEL_MEM_ACQUIRE) == 15);
    int64_t exp = 15;
    CHECK(keel_atomic_i64_cas(&a, &exp, 42, KEEL_MEM_SEQ_CST) && keel_atomic_i64_load(&a, KEEL_MEM_SEQ_CST) == 42);
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    CHECK(keel_mutex_lock(&mtx));
    keel_mutex_unlock(&mtx);
    keel_mutex_mark_poisoned(&mtx);
    CHECK(!keel_mutex_lock(&mtx));
    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    CHECK(keel_rwlock_read_lock(&rw) && keel_rwlock_read_lock(&rw));
    keel_rwlock_read_unlock(&rw);
    keel_rwlock_read_unlock(&rw);
    CHECK(keel_rwlock_write_lock(&rw));
    keel_rwlock_write_unlock(&rw);
}
static int g_timer_fired_count = 0;
static void on_manual_timer(void* ctx) { (void)ctx; g_timer_fired_count++; }
static bool dummy_fuzz_target(const uint8_t* data, size_t len, keel_test_domain_t* td) {
    (void)data; (void)td;
    return len > 0;
}

static void test_rt_manual_clock_test_domain_fuzz_bench(void) {
    keel_test_domain_t td;
    keel_test_domain_init(&td, 1337);
    g_timer_fired_count = 0;
    CHECK(keel_manual_clock_schedule(&td.clock, 500, on_manual_timer, NULL));
    CHECK(keel_manual_clock_advance(&td.clock, 400) == 0 && g_timer_fired_count == 0);
    CHECK(keel_manual_clock_advance(&td.clock, 100) == 1 && g_timer_fired_count == 1);
    char err[128];
    CHECK(keel_test_domain_audit(&td, err, sizeof(err)));
    td.live_objects = 1;
    CHECK(!keel_test_domain_audit(&td, err, sizeof(err)));
    int64_t samples[10] = {50, 10, 90, 20, 80, 30, 70, 40, 60, 100};
    keel_bench_stats_t bstats = keel_bench_compute_percentiles(samples, 10);
    CHECK(bstats.p50_ns == 60 && bstats.p99_ns == 100 && keel_black_box_i64(42) == 42);
    uint64_t fail_iter = 0;
    CHECK(keel_fuzz_run(99, 32, dummy_fuzz_target, &fail_iter));
}
typedef struct { int64_t payloads[16]; size_t count; } SimLog;
static void on_sim_msg(uint32_t dst, uint32_t src, int64_t payload, void* ctx) {
    (void)dst; (void)src;
    SimLog* log = ctx;
    if (log->count < 16) log->payloads[log->count++] = payload;
}
static void run_sim(uint64_t seed, SimLog* log, int64_t* final_time) {
    keel_sim_universe_t u;
    keel_sim_universe_init(&u, seed, 50);
    keel_node_proxy_t n0 = keel_sim_spawn_node(&u, NULL);
    keel_node_proxy_t n1 = keel_sim_spawn_node(&u, NULL);
    // Asymmetric partition: n0 -> n1 blocked, n1 -> n0 allowed
    keel_sim_net_partition(&u, n0.node_id, n1.node_id, true);
    keel_sim_net_send(&u, n0.node_id, n1.node_id, 10, 5, 111, on_sim_msg, log);  // dropped
    keel_sim_net_send(&u, n1.node_id, n0.node_id, 20, 15, 222, on_sim_msg, log); // delivered
    keel_sim_net_send(&u, n1.node_id, n0.node_id, 5, 10, 333, on_sim_msg, log);  // delivered earlier
    keel_sim_run_until_idle(&u);
    *final_time = u.now_ns;
    CHECK(u.dropped_count == 1 && u.delivered_count == 2);
}

static void test_rt_sim_universe_net_and_storage(void) {
    // The same seed produces identical deliveries and timestamps.
    SimLog log1 = {0}, log2 = {0};
    int64_t t1 = 0, t2 = 0;
    run_sim(20261125ULL, &log1, &t1);
    run_sim(20261125ULL, &log2, &t2);
    CHECK(t1 == t2 && log1.count == 2 && log2.count == 2 &&
          log1.payloads[0] == log2.payloads[0] && log1.payloads[1] == log2.payloads[1]);
    keel_sim_storage_t* st = malloc(sizeof(*st));
    CHECK(st != NULL);
    keel_sim_storage_init(st);
    int fd1 = keel_sim_storage_create(st, "wal.log");
    keel_sim_storage_create(st, "unsynced.tmp");
    uint8_t page_a[KEEL_SIM_PAGE_SIZE], page_b[KEEL_SIM_PAGE_SIZE], rd[KEEL_SIM_PAGE_SIZE];
    memset(page_a, 0xAA, sizeof(page_a));
    memset(page_b, 0xBB, sizeof(page_b));
    CHECK(keel_sim_storage_write_page(st, fd1, 0, page_a));
    keel_sim_storage_fsync_file(st, fd1);
    keel_sim_storage_fsync_dir(st);  // makes wal.log & unsynced.tmp durable
    keel_sim_storage_create(st, "lost_after_crash.log");  // NOT dir-fsync'd!
    CHECK(keel_sim_storage_write_page(st, fd1, 0, page_b));
    keel_sim_storage_crash_and_reboot(st);
    CHECK(keel_sim_storage_file_exists(st, "wal.log"));
    CHECK(!keel_sim_storage_file_exists(st, "lost_after_crash.log"));
    CHECK(keel_sim_storage_read_page(st, fd1, 0, rd) && rd[0] == 0xAA && rd[4095] == 0xAA);
    free(st);
}

static void test_rt_std_alloc_and_chunk_pool(void) {
    uint8_t storage[65 + 15];
    size_t padding = (16 - (uintptr_t)storage % 16) % 16;
    uint8_t* stack_buf = storage + padding;
    keel_fixed_buf_alloc_t fba;
    keel_fixed_buf_alloc_init(&fba, stack_buf + 1, 64);
    keel_allocator_t fa = keel_fixed_buf_allocator(&fba);
    keel_alloc_err_t err = KEEL_ALLOC_OK;
    void* p1 = fa.alloc(fa.ctx, (keel_layout_t){32, 16}, &err);
    CHECK(p1 == stack_buf + 16 && err == KEEL_ALLOC_OK);
    void* p2 = fa.alloc(fa.ctx, (keel_layout_t){48, 8}, &err);
    CHECK(p2 == NULL && err == KEEL_ALLOC_OOM);
    keel_fault_alloc_t fault;
    keel_fault_alloc_init(&fault, keel_system_allocator(), 1, 0);
    keel_allocator_t fla = keel_fault_allocator(&fault);
    void* okp = fla.alloc(fla.ctx, (keel_layout_t){64, 8}, &err);
    CHECK(okp != NULL && err == KEEL_ALLOC_OK);
    void* failp = fla.alloc(fla.ctx, (keel_layout_t){64, 8}, &err);
    CHECK(failp == NULL && err == KEEL_ALLOC_OOM && fault.injected_failures == 1);
    fla.free(fla.ctx, okp, 64, 8);
    keel_chunk_pool_t pool;
    keel_chunk_pool_init(&pool);
    void* c1 = keel_chunk_pool_acquire_64k(&pool);
    CHECK(c1 != NULL && (((uintptr_t)c1) & (KEEL_CHUNK_SIZE - 1)) == 0);
    keel_chunk_pool_release_64k(&pool, c1, true);
    void* c2 = keel_chunk_pool_acquire_64k(&pool);
    CHECK(c2 == c1 && pool.total_reused == 1);
    keel_chunk_pool_freeze_64k(&pool, c2);
    keel_chunk_pool_release_64k(&pool, c2, false);
    CHECK(pool.free_count == 0 && keel_chunk_pool_is_frozen(&pool, c2));
    keel_chunk_pool_destroy(&pool);
}
static int g_waker_hits = 0;
static void on_sync_wake(void* ctx) { (void)ctx; g_waker_hits++; }
static int g_sf_loader_runs = 0;
static int64_t sf_load(int64_t key, void* ctx) { (void)ctx; g_sf_loader_runs++; return key * 100; }

static void test_rt_std_sync_primitives(void) {
    g_waker_hits = 0;
    keel_wait_queue_t q;
    keel_wait_queue_init(&q);
    keel_wait_node_t n1 = {{NULL, on_sync_wake}, 1, 0, false, NULL};
    keel_wait_node_t n2 = {{NULL, on_sync_wake}, 2, 0, false, NULL};
    keel_wait_queue_push(&q, &n1);
    keel_wait_queue_push(&q, &n2);
    CHECK(keel_wait_queue_remove(&q, &n1) && q.count == 1);
    CHECK(keel_wait_queue_wake_all(&q) == 1 && g_waker_hits == 1 && n2.woken);
    keel_oneshot_i64_t os;
    keel_oneshot_i64_init(&os);
    int64_t v = 0;
    CHECK(keel_oneshot_i64_send(&os, 77) && !keel_oneshot_i64_send(&os, 88));
    CHECK(keel_oneshot_i64_try_recv(&os, &v) && v == 77);
    keel_watch_i64_t wt;
    keel_watch_i64_init(&wt, 10);
    uint64_t ver = 0;
    CHECK(keel_watch_i64_changed(&wt, &ver, &v) && v == 10);
    CHECK(!keel_watch_i64_changed(&wt, &ver, &v));
    keel_watch_i64_send(&wt, 20);
    CHECK(keel_watch_i64_changed(&wt, &ver, &v) && v == 20);
    keel_broadcast_i64_t bc;
    keel_broadcast_i64_init(&bc);
    for (int64_t i = 0; i < 20; ++i) keel_broadcast_i64_send(&bc, i);
    uint64_t cur = 0, skipped = 0;
    CHECK(keel_broadcast_i64_try_recv(&bc, &cur, &v, &skipped) == KEEL_BCAST_LAGGED && skipped == 4);
    CHECK(keel_broadcast_i64_try_recv(&bc, &cur, &v, &skipped) == KEEL_BCAST_OK && v == 4);
    keel_upgradable_rwlock_t urw;
    keel_upgradable_rwlock_init(&urw);
    CHECK(keel_upgradable_rwlock_try_read(&urw) && keel_upgradable_rwlock_try_upgradable(&urw));
    CHECK(!keel_upgradable_rwlock_upgrade_to_write(&urw));
    keel_upgradable_rwlock_read_unlock(&urw);
    CHECK(keel_upgradable_rwlock_upgrade_to_write(&urw));
    keel_upgradable_rwlock_write_unlock(&urw);
    keel_singleflight_t sf;
    keel_singleflight_init(&sf);
    g_sf_loader_runs = 0;
    bool sh1 = true, sh2 = false;
    CHECK(keel_singleflight_do(&sf, 7, sf_load, NULL, &sh1) == 700 && !sh1);
    CHECK(keel_singleflight_do(&sf, 7, sf_load, NULL, &sh2) == 700 && sh2 && g_sf_loader_runs == 1);
}
static int dash_fail_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    (void)c; (void)arg; (void)out;
    return 503;  // Business error triggers Fail-Fast
}
static int dash_slow_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    bool* saw_cancel = arg;
    *saw_cancel = keel_cancel_is_canceled(c);
    *out = *saw_cancel ? -1 : 99;
    return *saw_cancel ? -1 : 0;
}
static int race_fast_branch(keel_cancel_state_t* c, void* arg, int64_t* out) {
    (void)c; (void)arg;
    *out = 777;
    return 0;
}

static void test_rt_task_scope_cancel_and_supervisor(void) {
    keel_task_scope_group_t grp;
    keel_task_scope_group_init(&grp, NULL, 0);
    bool sibling_canceled = false;
    CHECK(keel_task_scope_spawn(&grp, dash_fail_branch, NULL) == 0 &&
              keel_task_scope_spawn(&grp, dash_slow_branch, &sibling_canceled) == 1);
    int err = keel_task_scope_join_all(&grp);
    CHECK(err == 503 && grp.fail_fast_triggered && sibling_canceled);
    keel_cancel_source_t src;
    keel_cancel_source_init(&src);
    keel_cancel_state_t child, shielded;
    keel_cancel_init(&child, keel_cancel_source_token(&src), 0);
    keel_cancel_init_shielded(&shielded, 5000);
    keel_cancel_source_cancel(&src);
    CHECK(keel_cancel_is_canceled(&child));
    CHECK(!keel_cancel_is_canceled(&shielded));
    keel_task_scope_group_t rgrp;
    keel_task_scope_group_init(&rgrp, NULL, 0);
    bool loser_canceled = false;
    keel_task_scope_spawn(&rgrp, race_fast_branch, NULL);
    keel_task_scope_spawn(&rgrp, dash_slow_branch, &loser_canceled);
    size_t widx = 99;
    int64_t wval = 0;
    CHECK(keel_task_scope_race(&rgrp, &widx, &wval) == 0 && widx == 0 && wval == 777 && loser_canceled);
    keel_supervisor_t sup;
    keel_supervisor_init(&sup, 1);
    keel_chunk_pool_t pool;
    keel_chunk_pool_init(&pool);
    void* ch = keel_chunk_pool_acquire_64k(&pool);
    keel_supervisor_shutdown_and_drain(&sup, &pool, ch);
    CHECK(sup.stopping && sup.frozen_chunk_alerts == 1 && keel_chunk_pool_is_frozen(&pool, ch));
    CHECK(keel_supervisor_spawn_detached(&sup, NULL, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
    // The simulated native I/O owner has finished with its frozen chunk.
    keel_chunk_pool_release_64k(&pool, ch, false);
    keel_chunk_pool_destroy(&pool);
}
typedef struct { const uint8_t* data; size_t len; size_t pos; } MemReaderCtx;
static keel_io_err_t mem_read_fn(void* ctx, uint8_t* buf, size_t len, size_t* out_n) {
    MemReaderCtx* m = ctx;
    if (m->pos >= m->len) { *out_n = 0; return KEEL_IO_EOF; }
    size_t n = (m->len - m->pos) < len ? (m->len - m->pos) : len;
    memcpy(buf, m->data + m->pos, n);
    m->pos += n;
    *out_n = n;
    return KEEL_IO_OK;
}
typedef struct { size_t max_before_cancel; size_t written; keel_cancel_state_t* cancel; } PartialWriterCtx;
static keel_io_err_t partial_write_fn(void* ctx, const uint8_t* buf, size_t len, size_t* out_n) {
    (void)buf;
    PartialWriterCtx* w = ctx;
    size_t chunk = len < 4 ? len : 4;
    w->written += chunk;
    *out_n = chunk;
    if (w->written >= w->max_before_cancel && w->cancel) keel_cancel_trigger(w->cancel);
    return KEEL_IO_OK;
}
static int g_conn_destroyed_count = 0;
static void on_conn_destroy(int fd) { (void)fd; g_conn_destroyed_count++; }

static void test_rt_io_epoll_transfer_and_connpool(void) {
    keel_io_engine_t eng;
    CHECK(keel_io_engine_init(&eng));
    int fds[2] = {-1, -1};
#if defined(_WIN32)
    CHECK(_pipe(fds, 256, _O_BINARY) == 0);
#else
    CHECK(pipe(fds) == 0);
#endif
    int tag_val = 42;
    CHECK(keel_io_engine_watch_read(&eng, fds[0], &tag_val));
    const char msg[] = "ping";
#if defined(_WIN32)
    CHECK(_write(fds[1], msg, 4) == 4);
#else
    CHECK(write(fds[1], msg, 4) == 4);
#endif
    void* ready[4] = {0};
    CHECK(keel_io_engine_poll(&eng, ready, 4, 100) == 1 && ready[0] == &tag_val);
#if defined(_WIN32)
    CHECK(keel_io_engine_watch_read(&eng, fds[0], &tag_val));
    CHECK(keel_io_engine_watch_read(&eng, fds[1], NULL));
#endif
    CHECK(keel_io_engine_close_shielded(&eng, &fds[0]) == KEEL_IO_OK && fds[0] == -1);
#if defined(_WIN32)
    CHECK(eng.watch_count == 1 && eng.watches[0].fd == fds[1]);
#endif
    CHECK(keel_io_engine_close_shielded(&eng, &fds[0]) == KEEL_IO_OK);
    keel_io_engine_close_shielded(&eng, &fds[1]);
    keel_io_engine_destroy(&eng);
    const uint8_t payload[21] = "0123456789abcdefghij";
    MemReaderCtx rctx = {payload, 20, 0};
    uint8_t out[16];
    size_t out_n = 0;
    CHECK(keel_io_read_all_bounded((keel_reader_t){&rctx, mem_read_fn}, out, 10, &out_n) == KEEL_IO_LIMIT_EXCEEDED);
    keel_cancel_state_t cs;
    keel_cancel_init(&cs, NULL, 0);
    PartialWriterCtx wctx = {8, 0, &cs};
    keel_transfer_err_t te = keel_io_write_all((keel_writer_t){&wctx, partial_write_fn}, payload, 20, &cs);
    CHECK(te.cause == KEEL_IO_CANCELED && te.transferred == 8);
    keel_conn_pool_t cp;
    keel_conn_pool_init(&cp, 4);
    g_conn_destroyed_count = 0;
    int s0 = keel_conn_pool_acquire(&cp, NULL);
    keel_conn_pool_mark_tainted(&cp, s0);
    keel_conn_pool_release(&cp, s0, on_conn_destroy);
    CHECK(cp.evicted_tainted_count == 1 && g_conn_destroyed_count == 1);
}

static void test_rt_std_fs_path_mem_embed_sim_mount(void) {
    CHECK(keel_path_validate((keel_path_view_t){"../etc/passwd", 13}) == KEEL_IO_PERMISSION_DENIED);
    CHECK(keel_path_validate((keel_path_view_t){"/etc/passwd", 11}) == KEEL_IO_PERMISSION_DENIED);
    CHECK(keel_path_validate((keel_path_view_t){"bad\0name", 8}) == KEEL_IO_INVALID_PATH);
    CHECK(keel_path_validate((keel_path_view_t){"data/cfg.json", 13}) == KEEL_IO_OK);
    keel_memfs_t mfs;
    keel_memfs_init(&mfs);
    keel_fs_t fs = keel_memfs_as_fs(&mfs);
    const uint8_t hello[] = "keel-fs";
    CHECK(fs.write_atomic(fs.ctx, fs.read_only, (keel_path_view_t){"a.txt", 5}, hello, 7) == KEEL_IO_OK);
    keel_fs_t ro = keel_fs_read_only(fs);
    CHECK(ro.write_atomic(ro.ctx, ro.read_only, (keel_path_view_t){"b.txt", 5}, hello, 7) == KEEL_IO_READ_ONLY);
    uint8_t buf[32]; size_t n = 0;
    CHECK(ro.read_bounded(ro.ctx, (keel_path_view_t){"a.txt", 5}, buf, sizeof(buf), &n) == KEEL_IO_OK && n == 7 && memcmp(buf, "keel-fs", 7) == 0);
    static const uint8_t asset_bytes[] = "v0.1";
    keel_embed_entry_t e_entries[1] = {{"ver.txt", asset_bytes, 4}};
    keel_embedfs_t efs = {e_entries, 1};
    keel_mountfs_t mnt;
    keel_mountfs_init(&mnt);
    CHECK(keel_mountfs_mount(&mnt, "assets", keel_embedfs_as_fs(&efs)));
    CHECK(keel_mountfs_mount(&mnt, "tmp", fs));
    keel_fs_t vfs = keel_mountfs_as_fs(&mnt);
    CHECK(vfs.read_bounded(vfs.ctx, (keel_path_view_t){"assets/ver.txt", 14}, buf, sizeof(buf), &n) == KEEL_IO_OK && n == 4);
    CHECK(vfs.write_atomic(vfs.ctx, vfs.read_only, (keel_path_view_t){"assets/x", 8}, hello, 7) == KEEL_IO_READ_ONLY);
    keel_sim_storage_t* st = malloc(sizeof(*st));
    CHECK(st != NULL);
    keel_sim_storage_init(st);
    keel_simfs_t sfs = {st};
    keel_fs_t sf = keel_simfs_as_fs(&sfs);
    CHECK(sf.write_atomic(sf.ctx, sf.read_only, (keel_path_view_t){"state.bin", 9}, hello, 7) == KEEL_IO_OK);
    keel_sim_storage_crash_and_reboot(st);
    CHECK(sf.read_bounded(sf.ctx, (keel_path_view_t){"state.bin", 9}, buf, 7, &n) == KEEL_IO_OK && memcmp(buf, "keel-fs", 7) == 0);
    free(st);
    keel_memfs_destroy(&mfs);
}
typedef struct { keel_atomic_i64_t counter; keel_mutex_t mutex; int64_t guarded_sum; } ThreadState;
#ifdef _WIN32
static unsigned __stdcall add_with_mutex(void* arg) {
#else
static void* add_with_mutex(void* arg) {
#endif
    ThreadState* state = arg;
    for (int i = 0; i < 1000; ++i) {
        keel_atomic_i64_fetch_add(&state->counter, 1, KEEL_MEM_RELAXED);
        CHECK(keel_mutex_lock(&state->mutex));
        state->guarded_sum += 1;
        keel_mutex_unlock(&state->mutex);
    }
    return 0;
}

static void test_rt_multithreaded_atomic_and_mutex(void) {
    ThreadState state = {0};
    keel_mutex_init(&state.mutex);
#ifdef _WIN32
    HANDLE threads[4];
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) {
        threads[i] = (HANDLE)_beginthreadex(NULL, 0, add_with_mutex, &state, 0, NULL);
        CHECK(threads[i] != NULL);
    }
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) {
        CHECK(WaitForSingleObject(threads[i], INFINITE) == WAIT_OBJECT_0);
        CloseHandle(threads[i]);
    }
#else
    pthread_t threads[4];
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) {
        CHECK(pthread_create(&threads[i], NULL, add_with_mutex, &state) == 0);
    }
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) {
        CHECK(pthread_join(threads[i], NULL) == 0);
    }
#endif
    CHECK(keel_atomic_i64_load(&state.counter, KEEL_MEM_SEQ_CST) == 4000);
    CHECK(state.guarded_sum == 4000);
}
static void check_allocated_path(const char* path, const char* expected, const char* message) {
    check(path && strcmp(path, expected) == 0, message, __LINE__);
    free((void*)path);
}
#ifdef _WIN32
#define path_exists(path) (GetFileAttributesA(path) != INVALID_FILE_ATTRIBUTES)
#else
#define path_exists(path) (access(path, F_OK) == 0)
#endif

static void test_stage1_cli_helpers(void) {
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
    CHECK(keel_run_cmd("exit /b 0") == 0);
    CHECK(keel_run_cmd("exit /b 7") == 7);
#else
    CHECK(keel_run_cmd("exit 0") == 0);
    CHECK(keel_run_cmd("exit 7") == 7);
    CHECK(keel_run_cmd("kill -TERM $$") == 128 + SIGTERM);
#endif
    const char* file = ".keel_runtime_remove_file_test";
    FILE* stream = fopen(file, "wb");
    CHECK(stream != NULL && fwrite("keel", 1, 4, stream) == 4 && fclose(stream) == 0);
    CHECK(keel_file_exists(file) == 1);
    CHECK(keel_file_exists(".keel_runtime_remove_file_test/.") == 0);
    CHECK(keel_file_exists("./.") == 1);
    CHECK(keel_remove_file(file) == 0 && !path_exists(file));
    CHECK(keel_remove_file(file) == -1);
#if defined(_WIN32)
    const wchar_t* unicode_file = L".keel_runtime_\x2013.keel";
    stream = _wfopen(unicode_file, L"wb");
    CHECK(stream != NULL && fclose(stream) == 0);
    CHECK(keel_file_exists(".keel_runtime_\xe2\x80\x93.keel") == 1);
    CHECK(DeleteFileW(unicode_file) != 0);
#endif
    const char* name = "KEEL_WAVE1_TEST_ENV";
#ifdef _WIN32
    CHECK(_putenv_s(name, "stage1-value") == 0);
#else
    CHECK(setenv(name, "stage1-value", 1) == 0);
#endif
    CHECK(strcmp(keel_env_get(name), "stage1-value") == 0);
#ifdef _WIN32
    CHECK(_putenv_s(name, "") == 0);
#else
    CHECK(unsetenv(name) == 0);
#endif
    CHECK(strcmp(keel_env_get(name), "") == 0);
    CHECK(strcmp(keel_env_get(NULL), "") == 0);
}
#ifdef _WIN32
typedef BY_HANDLE_FILE_INFORMATION DirectoryInfo;
static bool directory_info(const char* path, DirectoryInfo* info) {
    char full_path[MAX_PATH + 1];
    DWORD len = GetFullPathNameA(path, (DWORD)sizeof(full_path), full_path, NULL);
    if (!len || len >= sizeof(full_path)) return false;
    while (len > 3 && (full_path[len - 1] == '\\' || full_path[len - 1] == '/')) {
        full_path[--len] = '\0';
    }
    HANDLE handle = CreateFileA(full_path, FILE_READ_ATTRIBUTES,
                                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (handle == INVALID_HANDLE_VALUE) return false;
    bool ok = GetFileInformationByHandle(handle, info) != 0;
    CloseHandle(handle);
    return ok && (info->dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY);
}
#else
typedef struct stat DirectoryInfo;
static bool directory_info(const char* path, DirectoryInfo* info) {
    return stat(path, info) == 0 && S_ISDIR(info->st_mode);
}
#endif
static bool same_directory(const char* a, const char* b) {
    DirectoryInfo first, second;
    if (!directory_info(a, &first) || !directory_info(b, &second)) return false;
#ifdef _WIN32
    return first.dwVolumeSerialNumber == second.dwVolumeSerialNumber &&
           first.nFileIndexHigh == second.nFileIndexHigh && first.nFileIndexLow == second.nFileIndexLow;
#else
    return first.st_dev == second.st_dev && first.st_ino == second.st_ino;
#endif
}
static bool absolute_path(const char* path) {
#ifdef _WIN32
    size_t len = strlen(path);
    return len >= 3 && ((path[1] == ':' && (path[2] == '\\' || path[2] == '/')) ||
                        (path[0] == '\\' && path[1] == '\\'));
#else
    return path[0] == '/';
#endif
}

static void test_stage1_path_realpath_and_temp_dir(void) {
    const char* cwd = keel_path_realpath(".");
    CHECK(*cwd && absolute_path(cwd) && same_directory(cwd, "."));
    free((void*)cwd);
    CHECK(!*keel_path_realpath(NULL) && !*keel_path_realpath(""));
    const char* prefix = "keel runtime test-";
    const char* paths[] = {keel_make_temp_dir(prefix), keel_make_temp_dir(prefix)};
    CHECK(*paths[0] && *paths[1] && strcmp(paths[0], paths[1]) != 0);
#ifdef _WIN32
    char expected_parent[MAX_PATH + 1];
    DWORD len = GetTempPathA((DWORD)sizeof(expected_parent), expected_parent);
    CHECK(len > 0 && len < sizeof(expected_parent));
#else
    const char* tmpdir = getenv("TMPDIR");
    const char* expected_parent = tmpdir && *tmpdir ? tmpdir : "/tmp";
#endif
    for (size_t i = 0; i < ARRAY_COUNT(paths); ++i) {
        const char* path = paths[i];
        const char* separator = strrchr(path, '/');
#ifdef _WIN32
        const char* backslash = strrchr(path, '\\');
        if (backslash && (!separator || backslash > separator)) separator = backslash;
#endif
        DirectoryInfo info;
        CHECK(directory_info(path, &info) && separator && strncmp(separator + 1, prefix, strlen(prefix)) == 0);
        size_t parent_len = (size_t)(separator - path) + 1;
        char* parent = malloc(parent_len + 1);
        CHECK(parent != NULL);
        memcpy(parent, path, parent_len);
        parent[parent_len] = '\0';
        CHECK(same_directory(parent, expected_parent));
        free(parent);
        CHECK(keel_remove_dir(path) == 0 && !path_exists(path));
        free((void*)path);
    }
}

int64_t keel_test_runtime_cases(void) {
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
    puts("All keel runtime tests passed!");
    return 0;
}
"""


def run(stage, *command, cwd, env=None):
    result = subprocess.run(
        [str(part) for part in command],
        cwd=cwd, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"{stage} failed with exit status {result.returncode}\n"
            f"{result.args!r}\n{result.stdout}{result.stderr}"
        )
    return result


def verify_runtime(compiler):
    env = None
    if os.name != "nt":
        # Resolve relative TMPDIR from the caller's cwd before launching in the project.
        tmpdir = os.environ.get("TMPDIR")
        if tmpdir and not os.path.isabs(tmpdir):
            env = {**os.environ, "TMPDIR": os.path.join(os.getcwd(), tmpdir)}

    with TemporaryDirectory(prefix="keel-runtime-") as directory:
        project = Path(directory).resolve()
        source = project / "main.keel"
        source.write_text(KEEL_MAIN, encoding="utf-8")
        (project / "runtime_probe.c").write_text(C_PROBE, encoding="utf-8")
        (project / "keel.mod").write_text(
            '.{ name: "runtime_probe", capabilities: [.fs, .proc, .env, .ffi, .unsafe], }\n',
            encoding="utf-8",
        )
        headers = json.dumps(f"-iquote{INCLUDE_DIR}", ensure_ascii=False)
        c_standard = "-std=c11" if os.name == "nt" else "-std=c99"
        (project / "build.keel").write_text(f"""\
pub fn build(mut b: Build) -> void {{
    let probe = b.add_exe("runtime_probe", b.path("main.keel"))
    probe.add_c_source_files([b.path("runtime_probe.c")],
        ["{c_standard}", "-pedantic-errors", "-Wall", "-Wextra", "-O2", {headers}])
}}
""", encoding="utf-8")

        cache = f"--global-cache-dir={project / 'cache'}"
        binary = project / ("probe.exe" if os.name == "nt" else "probe")
        run("Keel frontend", compiler, "check", source, cache, cwd=project, env=env)
        run("C and Keel compilation and native link", compiler, "build", project,
            cache, "--release", "-o", binary, cwd=project, env=env)

        if os.name == "nt":
            scratch = project / "runtime tmp"
            scratch.mkdir()
            env = {**os.environ, "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)}
        result = run("runtime probe", binary, cwd=project, env=env)
        if SUCCESS not in result.stdout.splitlines():
            raise AssertionError(f"unexpected runtime output\n{result.stdout}{result.stderr}")
        print(SUCCESS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path, help="path to the public keelc executable")
    options = parser.parse_args()
    verify_runtime(options.compiler.resolve(strict=True))
