#ifndef KPGO_INTERNAL_H
#define KPGO_INTERNAL_H
#include "kova/runtime/kpgo.h"
#include <stddef.h>

enum { KPGO_INITIALIZING, KPGO_ACTIVE, KPGO_FINALIZING, KPGO_COMPLETE, KPGO_PARTIAL };
enum { KPGO_PATH = 4096, KPGO_MAX_BYTES = 512 << 20 };

// All offsets are byte offsets from the beginning of the file. Checksum
// covers [0,152) and [192,directory), including dictionary and padding.
typedef struct {
    char magic[4];
    uint16_t version;
    uint8_t endian, width;
    uint8_t build[32], compatibility[32], digest[32];
    uint32_t workers, counters, icp_sites, descriptors, catalog_bytes;
    uint32_t symbols, directory, stride, snapshots, bytes;
    uint64_t run_id, checksum;
    kpgo_word state, sequence, allocated, lost;
} kpgo_header;

typedef struct {
    kpgo_word owner, flags, revision;
    kpgo_word data[];
} kpgo_shard;

_Static_assert(sizeof(kpgo_header) == 192 && offsetof(kpgo_header, state) == 160, "KPR2 header");
_Static_assert(sizeof(kpgo_shard) == 24 && sizeof(kpgo_symbol) == 16, "KPR2 directory");
_Static_assert(sizeof(kpgo_icp_cache) == 80 && sizeof(kpgo_word) == 8, "KPR2 slots");

typedef struct {
    kpgo_header *header;
    intptr_t file;
    char path[KPGO_PATH], destination[KPGO_PATH];
    uint32_t bytes;
} kpgo_mapping;

static inline kpgo_shard *kpgo_at(kpgo_header *h, uint32_t id) {
    return (kpgo_shard *)((char *)h + h->directory + id * h->stride);
}

#define KPGO_FNV UINT64_C(14695981039346656037)
static inline uint64_t kpgo_hash(uint64_t hash, const void *data, size_t length) {
    const uint8_t *p = data;
    for (size_t i = 0; i < length; ++i) hash = (hash ^ p[i]) * UINT64_C(1099511628211);
    return hash;
}

int32_t kpgo_absolute_path(const char *name, char *out, int32_t capacity);
bool kpgo_map(kpgo_mapping *m, const char *output, uint64_t *id);
bool kpgo_sync(kpgo_mapping *m, bool final);
void kpgo_unmap(kpgo_mapping *m);
void kpgo_register_target(const void *address, uint32_t function);
void kpgo_require_catalog(const unsigned char *digest);
bool kpgo_open(kpgo_mapping *m, const kpgo_config *cfg);
bool kpgo_checkpoint(kpgo_mapping *m, bool final);
bool kpgo_timer_start(kpgo_mapping *m, uint32_t interval);
void kpgo_timer_stop(void);
void kpgo_detach(void);
void kpgo_lock(void);
void kpgo_unlock(void);
extern kpgo_mapping *kpgo_current;
extern int32_t kova_train_validate_v2(const void *, int64_t, int64_t, int64_t);
#endif
