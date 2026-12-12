/* Platform backing storage, wait gate, and allocation accounting. Packet
 * and slab ownership are managed by runtime/err/cold_storage.kova. */
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"
#include "rt_alloc_alignment.h"

#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"
#endif

typedef struct {
    KEEL_RT_ATOMIC(uint64_t) counters[3];
    void* available;
} kova_cold_store_t;

static kova_cold_store_t kova_cold_store;
static uint64_t kova_cold_oom[32]; /* Ready flag followed by the Kova packet. */

_Static_assert(256 % KEEL_MALLOC_ALIGNMENT == 0, "cold slabs must align every cell");
_Static_assert(offsetof(kova_cold_store_t, available) == sizeof(kova_cold_store.counters),
               "cold slab list follows the counter array");

uintptr_t kova_cold_store_address(void) { return (uintptr_t)&kova_cold_store; }
uintptr_t kova_cold_oom_address(void) { return (uintptr_t)kova_cold_oom; }
size_t kova_cold_malloc_alignment(void) { return KEEL_MALLOC_ALIGNMENT; }

#if defined(__wasm__)
static keel_wasm_lock_t kova_cold_gate;
void kova_cold_lock_store(void) { keel_wasm_lock(&kova_cold_gate); }
void kova_cold_unlock_store(void) { keel_wasm_unlock(&kova_cold_gate); }
#else
#include "keel/runtime/rt_internal.h"
static keel_wait_gate_t kova_cold_gate;
void kova_cold_lock_store(void) { keel_wait_gate_lock(&kova_cold_gate); }
void kova_cold_unlock_store(void) { keel_wait_gate_unlock(&kova_cold_gate); }
#endif

void kova_cold_track_alloc(uintptr_t address, size_t size, bool root) {
#if !defined(KEEL_WASM_MINIMAL)
    if (root) keel_perf_count(KEEL_PERF_cold_err_allocs_total, 1);
    keel_alloc_track_domain_record((void*)address, KEEL_ALLOC_TRACK_COLD_ERR, size);
#else
    (void)address;
    (void)size;
    (void)root;
#endif
}

void kova_cold_track_free(uintptr_t address) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_release((void*)address, KEEL_ALLOC_TRACK_COLD_ERR);
#else
    (void)address;
#endif
}
