#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CHUNK_SIZE 65536ULL
#define KEEL_CHUNK_MASK (~(KEEL_CHUNK_SIZE - 1ULL))
#define KEEL_CHUNK_MAX_SLOTS 1024

typedef struct {
    uint64_t mgr_id;
    uint64_t generation;
    int64_t used_bytes;
    int64_t live_objects;
    int32_t active_borrows;
    bool destroyed;
    int8_t slot_borrows[KEEL_CHUNK_MAX_SLOTS];  // 0=unborrowed, >0=shared readers, -1=exclusive mut
} keel_chunk_hdr_t;

typedef struct {
    keel_chunk_hdr_t* chunk;
    uint64_t mgr_id;
    uint64_t generation;
    int64_t budget_bytes;
} keel_chunk_mgr_t;

typedef struct {
    void* ptr;
    uint64_t generation;
} keel_managed_ref_t;

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes);
void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr);
keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size);

// O(1) bitmask chunk header lookup from any managed object virtual address
keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr);
bool keel_chunk_validate(keel_managed_ref_t ref);

// Runtime RW borrow-count guard (RefCell-like)
bool keel_borrow_read_begin(const void* ptr);
void keel_borrow_read_end(const void* ptr);
bool keel_borrow_write_begin(const void* ptr);
void keel_borrow_write_end(const void* ptr);

#ifdef __cplusplus
}
#endif
