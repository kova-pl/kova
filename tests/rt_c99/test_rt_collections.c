#include "kova/runtime/rt_alloc.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_http_tls.h"

/* Keep the runtime's C11 ABI declarations intact when compiling this C99 test. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_types.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <process.h>
#include <windows.h>
#else
#include <pthread.h>
#endif

#if defined(__APPLE__)
#include <mach/mach.h>
#endif

#ifndef __has_feature
#define __has_feature(feature) 0
#endif
#if !defined(_WIN32) && (__has_feature(address_sanitizer) || defined(__SANITIZE_ADDRESS__))
#define KEEL_TEST_ASAN_HEAP_HOOKS 1
#include <sanitizer/allocator_interface.h>
#endif

#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))

/* Keep all checks and their side effects active in release builds. */
static void check(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "%s\n", message);
    abort();
}

#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
static bool count_heap_calls;
static size_t allocations;
static size_t frees;

/* The hooks must use lock-free operations to avoid reentering the allocator. */
#define SIZE_T_LOCK_FREE(type, macro) (__builtin_types_compatible_p(size_t, type) && (macro) == 2)
typedef char heap_hook_atomics_must_be_lock_free[
    __GCC_ATOMIC_BOOL_LOCK_FREE == 2 &&
    (SIZE_T_LOCK_FREE(unsigned char, __GCC_ATOMIC_CHAR_LOCK_FREE) ||
     SIZE_T_LOCK_FREE(unsigned short, __GCC_ATOMIC_SHORT_LOCK_FREE) ||
     SIZE_T_LOCK_FREE(unsigned int, __GCC_ATOMIC_INT_LOCK_FREE) ||
     SIZE_T_LOCK_FREE(unsigned long, __GCC_ATOMIC_LONG_LOCK_FREE) ||
     SIZE_T_LOCK_FREE(unsigned long long, __GCC_ATOMIC_LLONG_LOCK_FREE)) ? 1 : -1];
#undef SIZE_T_LOCK_FREE

static void SANITIZER_CDECL on_allocation(const volatile void* ptr, size_t size) {
    (void)size;
    if (ptr && __atomic_load_n(&count_heap_calls, __ATOMIC_RELAXED)) {
        __atomic_fetch_add(&allocations, 1, __ATOMIC_RELAXED);
    }
}

static void SANITIZER_CDECL on_free(const volatile void* ptr) {
    if (ptr && __atomic_load_n(&count_heap_calls, __ATOMIC_RELAXED)) {
        __atomic_fetch_add(&frees, 1, __ATOMIC_RELAXED);
    }
}

static void start_counting_heap_calls(void) {
    __atomic_store_n(&allocations, 0, __ATOMIC_RELAXED);
    __atomic_store_n(&frees, 0, __ATOMIC_RELAXED);
    __atomic_store_n(&count_heap_calls, true, __ATOMIC_RELAXED);
}

static void stop_counting_heap_calls(void) {
    __atomic_store_n(&count_heap_calls, false, __ATOMIC_RELAXED);
}
#endif

static void* address(int64_t handle) {
    return (void*)(intptr_t)handle;
}

static keel_chunk_mgr_t* enter_arena(void) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    check(arena, "create request arena");
    keel_mem_push(arena);
    return arena;
}

static void leave_arena(keel_chunk_mgr_t* arena) {
    keel_mem_pop();
    keel_chunk_mgr_dispose(arena);
}

/* The bootstrap seed declares these legacy vector entries directly. */
extern int64_t keel_ivec_new(void);
extern int64_t keel_ivec_len(int64_t handle);
extern int64_t keel_ivec_push(int64_t handle, int64_t value);
extern int64_t keel_ivec_get(int64_t handle, int64_t index);
extern int64_t keel_ivec_set(int64_t handle, int64_t index, int64_t value);
extern int64_t keel_svec_new(void);
extern int64_t keel_svec_len(int64_t handle);
extern int64_t keel_svec_push(int64_t handle, const char* value);
extern const char* keel_svec_get(int64_t handle, int64_t index);
extern int64_t keel_svec_set(int64_t handle, int64_t index, const char* value);

static void test_legacy_vector_bounds(void) {
    check(keel_ivec_len(0) == 0 && keel_ivec_get(0, 0) == 0 &&
              keel_ivec_set(0, 0, 1) == -1, "integer vector null handle");
    check(keel_svec_len(0) == 0 && strcmp(keel_svec_get(0, 0), "") == 0 &&
              keel_svec_set(0, 0, "x") == -1, "string vector null handle");
    keel_chunk_mgr_t* arena = enter_arena();
    const int64_t integers = keel_ivec_new();
    const int64_t strings = keel_svec_new();
    check(integers && strings, "allocate legacy vectors");
    check(keel_ivec_get(integers, 0) == 0 &&
              strcmp(keel_svec_get(strings, 0), "") == 0, "legacy vectors start empty");
    for (int64_t i = 0; i < 33; ++i) {
        check(keel_ivec_push(integers, i + 1) == i, "grow integer vector");
        check(keel_svec_push(strings, "x") == i, "grow string vector");
    }
    check(keel_ivec_len(integers) == 33 && keel_svec_len(strings) == 33, "legacy vector lengths");
    const int64_t invalid[] = {INT64_MIN, -1, 33, INT64_MAX};
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        check(keel_ivec_get(integers, invalid[i]) == 0 &&
                  keel_ivec_set(integers, invalid[i], 1) == -1, "integer vector bounds");
        check(strcmp(keel_svec_get(strings, invalid[i]), "") == 0 &&
                  keel_svec_set(strings, invalid[i], "x") == -1, "string vector bounds");
    }
    check(keel_ivec_get(integers, 32) == 33 && keel_ivec_set(integers, 32, 34) == 0 &&
              keel_ivec_get(integers, 32) == 34, "last integer vector slot");
    check(strcmp(keel_svec_get(strings, 32), "x") == 0 && keel_svec_set(strings, 32, "y") == 0 &&
              strcmp(keel_svec_get(strings, 32), "y") == 0, "last string vector slot");
    leave_arena(arena);
}

static bool arena_owns(const keel_chunk_mgr_t* arena, const void* ptr) {
    return ptr && keel_chunk_from_ptr(ptr) == arena->chunk;
}

