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
    kpgo_word *flags, *revision, *overflow;
} kpgo_tls_state;

// Shard flag 1 is reserved for old KPR2 files without overflow bits.
enum { KPGO_OVERFLOW = 3, KPGO_LOSS = 2 };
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
    // Only an image with no instrumented archive members may opt out.
    bool application_only;
} kpgo_config;

// Start after domain bootstrap. Finish retires the caller. If other workers
// remain, publication is incomplete and the mapping stays pinned until exit.
// The registered shutdown hook applies the same rule.
bool kpgo_start(const kpgo_config *config);
bool kpgo_finish(void);
bool kpgo_worker_enter(void);
// Release only after the last use of every hoisted TLS copy.
void kpgo_worker_leave(void);
// May be called by a host signal handler. The timer owns all I/O.
void kpgo_request_checkpoint(void);

// One bit per data word, including the total at the start of each cache.
static inline void kpgo_poison(kpgo_tls_state t, uint32_t word) {
    kpgo_word *bits = t.overflow + word / 64;
    uint64_t mask = UINT64_C(1) << (word % 64);
    atomic_store_explicit(bits, atomic_load_explicit(bits, memory_order_relaxed) | mask,
                          memory_order_release);
    atomic_store_explicit(t.flags, KPGO_OVERFLOW, memory_order_release);
}

static inline void kpgo_increment(kpgo_tls_state worker, uint32_t offset) {
    if (!worker.base) return;
    kpgo_word *slot = worker.base + offset;
    uint64_t old = atomic_load_explicit(slot, memory_order_relaxed);
#ifdef KPGO_CHECKED
    if (old == UINT64_MAX) {
        kpgo_poison(worker, offset);
        return;
    }
#endif
    // An observed loop exit publishes the preceding entry increment.
    atomic_store_explicit(slot, old + 1, memory_order_release);
}

// Only compound updates need a revision. Readers retry if an update
// overlaps the copy. Every field is atomic, including rejected copies.
static inline uint64_t kpgo_begin(kpgo_tls_state t) {
    uint64_t rev = atomic_load_explicit(t.revision, memory_order_relaxed);
    atomic_store_explicit(t.revision, rev + 1, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    return rev;
}

static inline void kpgo_end(kpgo_tls_state t, uint64_t rev) {
    atomic_store_explicit(t.revision, rev + 2, memory_order_release);
}

void kpgo_icp_miss(kpgo_icp_cache *cache, uint64_t target);
static inline void kpgo_indirect(kpgo_tls_state t, uint32_t index, uint64_t target) {
    if (!t.base) return;
    kpgo_icp_cache *cache = t.icp_base + index;
    uint64_t total = atomic_load_explicit(&cache->total, memory_order_relaxed);
    if (total == UINT64_MAX) {
        kpgo_poison(t, (uint32_t)((kpgo_word *)t.icp_base - t.base) + 10 * index);
        return;
    }
    uint64_t rev = kpgo_begin(t);
    atomic_store_explicit(&cache->total, total + 1, memory_order_relaxed);
    if (target) {
        for (unsigned i = 0; i < 4; ++i) {
            kpgo_icp_entry *entry = cache->entries + i;
            if (atomic_load_explicit(&entry->target, memory_order_relaxed) == target) {
                uint64_t n = atomic_load_explicit(&entry->count, memory_order_relaxed);
                atomic_store_explicit(&entry->count, n + 1, memory_order_relaxed);
                kpgo_end(t, rev);
                return;
            }
        }
        kpgo_icp_miss(cache, target);
    }
    kpgo_end(t, rev);
}

void kpgo_alloc_size(kpgo_tls_state worker, uint32_t offset, uint64_t bytes);
#endif
