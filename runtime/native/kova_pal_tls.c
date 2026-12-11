#include "kova_pal_tls.h"

#include <stdlib.h>

#ifdef _WIN32
#include <windows.h>
#define TLS_CALLBACK CALLBACK
#define TLS_STORAGE __declspec(thread)
#else
#include <pthread.h>
#define TLS_CALLBACK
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

static void TLS_CALLBACK tls_drain(void *value) {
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
static INIT_ONCE tls_once = INIT_ONCE_STATIC_INIT;
static DWORD tls_key = FLS_OUT_OF_INDEXES;

static BOOL CALLBACK tls_init(PINIT_ONCE once, PVOID param, PVOID *context) {
    (void)once;
    (void)param;
    (void)context;
    tls_key = FlsAlloc(tls_drain);
    return tls_key != FLS_OUT_OF_INDEXES;
}

static void tls_arm(void) {
    if (!InitOnceExecuteOnce(&tls_once, tls_init, NULL, NULL) ||
        !FlsSetValue(tls_key, &table)) abort();
}
#else
static pthread_once_t tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t tls_key;

#ifdef __APPLE__
// Darwin tears down Mach-O TLS storage before user pthread-key destructors.
extern void _tlv_atexit(void (*destroy)(void *), void *value);
static void tls_drain_before_tlv_free(void *value) {
    if (pthread_setspecific(tls_key, NULL)) abort();
    tls_drain(value);
}
#endif

static void tls_init(void) {
    if (pthread_key_create(&tls_key, tls_drain)) abort();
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