typedef struct {
    int64_t bytes;
    int64_t handles;
    int64_t attempts;
} audit_baseline_t;

static audit_baseline_t audit_baseline(void) {
    audit_baseline_t baseline;
    baseline.bytes = keel_rt_audit_live_bytes();
    baseline.handles = keel_rt_audit_live_handles();
    baseline.attempts = keel_rt_audit_alloc_total();
    return baseline;
}

static void check_live(audit_baseline_t baseline, const char* message) {
    check(keel_rt_audit_live_bytes() == baseline.bytes && keel_rt_audit_live_handles() == baseline.handles,
          message);
}

static void test_audit_live_heap(void) {
    const audit_baseline_t baseline = audit_baseline();
    const int64_t bytes = keel_bytes_create(0);
    check(bytes && keel_rt_audit_live_handles() == baseline.handles + 1 &&
              keel_rt_audit_live_bytes() > baseline.bytes, "an undestroyed empty Bytes owns a heap handle");
    const audit_baseline_t bytes_header = audit_baseline();
    check(keel_bytes_reserve(bytes, 128) &&
              keel_rt_audit_live_bytes() == bytes_header.bytes + keel_bytes_capacity(bytes) &&
              keel_rt_audit_live_handles() == bytes_header.handles, "Bytes reserve charges its exact capacity");

    const audit_baseline_t before_vec = audit_baseline();
    const int64_t vec = keel_typed_buf_create(64, 64, 0);
    check(vec && keel_rt_audit_live_handles() == before_vec.handles + 1 &&
              keel_rt_audit_live_bytes() > before_vec.bytes, "an undestroyed empty Vec owns a heap handle");
    const audit_baseline_t vec_header = audit_baseline();
    check(keel_typed_buf_reserve(vec, 2) && keel_typed_buf_reserve(vec, 3) &&
              keel_rt_audit_live_bytes() == vec_header.bytes + 64 * keel_typed_buf_cap(vec) &&
              keel_rt_audit_live_handles() == vec_header.handles, "Vec growth charges only its current capacity");
    keel_typed_buf_destroy(vec);
    check_live(before_vec, "destroying Vec leaves only the deliberately live Bytes");
    keel_bytes_destroy(bytes);
    check_live(baseline, "destroying Bytes and Vec restores both counters");

    const int64_t buf = keel_buf_new();
    check(buf && keel_rt_audit_live_handles() == baseline.handles + 1 &&
              keel_rt_audit_live_bytes() > baseline.bytes, "string buffer owns header and text storage");
    const audit_baseline_t before_growth = audit_baseline();
    char text[129];
    memset(text, 'k', sizeof(text) - 1);
    text[sizeof(text) - 1] = '\0';
    check(keel_buf_push_str_r(buf, text) == 0 && keel_rt_audit_live_bytes() > before_growth.bytes,
          "growing a string buffer increases live bytes");
    keel_buf_free(buf);
    check_live(baseline, "destroying the grown string buffer restores both counters");
}

static int64_t create_word_buffer(int64_t capacity) {
    return keel_typed_buf_create(8, 8, capacity);
}

static void test_audit_oom(void) {
    const audit_baseline_t baseline = audit_baseline();
    keel_rt_audit_oom_arm(0);
    check(!keel_bytes_create(32) && keel_rt_audit_oom_hits() == 1 &&
              keel_rt_audit_alloc_total() == baseline.attempts + 1, "arm(0) fails the Bytes header");
    check_live(baseline, "an injected header failure owns no heap storage");

    int64_t (*const create[])(int64_t) = {keel_bytes_create, create_word_buffer};
    for (size_t i = 0; i < ARRAY_COUNT(create); ++i) {
        const audit_baseline_t before = audit_baseline();
        keel_rt_audit_oom_arm(1);
        check(keel_rt_audit_oom_hits() == 0 && !create[i](8) && keel_rt_audit_oom_hits() == 1 &&
                  keel_rt_audit_alloc_total() == before.attempts + 2, "the second attempt fails payload allocation");
        check_live(before, "payload allocation failure rolls back the header");
    }

    const int64_t bytes = keel_bytes_from_str("k");
    const int64_t buf = keel_buf_new();
    check(bytes && buf, "create buffers before injecting OOM into growth");
    const audit_baseline_t before_reserve = audit_baseline();
    char* const bytes_data = keel_bytes_data(bytes);
    keel_rt_audit_oom_arm(0);
    check(keel_bytes_reserve(bytes, 0) && !keel_bytes_reserve(bytes, 128) &&
              keel_rt_audit_oom_hits() == 1 && keel_rt_audit_alloc_total() == before_reserve.attempts + 1 &&
              keel_bytes_data(bytes) == bytes_data && keel_bytes_capacity(bytes) == 1 && keel_bytes_at(bytes, 0) == 'k',
          "no-op reserve consumes no attempt and failed growth preserves the Bytes");
    check_live(before_reserve, "failed realloc preserves the exact live footprint");

    char text[129];
    memset(text, 'k', sizeof(text) - 1);
    text[sizeof(text) - 1] = '\0';
    keel_buf_push_str(buf, "prefix");
    keel_rt_audit_oom_arm(0);
    check(keel_buf_push_str_r(buf, text) == -1 && keel_rt_audit_oom_hits() == 1 &&
              strcmp(keel_buf_as_str(buf), "prefix") == 0, "failed string growth preserves its contents");
    check_live(before_reserve, "failed string growth keeps both counters");

    keel_rt_audit_oom_arm(0);
    {
        keel_chunk_mgr_t* const arena = enter_arena();
        const audit_baseline_t scoped = audit_baseline();
        check(keel_bytes_create(80) && keel_typed_buf_create(64, 64, 8) && keel_buf_new() &&
                  keel_rt_audit_alloc_total() == scoped.attempts && keel_rt_audit_oom_hits() == 0,
              "arena allocation bypasses heap accounting and injection");
        check_live(scoped, "arena storage leaves both live heap counters unchanged");
        leave_arena(arena);
    }
    keel_rt_audit_oom_disarm();
    check(keel_bytes_reserve(bytes, 128) && keel_buf_push_str_r(buf, text) == 0 &&
              keel_rt_audit_oom_hits() == 0, "disarm cancels a pending failure");
    keel_bytes_destroy(bytes);
    keel_buf_free(buf);
    check_live(baseline, "all OOM and recovery paths restore the original heap baseline");
}

