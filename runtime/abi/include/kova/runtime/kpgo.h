// Training-only ABI. Acquire a shard at worker entry and hoist its base.
#ifndef KOVA_RUNTIME_KPGO_H
#define KOVA_RUNTIME_KPGO_H
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>

typedef _Atomic(uint64_t) kpgo_word;
typedef struct {
    kpgo_word target, count;
} kpgo_icp_entry;
typedef struct {
    kpgo_word total;
    kpgo_icp_entry entries[4];
    kpgo_word evictions;
} kpgo_icp_cache;
typedef struct {
    kpgo_word *base;
    kpgo_icp_cache *icp_base;
    uint32_t shard_id, generation;
    kpgo_word *flags;
} kpgo_tls_state;

enum { KPGO_OVERFLOW = 1, KPGO_LOSS = 2 };
extern _Thread_local kpgo_tls_state kpgo_tls;

// The catalog is a canonical, empty v2 profile. Dictionary entries are
// sorted by relocated address, and refer to its function table by index.
typedef struct {
    uint64_t address;
    uint32_t function, reserved;
} kpgo_symbol;
typedef struct {
    const char *output;
    const void *catalog;
    uint32_t catalog_bytes, workers, counters, icp_sites;
    const kpgo_symbol *symbols;
    uint32_t symbol_count, limit_bytes, interval_ms;
} kpgo_config;

bool kpgo_worker_enter(void);

static inline void kpgo_increment(kpgo_tls_state worker, uint32_t offset) {
    if (!worker.base) return;
    kpgo_word *slot = worker.base + offset;
    uint64_t old = atomic_load_explicit(slot, memory_order_relaxed);
#ifdef KPGO_CHECKED
    if (old == UINT64_MAX) {
        atomic_store_explicit(worker.flags, KPGO_OVERFLOW, memory_order_relaxed);
        return;
    }
#endif
    atomic_store_explicit(slot, old + 1, memory_order_relaxed);
}
#endif
