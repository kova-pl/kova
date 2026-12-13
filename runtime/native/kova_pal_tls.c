#include "kova_pal_tls.h"
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
static pthread_once_t tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t tls_key;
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
} tls_table;
static TLS_STORAGE tls_table table;
static void tls_drain(void *value) {
    tls_table *state = value;
    if (state->budget) return;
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
static void tls_drain_at_exit(void) { void *value = pthread_getspecific(tls_key); if (value) tls_drain(value); }
static void tls_init(void) {
    if (pthread_key_create(&tls_key, tls_drain) || atexit(tls_drain_at_exit)) abort();
}
static void tls_arm(void) {
    if (pthread_once(&tls_once, tls_init) || pthread_setspecific(tls_key, &table)) abort();
#ifdef __APPLE__
    _tlv_atexit(tls_drain, &table); // Darwin frees TLS before pthread-key destructors.
#endif
}
#endif
void keel_tls_register(void *cell, void (*destroy)(void *)) {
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