#if defined(_WIN32)
static unsigned __stdcall allocate_empty_bytes(void* result) {
#else
static void* allocate_empty_bytes(void* result) {
#endif
    int64_t* handle = result;
    *handle = keel_bytes_create(0);
    return 0;
}

static void test_audit_concurrent_oom(void) {
    const audit_baseline_t baseline = audit_baseline();
    int64_t handles[8] = {0};
#if defined(_WIN32)
    HANDLE threads[ARRAY_COUNT(handles)];
#else
    pthread_t threads[ARRAY_COUNT(handles)];
#endif
    keel_rt_audit_oom_arm(2);
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) {
#if defined(_WIN32)
        threads[i] = (HANDLE)_beginthreadex(NULL, 0, allocate_empty_bytes, &handles[i], 0, NULL);
        check(threads[i] != NULL, "start concurrent allocation thread");
#else
        check(pthread_create(&threads[i], NULL, allocate_empty_bytes, &handles[i]) == 0,
              "start concurrent allocation thread");
#endif
    }
    for (size_t i = 0; i < ARRAY_COUNT(threads); ++i) {
#if defined(_WIN32)
        check(WaitForSingleObject(threads[i], INFINITE) == WAIT_OBJECT_0, "join concurrent allocation thread");
        check(CloseHandle(threads[i]) != 0, "close concurrent allocation thread handle");
#else
        check(pthread_join(threads[i], NULL) == 0, "join concurrent allocation thread");
#endif
    }
    int64_t successes = 0;
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) successes += handles[i] != 0;
    check(successes == 7 && keel_rt_audit_oom_hits() == 1 &&
              keel_rt_audit_alloc_total() == baseline.attempts + 8 &&
              keel_rt_audit_live_handles() == baseline.handles + successes,
          "concurrent allocations share one countdown and exactly one failure");
    keel_rt_audit_oom_disarm();
    check(keel_rt_audit_oom_hits() == 1, "disarm preserves the recorded hit");
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) keel_bytes_destroy(handles[i]);
    check_live(baseline, "concurrent allocations restore the baseline when released");
}

static void test_audit_http_wire(void) {
    const audit_baseline_t baseline = audit_baseline();
    keel_rt_audit_oom_arm(0);
    check(!keel_http_wire_open(-1, 0, NULL) && keel_rt_audit_oom_hits() == 1, "wire open can fail cleanly");
    check_live(baseline, "failed wire open leaves no live storage");
    keel_rt_audit_oom_arm(0);
    check(keel_http_wire_try_open(-1, 0, NULL) == KEEL_HTTP_OUT_OF_MEMORY &&
              keel_rt_audit_oom_hits() == 1, "checked open preserves the allocation error");
    check_live(baseline, "failed checked wire open leaves no live storage");

    static const char header[] = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 24576\r\n\r\n";
    enum { body_size = 24576 };
    char request[sizeof(header) + body_size];
    const int64_t request_size = (int64_t)(sizeof(request) - 1);
    memcpy(request, header, sizeof(header) - 1);
    memset(request + sizeof(header) - 1, 'k', body_size);
    request[sizeof(request) - 1] = '\0';
    const int64_t listener = keel_tcp_listen_loopback(0);
    check(listener >= 0, "listen for the wire allocation test");
    const int64_t failure_attempts[] = {0, 1, 0, -1};
    for (size_t i = 0; i < ARRAY_COUNT(failure_attempts); ++i) {
        const int64_t fail_after = failure_attempts[i];
        const int64_t client = keel_tcp_connect_loopback(keel_tcp_local_port(listener));
        check(client >= 0, "connect to the wire test listener");
        const int64_t server = keel_tcp_accept(listener);
        check(server >= 0, "accept the wire test connection");
        const int64_t wire = keel_http_wire_open(server, 0, NULL);
        check(wire && keel_rt_audit_live_handles() == baseline.handles + 1 &&
                  keel_rt_audit_live_bytes() > baseline.bytes, "wire owns its header and host bytes");
        const audit_baseline_t before_read = audit_baseline();
        keel_http_wire_timeouts(wire, 1000000000, 1000000000);
        check(keel_tcp_send_bytes(client, request, request_size) == request_size,
              "send a request large enough to grow the read buffer");
        if (fail_after >= 0) keel_rt_audit_oom_arm(fail_after);
        int64_t used = keel_http_wire_scan_begin(wire, 1, request_size);
        while (used > 0 && used < request_size)
            used = keel_http_wire_scan_next(wire, 0, request_size);
        const char* frame = used == request_size ? keel_http_wire_scan_take(wire, used) : NULL;
        if (fail_after >= 0) {
            check(!frame && keel_http_wire_error(wire) == KEEL_HTTP_OUT_OF_MEMORY && keel_rt_audit_oom_hits() == 1 &&
                      keel_rt_audit_alloc_total() == before_read.attempts + fail_after + 1,
                  "cold pool allocation and cold or warm read growth fail at the selected attempt");
        } else {
            check(frame && strcmp(frame, request) == 0, "wire reads the full request after disarming");
            free((char*)frame);
        }
        check_live(before_read, "frame completion or failure releases the entire read buffer");
        keel_rt_audit_oom_disarm();
        keel_http_wire_destroy(wire);
        keel_tcp_close(client);
        check_live(baseline, "wire destroy returns both live counters exactly to baseline");
    }
    keel_tcp_close(listener);
}

extern int64_t keel_bytes_evacuate(int64_t handle);

