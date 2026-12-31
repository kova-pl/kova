#include "kpgo_internal.h"

// Single writer, called inside an open revision. No allocation or lookup.
void kpgo_icp_miss(kpgo_icp_cache *cache, uint64_t target) {
    for (unsigned i = 0; i < 4; ++i) {
        kpgo_icp_entry *entry = cache->entries + i;
        if (!entry->count) {
            entry->target = target;
            entry->count = 1;
            return;
        }
    }
    for (unsigned i = 0; i < 4; ++i) {
        kpgo_icp_entry *entry = cache->entries + i;
        uint64_t n = entry->count - 1;
        entry->count = n;
        if (!n) entry->target = 0;
    }
    cache->evictions = cache->evictions + 1;
}

void kpgo_alloc_size(kpgo_tls_state t, uint32_t offset, uint64_t bytes) {
    if (!t.base) return;
    kpgo_word *p = t.base + offset;
    uint64_t rev = kpgo_begin(t);
    uint64_t sum = p[1];
    if (p[0] == UINT64_MAX || bytes > UINT64_MAX - sum) {
        p[0] = UINT64_MAX;
        *t.flags = KPGO_OVERFLOW;
    } else {
        unsigned bucket = 0;
        for (uint64_t n = bytes; n; n >>= 1) ++bucket;
        p[0] = p[0] + 1;
        p[1] = sum + bytes;
        if (p[2] < bytes) p[2] = bytes;
        p[3 + bucket] = p[3 + bucket] + 1;
    }
    kpgo_end(t, rev);
}
