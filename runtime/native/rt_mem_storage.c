#include "rt_mem_internal.h"

/* Kova owns the list and uses only the low 32 bits as the atomic gate. */
static struct {
    union { uintptr_t align; KEEL_RT_ATOMIC(uint32_t) state; } gate;
    void* head;
} foreign_shards[64];

KEEL_WASM_ABI void* keel_mem_foreign_shards(void) { return foreign_shards; }

KEEL_WASM_ABI void keel_mem_spin_pause(void) {
#if !defined(__wasm__)
    keel_wait_spin_pause();
#endif
}