static void test_bytes_null_handle_abi(void) {
    const audit_baseline_t baseline = audit_baseline();
    const int64_t valid = keel_bytes_from_str("keel");
    const int64_t empty = keel_bytes_create(0);
    check(valid != 0 && empty != 0, "create valid Bytes handles for null ABI checks");

    const audit_baseline_t before = audit_baseline();

    keel_bytes_destroy(0);
    keel_bytes_commit(0, 0);
    keel_bytes_commit(0, 16);
    keel_bytes_commit(0, -1);
    keel_bytes_clear(0);

    check(keel_bytes_len(0) == 0 && keel_bytes_capacity(0) == 0 && keel_bytes_data(0) == NULL,
          "null Bytes read metadata returns zero or NULL");
    check(keel_bytes_at(0, 0) == -1 && keel_bytes_at(0, -1) == -1 &&
              keel_bytes_index_of_byte(0, 'k', 0) == -1,
          "null Bytes index operations return -1");
    check(keel_bytes_borrow_cstr(0, 0) == NULL && keel_bytes_text_view(0) == NULL &&
              keel_bytes_to_str(0) == NULL &&
              keel_bytes_snapshot_text(0).status == KEEL_BYTES_TEXT_INVALID,
          "null Bytes text views and conversions return NULL or INVALID");
    check(keel_bytes_evacuate(0) == 0 &&
              keel_bytes_slice(0, 0, 0) == 0 && keel_bytes_slice(0, 0, 1) == 0 &&
              keel_bytes_slice_owned(0, 0, 0) == 0 && keel_bytes_slice_owned(0, 0, 1) == 0 &&
              keel_bytes_from_str(NULL) == 0 && keel_bytes_from_str_owned(NULL) == 0,
          "null Bytes handle-producing entries return 0 without forging a handle");
    check(!keel_bytes_is_arena_backed(0) && !keel_bytes_reserve(0, 0) && !keel_bytes_reserve(0, 16) &&
              !keel_bytes_push(0, 'a') && !keel_bytes_set(0, 0, 'a') &&
              !keel_bytes_valid_text(0) && !keel_bytes_has_text(NULL),
          "null Bytes boolean and mutation entries return false");
    check(!keel_bytes_append(0, 0) && !keel_bytes_append(0, valid) &&
              !keel_bytes_append(0, empty) && !keel_bytes_append(valid, 0) &&
              !keel_bytes_append_str(0, "abc") && !keel_bytes_append_str(0, "") &&
              !keel_bytes_append_str(valid, NULL),
          "null Bytes append entries return false");
    check(!keel_bytes_eq(0, 0) && !keel_bytes_eq(0, valid) && !keel_bytes_eq(valid, 0) &&
              !keel_bytes_eq(0, empty) && !keel_bytes_eq(empty, 0) &&
              !keel_bytes_starts_with(0, 0) && !keel_bytes_starts_with(0, valid) &&
              !keel_bytes_starts_with(0, empty) && !keel_bytes_starts_with(valid, 0) &&
              !keel_bytes_ends_with(0, 0) && !keel_bytes_ends_with(0, valid) &&
              !keel_bytes_ends_with(0, empty) && !keel_bytes_ends_with(valid, 0),
          "null Bytes comparison entries return false");

    check(keel_rt_audit_alloc_total() == before.attempts,
          "null Bytes ABI calls perform zero heap allocations");
    check_live(before, "null Bytes ABI calls leave live heap accounting unchanged");
    check(keel_bytes_len(valid) == 4 && memcmp(keel_bytes_data(valid), "keel", 4) == 0,
          "null Bytes ABI calls leave valid Bytes untouched");

    keel_bytes_destroy(valid);
    keel_bytes_destroy(empty);
    check_live(baseline, "null Bytes ABI test restores heap baseline");
}

static void test_heap_bytes(void) {
    keel_bytes_destroy(0);
    keel_bytes_destroy(0);
    check(!keel_bytes_create(-1) && !keel_bytes_is_arena_backed(0), "reject invalid Bytes capacity");
    const int64_t alias = keel_bytes_create_owned(16);
    check(alias != 0, "create buffer for aliased string append");
    memcpy(keel_bytes_data(alias), "123456789abcdef", 16);
    keel_bytes_commit(alias, 16);
    const char* alias_text = keel_bytes_borrow_cstr(alias, 0);
    check(alias_text && keel_bytes_append_str(alias, alias_text) &&
              keel_bytes_capacity(alias) > 16 && keel_bytes_len(alias) == 31 &&
              memcmp(keel_bytes_data(alias), "123456789abcdef\0" "123456789abcdef", 31) == 0,
          "append a borrowed string across buffer growth");
    keel_bytes_destroy(alias);
    const int64_t buffer = keel_bytes_create(1);
    check(buffer && !keel_bytes_is_arena_backed(buffer) && keel_bytes_push(buffer, 0xff),
          "create and push to heap Bytes");
    check(keel_bytes_append_str(buffer, "keel") && keel_bytes_push(buffer, 0) && keel_bytes_append(buffer, buffer),
          "grow heap Bytes and append to itself");
    const int64_t prefix = keel_bytes_slice(buffer, 0, 5);
    const int64_t suffix = keel_bytes_slice(buffer, 6, 12);
    const int64_t empty = keel_bytes_slice(buffer, 12, 12);
    const int64_t text_bytes = keel_bytes_from_str("keel");
    check(prefix && suffix && empty && text_bytes && !keel_bytes_is_arena_backed(suffix),
          "heap slicing and string construction");
    check(keel_bytes_len(buffer) == 12 && keel_bytes_starts_with(buffer, prefix) &&
              keel_bytes_ends_with(buffer, suffix) && keel_bytes_starts_with(buffer, empty) &&
              keel_bytes_ends_with(buffer, empty) && !keel_bytes_starts_with(buffer, text_bytes) &&
              !keel_bytes_ends_with(buffer, text_bytes) && !keel_bytes_starts_with(prefix, buffer) &&
              !keel_bytes_ends_with(prefix, buffer),
          "prefix and suffix comparisons cover binary, empty, and oversized matches");
    check(keel_bytes_index_of_byte(buffer, 0xff, 1) == 6 && keel_bytes_index_of_byte(buffer, 0, 0) == 5 &&
              keel_bytes_index_of_byte(buffer, 0, 6) == 11 && keel_bytes_index_of_byte(buffer, 'z', 0) == -1 &&
              keel_bytes_index_of_byte(buffer, 0, -1) == -1 && keel_bytes_index_of_byte(buffer, 0, 12) == -1 &&
              keel_bytes_index_of_byte(buffer, 256, 0) == -1 && !keel_bytes_to_str(buffer),
          "byte search handles unsigned and NUL bytes, bounds, and missing matches");
    const char* borrowed = keel_bytes_borrow_cstr(buffer, 7);
    check(borrowed == keel_bytes_data(buffer) + 7 && strcmp(borrowed, "keel") == 0 &&
              !keel_bytes_borrow_cstr(prefix, 1) && !keel_bytes_borrow_cstr(buffer, -1) &&
              !keel_bytes_borrow_cstr(buffer, 12) && !keel_bytes_borrow_cstr(0, 0),
          "borrow only an in-bounds NUL-terminated suffix without copying");
    const char* text = keel_bytes_to_str(text_bytes);
    check(text && strcmp(text, "keel") == 0, "heap conversion produces an independent string");
    free((char*)text);

    check(keel_bytes_reserve(buffer, 128) && keel_bytes_capacity(buffer) >= 140 &&
              keel_bytes_len(buffer) == 12 && keel_bytes_at(buffer, 6) == 0xff,
          "reserve adds room beyond length and preserves contents");
    const int64_t capacity = keel_bytes_capacity(buffer);
    char* const data = keel_bytes_data(buffer);
    check(!keel_bytes_reserve(buffer, -1) && !keel_bytes_reserve(buffer, INT64_MAX) &&
              keel_bytes_capacity(buffer) == capacity && keel_bytes_data(buffer) == data,
          "invalid Bytes reserve leaves storage intact");
    keel_bytes_clear(buffer);
    check(keel_bytes_len(buffer) == 0 && keel_bytes_capacity(buffer) == capacity &&
              keel_bytes_data(buffer) == data && keel_bytes_push(buffer, 'x') && keel_bytes_at(buffer, 0) == 'x',
          "clear keeps reusable capacity");
    const int64_t handles[] = {buffer, prefix, suffix, empty, text_bytes};
    for (size_t i = 0; i < ARRAY_COUNT(handles); ++i) keel_bytes_destroy(handles[i]);
}

