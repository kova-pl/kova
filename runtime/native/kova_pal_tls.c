#include "kova_pal_tls.h"
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <limits.h>
#include <pthread.h>
#include <stdatomic.h>
#ifndef PTHREAD_DESTRUCTOR_ITERATIONS
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif
static pthread_once_t tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t tls_key;
static _Atomic bool tls_ready;
static unsigned char tls_tombstones[PTHREAD_DESTRUCTOR_ITERATIONS + 1];
static bool tls_is_tombstone(const void *value) {
    uintptr_t addr = (uintptr_t)value;
    uintptr_t base = (uintptr_t)tls_tombstones;
    return addr >= base && addr < base + sizeof(tls_tombstones);
}
static bool tls_key_drained(void) {
    return atomic_load_explicit(&tls_ready, memory_order_acquire) &&
           tls_is_tombstone(pthread_getspecific(tls_key));
}
#endif
#ifdef _MSC_VER
#define TLS_STORAGE __declspec(thread)
#else
#define TLS_STORAGE _Thread_local
#endif
enum { TLS_CAPACITY = 32 };
typedef struct tls_slot {
    void *cell; void (*destroy)(void *);
    struct tls_slot *pending;
} tls_slot;
typedef struct tls_chunk {
    struct tls_chunk *prev; unsigned count;
    tls_slot slots[TLS_CAPACITY];
} tls_chunk;
typedef struct {
    tls_chunk inline_chunk, *chunk; tls_slot *pending;
    // Zero outside teardown. Allow up to 32 new cells while draining.
    unsigned budget;
    bool drained;
} tls_table;
static TLS_STORAGE tls_table table;
static void tls_drain(void *value) {
#ifndef _WIN32
    if (tls_is_tombstone(value)) {
        size_t idx = (size_t)((const unsigned char *)value - tls_tombstones);
        if (idx + 1 < sizeof(tls_tombstones) &&
            pthread_setspecific(tls_key, &tls_tombstones[idx + 1])) abort();
        return;
    }
    if (tls_key_drained()) return;
#endif
    tls_table *state = value;
    if (state->budget || state->drained) return;
#ifndef _WIN32
    if (pthread_setspecific(tls_key, NULL)) abort();
#endif
    state->budget = TLS_CAPACITY + 1;
    while (state->pending) {
        tls_slot *slot = state->pending; state->pending = slot->pending;
        if (slot->destroy) slot->destroy(slot->cell);
    }
    while (state->chunk && state->chunk != &state->inline_chunk) {
        tls_chunk *chunk = state->chunk; state->chunk = chunk->prev;
        free(chunk);
    }
    state->chunk = NULL; state->inline_chunk.count = state->budget = 0;
    state->drained = true;
#ifndef _WIN32
    if (pthread_setspecific(tls_key, &tls_tombstones[0])) abort();
#endif
}
#ifdef _WIN32
static void NTAPI tls_thread_detach(PVOID module, DWORD reason, PVOID reserved) {
    (void)module; (void)reserved;
    if (reason == DLL_THREAD_DETACH || reason == DLL_PROCESS_DETACH) tls_drain(&table);
}
#ifdef _MSC_VER // Keep the callback and PE TLS directory even with /OPT:REF.
#pragma section(".CRT$XLB", long, read)
#ifdef _WIN64
#pragma comment(linker, "/include:_tls_used")
#pragma comment(linker, "/include:kova_tls_callback")
#else
#pragma comment(linker, "/include:__tls_used")
#pragma comment(linker, "/include:_kova_tls_callback")
#endif
__declspec(allocate(".CRT$XLB")) PIMAGE_TLS_CALLBACK const kova_tls_callback = tls_thread_detach;
#else
PIMAGE_TLS_CALLBACK const kova_tls_callback __attribute__((section(".CRT$XLB"), used)) = tls_thread_detach;
#endif
static void tls_arm(void) {}
#else
#ifdef __APPLE__
extern void _tlv_atexit(void (*destroy)(void *), void *value);
#endif
static void tls_drain_at_exit(void) {
    void *value = pthread_getspecific(tls_key);
    if (value && !tls_is_tombstone(value)) {
        tls_drain(value);
    } else if (!value) {
        if (pthread_setspecific(tls_key, &tls_tombstones[0])) abort();
    }
}
static void tls_init(void) {
    if (pthread_key_create(&tls_key, tls_drain) || atexit(tls_drain_at_exit)) abort();
    atomic_store_explicit(&tls_ready, true, memory_order_release);
}
static void tls_arm(void) {
    if (pthread_once(&tls_once, tls_init) || pthread_setspecific(tls_key, &table)) abort();
#ifdef __APPLE__
    _tlv_atexit(tls_drain, &table); // Darwin frees TLS before pthread-key destructors.
#endif
}
#endif
bool keel_tls_tearing_down(void) {
#ifndef _WIN32
    if (tls_key_drained()) return true;
#endif
    return table.budget != 0 || table.drained;
}

void keel_tls_register(void *cell, void (*destroy)(void *)) {
#ifndef _WIN32
    if (tls_key_drained()) return;
#endif
    if (table.drained) return;
    // Keep drained slots visible to suppress repeated registration.
    for (tls_chunk *chunk = table.chunk; chunk; chunk = chunk->prev)
        for (unsigned i = 0; i < chunk->count; ++i)
            if (chunk->slots[i].cell == cell) return;
    if (table.budget == 1) abort();
    if (table.budget > 1) --table.budget;
    if (!table.chunk) {
        tls_arm(); table.chunk = &table.inline_chunk;
    } else if (table.chunk->count == TLS_CAPACITY) {
        tls_chunk *chunk = calloc(1, sizeof(*chunk)); if (!chunk) abort();
        chunk->prev = table.chunk; table.chunk = chunk;
    }
    tls_slot *slot = &table.chunk->slots[table.chunk->count++];
    *slot = (tls_slot){ cell, destroy, table.pending }; table.pending = slot;
}
