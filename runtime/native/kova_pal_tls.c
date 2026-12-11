#include "kova_pal_tls.h"
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#ifdef _MSC_VER
#define TLS_STORAGE __declspec(thread)
#else
#define TLS_STORAGE _Thread_local
#endif
#else
#include <pthread.h>
#define TLS_STORAGE _Thread_local
#endif
enum { TLS_CAPACITY = 32 };
typedef struct {
    void *cell;
    void (*destroy)(void *);
} tls_slot;
typedef struct {
    tls_slot slots[TLS_CAPACITY];
    unsigned count;
} tls_table;
static TLS_STORAGE tls_table table;
static void tls_drain(void *value) {
    tls_table *state = value;
    for (;;) {
        unsigned next = state->count;
        while (next && !state->slots[next - 1].destroy) --next;
        if (!next) break;
        tls_slot slot = state->slots[next - 1];
        state->slots[next - 1].destroy = NULL;
        slot.destroy(slot.cell);
    }
    state->count = 0;
}
#ifdef _WIN32
static void NTAPI tls_thread_detach(PVOID module, DWORD reason, PVOID reserved) {
    (void)module; (void)reserved;
    if (reason == DLL_THREAD_DETACH || reason == DLL_PROCESS_DETACH) tls_drain(&table);
}
/* Keep the callback and the PE TLS directory even with /OPT:REF. */
#ifdef _MSC_VER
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
static pthread_once_t tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t tls_key;
static void tls_drain_at_exit(void) {
    tls_table *state = pthread_getspecific(tls_key); if (!state) return;
    if (pthread_setspecific(tls_key, NULL)) abort();
    tls_drain(state);
    if (pthread_setspecific(tls_key, NULL)) abort();
}
#ifdef __APPLE__
// Darwin tears down Mach-O TLS storage before user pthread-key destructors.
extern void _tlv_atexit(void (*destroy)(void *), void *value);
static void tls_drain_before_tlv_free(void *value) {
    if (pthread_setspecific(tls_key, NULL)) abort();
    tls_drain(value);
}
#endif
static void tls_init(void) {
    if (pthread_key_create(&tls_key, tls_drain) || atexit(tls_drain_at_exit)) abort();
}
static void tls_arm(void) {
    if (pthread_once(&tls_once, tls_init) || pthread_setspecific(tls_key, &table)) abort();
#ifdef __APPLE__
    _tlv_atexit(tls_drain_before_tlv_free, &table);
#endif
}
#endif
void keel_tls_register(void *cell, void (*destroy)(void *)) {
    for (unsigned i = 0; i < table.count; ++i) {
        if (table.slots[i].cell == cell) return;
    }
    if (table.count == TLS_CAPACITY) abort();
    if (!table.count) tls_arm();
    table.slots[table.count++] = (tls_slot){ cell, destroy };
}