static void test_bytes_text_validation_and_conversion(void) {
    const audit_baseline_t baseline = audit_baseline();

    check(keel_bytes_valid_text(0) == 0, "null Bytes handle fails text validation");
    check(keel_bytes_to_str(0) == NULL, "null Bytes handle converts to NULL");
    check(keel_rt_audit_alloc_total() == baseline.attempts,
          "null Bytes text validation and conversion make no allocation attempts");
    check_live(baseline, "null Bytes text conversion leaves live heap unchanged");

    {
        keel_chunk_mgr_t* const scope = enter_arena();
        const int64_t used_before = keel_chunk_mgr_stats(scope).used_bytes;
        check(keel_bytes_valid_text(0) == 0 && keel_bytes_to_str(0) == NULL,
              "null Bytes handle is rejected inside a scoped arena");
        check(keel_chunk_mgr_stats(scope).used_bytes == used_before,
              "null Bytes text conversion consumes no arena bytes");
        leave_arena(scope);
    }

    const int64_t empty = keel_bytes_create(0);
    check(empty != 0, "create empty Bytes for text conversion");
    const audit_baseline_t before_empty = audit_baseline();
    check(keel_bytes_valid_text(empty) == 1, "valid empty Bytes passes text validation");
    const char* empty_text = keel_bytes_to_str(empty);
    check(empty_text != NULL && strcmp(empty_text, "") == 0,
          "valid empty Bytes converts to an empty string");
    check(keel_rt_audit_alloc_total() == before_empty.attempts,
          "empty Bytes text conversion makes no heap allocation");

    const char* const sample_utf8 = "keel-\xc3\xa9-\xe6\xbc\xa2";
    const int64_t valid_utf8 = keel_bytes_from_str(sample_utf8);
    check(valid_utf8 != 0 && keel_bytes_valid_text(valid_utf8) == 1,
          "valid UTF-8 Bytes passes text validation");
    const char* converted = keel_bytes_to_str(valid_utf8);
    check(converted != NULL && strcmp(converted, sample_utf8) == 0,
          "valid UTF-8 Bytes converts to the expected string");
    free((char*)converted);

    const audit_baseline_t before_oom = audit_baseline();
    keel_rt_audit_oom_arm(0);
    check(keel_bytes_to_str(valid_utf8) == NULL && keel_rt_audit_oom_hits() == 1,
          "OOM during Bytes to_str returns NULL");
    keel_rt_audit_oom_disarm();
    check_live(before_oom, "OOM during Bytes to_str leaves heap counters unchanged");

    const int64_t invalid_utf8 = keel_bytes_create(2);
    check(invalid_utf8 != 0 && keel_bytes_push(invalid_utf8, 0xff) && keel_bytes_push(invalid_utf8, 0xfe),
          "create invalid UTF-8 Bytes");
    const audit_baseline_t before_invalid = audit_baseline();
    check(keel_bytes_valid_text(invalid_utf8) == 0 && keel_bytes_to_str(invalid_utf8) == NULL,
          "invalid UTF-8 Bytes fails validation and converts to NULL");
    check(keel_rt_audit_alloc_total() == before_invalid.attempts,
          "invalid UTF-8 Bytes conversion makes no allocation attempt");

    const int64_t embedded_nul = keel_bytes_create(3);
    check(embedded_nul != 0 && keel_bytes_push(embedded_nul, 'a') &&
              keel_bytes_push(embedded_nul, 0) && keel_bytes_push(embedded_nul, 'b'),
          "create Bytes with embedded NUL");
    const audit_baseline_t before_nul = audit_baseline();
    check(keel_bytes_valid_text(embedded_nul) == 0 && keel_bytes_to_str(embedded_nul) == NULL,
          "Bytes with embedded NUL fails validation and converts to NULL");
    check(keel_rt_audit_alloc_total() == before_nul.attempts,
          "embedded NUL Bytes conversion makes no allocation attempt");

    keel_bytes_destroy(empty);
    keel_bytes_destroy(valid_utf8);
    keel_bytes_destroy(invalid_utf8);
    keel_bytes_destroy(embedded_nul);
    check_live(baseline, "text validation and conversion test restores heap baseline");
}

