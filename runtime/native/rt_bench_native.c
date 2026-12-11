// Opt-in allocator wrapping for a benchmark executable and its static inputs.
#include <errno.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include "rt_bench_native.h"

#if defined(__APPLE__)
#include <malloc/malloc.h>

#define BENCH_WRAP(name) keel_bench_##name
#define real_malloc(size) malloc_zone_malloc(malloc_default_zone(), (size))
#define real_calloc(count, size) malloc_zone_calloc(malloc_default_zone(), (count), (size))

static malloc_zone_t* pointer_zone(void* pointer) {
    malloc_zone_t* zone = pointer ? malloc_zone_from_ptr(pointer) : NULL;
    return zone ? zone : malloc_default_zone();
}

static void* real_realloc(void* pointer, size_t size) {
    return malloc_zone_realloc(pointer_zone(pointer), pointer, size);
}

static void real_free(void* pointer) {
    if (pointer) malloc_zone_free(pointer_zone(pointer), pointer);
}
#else
#define BENCH_WRAP(name) __wrap_##name
#define real_malloc __real_malloc
#define real_calloc __real_calloc
#define real_realloc __real_realloc
#define real_free __real_free

void* real_malloc(size_t size);
void* real_calloc(size_t count, size_t size);
void* real_realloc(void* pointer, size_t size);
void real_free(void* pointer);
#endif

typedef struct allocation {
    uintptr_t address;
    size_t size;
    struct allocation* next;
} allocation_t;

enum { BUCKETS = 4096 };
static allocation_t* allocations[BUCKETS];
static atomic_flag gate = ATOMIC_FLAG_INIT;
static _Atomic bool enabled;
static _Thread_local uint64_t thread_alloc_calls;
static uint64_t malloc_calls, calloc_calls, realloc_calls, free_calls;
static uint64_t live_bytes, peak_bytes, dropped;

static void lock(void) {
    while (atomic_flag_test_and_set_explicit(&gate, memory_order_acquire)) {}
}

static void unlock(void) {
    atomic_flag_clear_explicit(&gate, memory_order_release);
}

static allocation_t** find(uintptr_t address) {
    allocation_t** slot = &allocations[(address >> 4 ^ address >> 16) % BUCKETS];
    while (*slot && (*slot)->address != address) slot = &(*slot)->next;
    return slot;
}

static void remember(void* pointer, size_t size) {
    if (!pointer) return;
    allocation_t* entry = real_malloc(sizeof(*entry));
    if (!entry) { ++dropped; return; }
    const uintptr_t address = (uintptr_t)pointer;
    allocation_t** slot = find(address);
    *entry = (allocation_t){address, size, *slot};
    *slot = entry;
    live_bytes += size;
    if (live_bytes > peak_bytes) peak_bytes = live_bytes;
}

static void forget(allocation_t** slot) {
    allocation_t* entry = *slot;
    if (!entry) return;
    live_bytes -= entry->size;
    *slot = entry->next;
    real_free(entry);
}

void keel_bench_native_start(void) {
    atomic_store_explicit(&enabled, true, memory_order_release);
}

uint64_t keel_bench_thread_native_calls(void) {
    return thread_alloc_calls;
}

void keel_bench_native_snapshot(keel_bench_native_snapshot_t* snapshot) {
    lock();
    *snapshot = (keel_bench_native_snapshot_t){malloc_calls, calloc_calls, realloc_calls, free_calls,
                                               peak_bytes, live_bytes, dropped};
    unlock();
}

int keel_bench_native_dump(FILE* file, const keel_bench_native_snapshot_t* snapshot) {
    return fprintf(file, ",\"native_alloc_calls\":%" PRIu64 ",\"native_alloc_bytes\":%" PRIu64
                   ",\"native_malloc_calls\":%" PRIu64 ",\"native_calloc_calls\":%" PRIu64
                   ",\"native_realloc_calls\":%" PRIu64 ",\"native_free_calls\":%" PRIu64
                   ",\"native_alloc_leak_bytes\":%" PRIu64 ",\"native_alloc_dropped\":%" PRIu64,
                   snapshot->malloc_calls + snapshot->calloc_calls + snapshot->realloc_calls,
                   snapshot->peak_bytes, snapshot->malloc_calls, snapshot->calloc_calls,
                   snapshot->realloc_calls, snapshot->free_calls, snapshot->live_bytes, snapshot->dropped);
}

void* BENCH_WRAP(malloc)(size_t size) {
    void* pointer = real_malloc(size);
    if (!atomic_load_explicit(&enabled, memory_order_acquire)) return pointer;
    const int saved = errno;
    lock();
    ++malloc_calls;
    ++thread_alloc_calls;
    remember(pointer, size);
    unlock();
    errno = saved;
    return pointer;
}

void* BENCH_WRAP(calloc)(size_t count, size_t size) {
    void* pointer = real_calloc(count, size);
    if (!atomic_load_explicit(&enabled, memory_order_acquire)) return pointer;
    const int saved = errno;
    lock();
    ++calloc_calls;
    ++thread_alloc_calls;
    remember(pointer, count * size);
    unlock();
    errno = saved;
    return pointer;
}

void* BENCH_WRAP(realloc)(void* pointer, size_t size) {
    if (!atomic_load_explicit(&enabled, memory_order_acquire)) return real_realloc(pointer, size);
    lock();
    ++realloc_calls;
    ++thread_alloc_calls;
    allocation_t** slot = find((uintptr_t)pointer);
    void* next = real_realloc(pointer, size);
    const int saved = errno;
    if (next) {
        forget(slot);
        remember(next, size);
    }
#if defined(__GLIBC__)
    // glibc frees a non-null pointer for realloc(pointer, 0).
    else if (size == 0) forget(slot);
#endif
    unlock();
    errno = saved;
    return next;
}

void BENCH_WRAP(free)(void* pointer) {
    if (atomic_load_explicit(&enabled, memory_order_acquire)) {
        const int saved = errno;
        lock();
        ++free_calls;
        forget(find((uintptr_t)pointer));
        unlock();
        errno = saved;
    }
    real_free(pointer);
}