static void test_bytes_zero_initialized_capacity(void) {
    const int64_t heap = keel_bytes_create(37);
    check(heap, "create heap Bytes for zero-initialized capacity");
    const int64_t heap_capacity = keel_bytes_capacity(heap);
    check(heap_capacity >= 37, "heap Bytes exposes requested capacity");
    keel_bytes_commit(heap, heap_capacity);
    for (int64_t i = 0; i < heap_capacity; ++i)
        check(keel_bytes_at(heap, i) == 0, "fresh heap Bytes capacity is zero-initialized");
    check(keel_bytes_reserve(heap, 53) && keel_bytes_capacity(heap) > heap_capacity,
          "grow heap Bytes capacity for zero-initialization check");
    const int64_t heap_grown = keel_bytes_capacity(heap);
    keel_bytes_commit(heap, heap_grown);
    for (int64_t i = 0; i < heap_grown; ++i)
        check(keel_bytes_at(heap, i) == 0, "grown heap Bytes capacity is zero-initialized");
    keel_bytes_destroy(heap);

    keel_chunk_mgr_t* const scope = enter_arena();
    const int64_t arena = keel_bytes_create(41);
    check(arena && keel_bytes_is_arena_backed(arena), "create arena Bytes for zero-initialized capacity");
    const int64_t arena_capacity = keel_bytes_capacity(arena);
    check(arena_capacity >= 41, "arena Bytes exposes requested capacity");
    keel_bytes_commit(arena, arena_capacity);
    for (int64_t i = 0; i < arena_capacity; ++i)
        check(keel_bytes_at(arena, i) == 0, "fresh arena Bytes capacity is zero-initialized");
    check(keel_bytes_reserve(arena, 79) && keel_bytes_capacity(arena) > arena_capacity,
          "grow arena Bytes capacity for zero-initialization check");
    const int64_t arena_grown = keel_bytes_capacity(arena);
    keel_bytes_commit(arena, arena_grown);
    for (int64_t i = 0; i < arena_grown; ++i)
        check(keel_bytes_at(arena, i) == 0, "grown arena Bytes capacity is zero-initialized");
    leave_arena(scope);
}

static void test_nested_bytes(void) {
    const int64_t heap = keel_bytes_from_str("heap");
    keel_chunk_mgr_t* const outer = enter_arena();
    const int64_t buffer = keel_bytes_from_str("outer");
    check(buffer && keel_bytes_is_arena_backed(buffer) && arena_owns(outer, address(buffer)) &&
              arena_owns(outer, keel_bytes_data(buffer)),
          "scoped Bytes header and initial data belong to the creation arena");
    {
        keel_chunk_mgr_t* const inner = enter_arena();
        const keel_chunk_mgr_stats_t inner_before = keel_chunk_mgr_stats(inner);
        check(keel_bytes_reserve(buffer, 8192) && keel_bytes_append(buffer, buffer) &&
                  keel_bytes_append(heap, heap) && arena_owns(outer, keel_bytes_data(buffer)) &&
                  !keel_bytes_is_arena_backed(heap) &&
                  keel_chunk_mgr_stats(inner).used_bytes == inner_before.used_bytes,
              "heap and arena Bytes retain their allocator during nested growth");
        const int64_t slice = keel_bytes_slice(buffer, 2, 7);
        check(slice && arena_owns(inner, address(slice)) && arena_owns(inner, keel_bytes_data(slice)),
              "slice uses the arena active at the time of the copy");
        const int64_t used = keel_chunk_mgr_stats(inner).used_bytes;
        keel_bytes_destroy(slice);
        keel_bytes_destroy(slice);
        check(keel_bytes_len(slice) == 5 && keel_chunk_mgr_stats(inner).used_bytes == used,
              "scoped Bytes destroy is a no-op");
        const char* text = keel_bytes_to_str(slice);
        check(arena_owns(inner, text) && strcmp(text, "terou") == 0, "slice converts to scoped text");
        leave_arena(inner);
    }
    char* const data = keel_bytes_data(buffer);
    check(!keel_bytes_reserve(buffer, 2 * KEEL_CHUNK_SIZE) && keel_bytes_data(buffer) == data &&
              keel_bytes_len(buffer) == 10 && memcmp(data, "outerouter", 10) == 0,
          "arena budget exhaustion preserves Bytes data");
    keel_bytes_destroy(heap);
    leave_arena(outer);
}

typedef int64_t (*owned_bytes_factory_t)(int64_t source, const char* text);

static int64_t make_owned_bytes(int64_t source, const char* text) {
    (void)source;
    (void)text;
    return keel_bytes_create_owned(1);
}

static int64_t slice_owned_bytes(int64_t source, const char* text) {
    (void)text;
    return keel_bytes_slice_owned(source, 1, 4);
}

static int64_t copy_owned_text(int64_t source, const char* text) {
    (void)source;
    return keel_bytes_from_str_owned(text);
}

static void test_owned_bytes_in_scoped_arena(void) {
    const audit_baseline_t baseline = audit_baseline();
    int64_t survivors[3] = {0};
    {
        keel_chunk_mgr_t* const scope = enter_arena();
        const int64_t source = keel_bytes_from_str("scoped");
        check(source && arena_owns(scope, keel_bytes_data(source)), "source bytes belong to the scoped arena");
        const char* text = keel_bytes_to_str(source);
        check(text && arena_owns(scope, text), "source text belongs to the scoped arena");
        const int64_t scoped_used = keel_chunk_mgr_stats(scope).used_bytes;
        const owned_bytes_factory_t create[] = {make_owned_bytes, slice_owned_bytes, copy_owned_text};

        for (size_t i = 0; i < ARRAY_COUNT(create); ++i) {
            const owned_bytes_factory_t make = create[i];
            for (int64_t fail_after = 0; fail_after <= 1; ++fail_after) {
                const audit_baseline_t before = audit_baseline();
                keel_rt_audit_oom_arm(fail_after);
                check(!make(source, text) && keel_rt_audit_oom_hits() == 1 &&
                          keel_rt_audit_alloc_total() == before.attempts + fail_after + 1,
                      "owned Bytes allocation reports header and payload OOM inside an arena");
                keel_rt_audit_oom_disarm();
                check_live(before, "owned Bytes OOM leaves no audited storage");
            }
            const int64_t handle = make(source, text);
            check(handle && !keel_bytes_is_arena_backed(handle) && !arena_owns(scope, address(handle)) &&
                      !arena_owns(scope, keel_bytes_data(handle)) &&
                      keel_rt_audit_live_handles() == baseline.handles + 1 &&
                      keel_rt_audit_live_bytes() > baseline.bytes,
                  "owned Bytes header and data use audited heap storage inside an arena");
            keel_bytes_destroy(handle);
            check_live(baseline, "destroy releases owned Bytes while the arena is active");
        }

        for (size_t i = 0; i < ARRAY_COUNT(survivors); ++i) survivors[i] = create[i](source, text);
        check(survivors[0] && survivors[1] && survivors[2], "allocate buffers to retain across arena teardown");
        check(keel_bytes_append_str(survivors[0], "grown") && !keel_bytes_is_arena_backed(survivors[0]) &&
                  !arena_owns(scope, keel_bytes_data(survivors[0])), "owned Bytes grow on the heap inside an arena");
        check(keel_bytes_set(source, 1, 'X'), "mutate the arena source after taking owned copies");
        const int64_t empty = keel_bytes_slice_owned(source, 6, 6);
        check(empty && !keel_bytes_is_arena_backed(empty) && keel_bytes_len(empty) == 0 &&
                  !keel_bytes_slice_owned(source, 3, 7), "owned slice handles empty and out-of-bounds ranges");
        keel_bytes_destroy(empty);
        check(keel_chunk_mgr_stats(scope).used_bytes == scoped_used,
              "owned Bytes operations leave arena storage untouched");
        leave_arena(scope);
    }
    const char* const expected[] = {"grown", "cop", "scoped"};
    for (size_t i = 0; i < ARRAY_COUNT(survivors); ++i) {
        const size_t length = strlen(expected[i]);
        check(keel_bytes_len(survivors[i]) == (int64_t)length &&
                  memcmp(keel_bytes_data(survivors[i]), expected[i], length) == 0,
              "owned Bytes remain valid after arena destruction");
        keel_bytes_destroy(survivors[i]);
    }
    check_live(baseline, "owned Bytes surviving arena teardown are released by destroy");
}

typedef struct {
    int64_t size;
    int64_t align;
} element_t;

static const element_t elements[] = {{1, 1}, {8, 8}, {24, 8}, {64, 64}};

static unsigned char* aligned_data(int64_t handle, element_t elem) {
    const int64_t base = keel_typed_buf_data(handle);
    check(base && (uintptr_t)base % (uintptr_t)elem.align == 0, "typed storage is aligned");
    return address(base);
}

static int64_t exercise_typed_buffer(element_t elem, bool scoped) {
    const int64_t buffer = keel_typed_buf_create(elem.size, elem.align, 0);
    check(buffer && keel_typed_buf_is_arena_backed(buffer) == scoped && !keel_typed_buf_data(buffer) &&
              !keel_typed_buf_len(buffer) && !keel_typed_buf_cap(buffer) && keel_typed_buf_reserve(buffer, 0),
          "typed buffer starts empty and captures its allocator");
    check(keel_typed_buf_reserve(buffer, 3) && keel_typed_buf_len(buffer) == 0, "reserve exposes uninitialized slots");
    unsigned char* base = aligned_data(buffer, elem);
    for (int i = 0; i < 3; ++i) memset(base + i * elem.size, i + 1, (size_t)elem.size);
    keel_typed_buf_set_len(buffer, 3);
    const int64_t before = keel_typed_buf_cap(buffer);
    check(keel_typed_buf_reserve(buffer, before) && keel_typed_buf_data(buffer) == (intptr_t)base,
          "reserve without growth retains the data pointer");
    check(keel_typed_buf_reserve(buffer, before + 1) && keel_typed_buf_cap(buffer) == 2 * before,
          "reserve doubles capacity when adding one slot");
    base = aligned_data(buffer, elem);
    for (int64_t i = 0; i < elem.size * 3; ++i) {
        check(base[i] == i / elem.size + 1, "growth preserves all initialized elements");
    }
    const int64_t capacity = keel_typed_buf_cap(buffer);
    keel_typed_buf_set_len(buffer, -1);
    keel_typed_buf_set_len(buffer, capacity + 1);
    check(keel_typed_buf_len(buffer) == 3 && !keel_typed_buf_reserve(buffer, -1), "reject invalid typed lengths");
    if (elem.size > 1 || scoped) {
        check(!keel_typed_buf_reserve(buffer, INT64_MAX) && keel_typed_buf_cap(buffer) == capacity &&
                  keel_typed_buf_data(buffer) == (intptr_t)base && keel_typed_buf_len(buffer) == 3 && base[0] == 1,
              "oversized typed reserve leaves original storage intact");
    }
    keel_typed_buf_clear(buffer);
    check(!keel_typed_buf_len(buffer) && keel_typed_buf_cap(buffer) == capacity &&
              keel_typed_buf_data(buffer) == (intptr_t)base,
          "typed clear retains its allocation");
    return buffer;
}

static void test_heap_typed_buffers(void) {
    keel_typed_buf_set_len(0, 1);
    keel_typed_buf_clear(0);
    keel_typed_buf_destroy(0);
    check(!keel_typed_buf_data(0) && !keel_typed_buf_len(0) && !keel_typed_buf_cap(0) &&
              !keel_typed_buf_is_arena_backed(0) && !keel_typed_buf_reserve(0, 1),
          "zero typed handle is safe");
    check(!keel_typed_buf_create(0, 1, 1) && !keel_typed_buf_create(8, 0, 1) &&
              !keel_typed_buf_create(24, 3, 1) && !keel_typed_buf_create(24, 16, 1) &&
              !keel_typed_buf_create(1, 1, -1) && !keel_typed_buf_create(64, 64, INT64_MAX),
          "typed creation rejects invalid layout, capacity, and overflow");
    for (size_t i = 0; i < ARRAY_COUNT(elements); ++i) {
        keel_typed_buf_destroy(exercise_typed_buffer(elements[i], false));
    }
    keel_typed_buf_destroy(exercise_typed_buffer((element_t){128, 128}, false));
}

static void test_nested_typed_buffer(void) {
    keel_chunk_mgr_t* const outer = enter_arena();
    const int64_t buffer = keel_typed_buf_create(128, 128, 1);
    check(buffer && arena_owns(outer, address(buffer)) && keel_typed_buf_cap(buffer) == 1,
          "typed header and initial capacity use the scoped arena");
    unsigned char* base = aligned_data(buffer, (element_t){128, 128});
    check(arena_owns(outer, base), "aligned initial typed storage is arena-owned");
    memset(base, 0x5a, 128);
    keel_typed_buf_set_len(buffer, 1);
    {
        keel_chunk_mgr_t* const inner = enter_arena();
        const int64_t used = keel_chunk_mgr_stats(inner).used_bytes;
        check(keel_typed_buf_reserve(buffer, 16), "grow outer typed buffer inside nested scope");
        base = aligned_data(buffer, (element_t){128, 128});
        check(arena_owns(outer, base) && base[127] == 0x5a && keel_chunk_mgr_stats(inner).used_bytes == used,
              "typed reserve uses the captured arena and preserves initialized contents");
        leave_arena(inner);
    }
    check(!keel_typed_buf_reserve(buffer, KEEL_CHUNK_SIZE) && aligned_data(buffer, (element_t){128, 128}) == base &&
              keel_typed_buf_cap(buffer) >= 16 && keel_typed_buf_len(buffer) == 1 && base[0] == 0x5a,
          "arena budget exhaustion preserves typed storage");
    const int64_t used = keel_chunk_mgr_stats(outer).used_bytes;
    keel_typed_buf_destroy(buffer);
    keel_typed_buf_destroy(buffer);
    check(keel_typed_buf_len(buffer) == 1 && keel_chunk_mgr_stats(outer).used_bytes == used,
          "scoped typed destroy is a no-op");
    leave_arena(outer);
}

#if defined(__APPLE__)
static mach_vm_size_t resident_bytes(void) {
    mach_task_basic_info_data_t info = {0};
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    check(task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info,
                    &count) == KERN_SUCCESS,
          "read resident memory");
    return info.resident_size;
}
#endif

static void check_requests(void (*request)(int index, const char* payload), const char* payload) {
    enum { warmup = 1000, requests = 100000 };
    const size_t baseline = keel_global_chunk_pool_stats().checked_out;
    for (int i = 0; i < warmup; ++i) request(i, payload);
    const keel_chunk_pool_stats_t warmed = keel_global_chunk_pool_stats();
    check(warmed.checked_out == baseline, "warmup returns all arena chunks");
#if defined(__APPLE__)
    const mach_vm_size_t warmed_rss = resident_bytes();
#endif
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    start_counting_heap_calls();
#endif
    for (int i = 0; i < requests; ++i) {
        request(i, payload);
        const keel_chunk_pool_stats_t pool = keel_global_chunk_pool_stats();
        check(pool.checked_out == baseline && pool.total_allocated == warmed.total_allocated,
              "each warm request returns all chunks and reuses existing allocations");
    }
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    stop_counting_heap_calls();
    check(__atomic_load_n(&allocations, __ATOMIC_RELAXED) == 0 &&
              __atomic_load_n(&frees, __ATOMIC_RELAXED) == 0,
          "warm scoped requests make zero heap allocation or free calls");
#endif
#if defined(__APPLE__)
    check(resident_bytes() <= warmed_rss + 4 * 1024 * 1024, "warm scoped requests keep flat RSS");
#endif
    check(!keel_mem_has_scoped_arena(), "request teardown restores the ambient allocator");
}

static void scoped_bytes_request(int index, const char* payload) {
    (void)index;
    keel_chunk_mgr_t* const scope = enter_arena();
    const int64_t buffer = keel_bytes_create(4096);
    check(buffer && arena_owns(scope, address(buffer)) && arena_owns(scope, keel_bytes_data(buffer)) &&
              keel_bytes_append_str(buffer, payload) && keel_bytes_push(buffer, '!') &&
              keel_bytes_capacity(buffer) > 4096 && arena_owns(scope, keel_bytes_data(buffer)),
          "scoped requests grow through a 4 KiB boundary");
    const int64_t copy = keel_bytes_slice(buffer, 0, 4097);
    check(copy && arena_owns(scope, address(copy)) && arena_owns(scope, keel_bytes_data(copy)),
          "request slice is arena-owned");
    const char* text = keel_bytes_to_str(copy);
    check(arena_owns(scope, text) && text[4096] == '!' && text[4097] == '\0' &&
              memcmp(text, payload, 4096) == 0,
          "request string preserves the prefix and appended byte");
    leave_arena(scope);
}

static void scoped_typed_buffer_request(int index, const char* payload) {
    (void)payload;
    keel_chunk_mgr_t* const scope = enter_arena();
    const int64_t buffer = exercise_typed_buffer(elements[(size_t)index % ARRAY_COUNT(elements)], true);
    check(arena_owns(scope, address(buffer)) && arena_owns(scope, address(keel_typed_buf_data(buffer))),
          "scoped typed request storage belongs to its arena");
    leave_arena(scope);
}

static void test_scoped_requests(void) {
    char payload[4097];
    memset(payload, 'k', sizeof(payload) - 1);
    payload[sizeof(payload) - 1] = '\0';
    check_requests(scoped_bytes_request, payload);
    check_requests(scoped_typed_buffer_request, NULL);
}

int main(void) {
    test_legacy_vector_bounds();
    check(!keel_mem_has_scoped_arena(), "tests start without a scoped arena");
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    check(__sanitizer_install_malloc_and_free_hooks(on_allocation, on_free) > 0, "install sanitizer heap hooks");
    start_counting_heap_calls();
#endif
    test_bytes_null_handle_abi();
    test_heap_bytes();
    test_bytes_zero_initialized_capacity();
    test_heap_typed_buffers();
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    stop_counting_heap_calls();
    const size_t heap_allocations = __atomic_load_n(&allocations, __ATOMIC_RELAXED);
    check(heap_allocations > 0 && heap_allocations == __atomic_load_n(&frees, __ATOMIC_RELAXED),
          "heap buffer allocations are visible and balanced");
#endif
    test_nested_typed_buffer();
    test_nested_bytes();
    test_bytes_text_validation_and_conversion();
    test_owned_bytes_in_scoped_arena();
    test_scoped_requests();
    test_audit_live_heap();
    test_audit_oom();
    test_audit_concurrent_oom();
    test_audit_http_wire();
    puts("runtime collections passed (100,000 Bytes and 100,000 typed-buffer requests)");
    return 0;
}
