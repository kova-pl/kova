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

typedef struct {
    int64_t used_bytes;
    int64_t live_objects;
    int32_t active_borrows;
} keel_chunk_mgr_stats_t;

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes);
/* Destroy can race with other manager operations. Existing borrows keep their
 * storage alive. Callers must stop using unborrowed allocations before destroy. */
void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr);
/* Dispose the legacy handle once callers stop using it. Destroy alone keeps
 * the handle available for post-destroy checks. Ref validation and borrow
 * operations can still overlap disposal. */
void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr);
keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr);
keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size);

/* Drop idle cached 64 KiB chunks owned by this thread and the global pool.
 * Live arenas and checked-out chunks are untouched. */
void keel_chunk_pool_reclaim_idle(void);
size_t keel_chunk_pool_cached_count(void);

/* O(1) address calculation. Dereferencing the header requires a live chunk
 * and external synchronization with operations that change its fields. */
keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr);
bool keel_chunk_validate(keel_managed_ref_t ref);

// Runtime RW borrow-count guard (RefCell-like)
bool keel_borrow_read_begin(const void* ptr);
void keel_borrow_read_end(const void* ptr);
bool keel_borrow_write_begin(const void* ptr);
void keel_borrow_write_end(const void* ptr);
/* Validate the generation and acquire the borrow together. End a successful
 * borrow with keel_borrow_{read,write}_end(ref.ptr). */
bool keel_borrow_read_begin_ref(keel_managed_ref_t ref);
bool keel_borrow_write_begin_ref(keel_managed_ref_t ref);

typedef struct keel_pool_mgr keel_pool_mgr_t;
typedef struct {
    size_t slab_count;
    size_t capacity;
    size_t live_objects;
    size_t active_borrows;
    uint64_t total_reused;
} keel_pool_mgr_stats_t;

/* Fixed-size object slots are 64-byte aligned. Keep the generation with every
 * raw pointer so a stale reference cannot free or validate a recycled slot. */
keel_pool_mgr_t* keel_pool_mgr_create(size_t object_size);
keel_managed_ref_t keel_pool_mgr_alloc_raw(keel_pool_mgr_t* mgr);
bool keel_pool_mgr_free_raw(keel_pool_mgr_t* mgr, keel_managed_ref_t ref);
bool keel_pool_mgr_validate(const keel_pool_mgr_t* mgr, keel_managed_ref_t ref);
keel_pool_mgr_stats_t keel_pool_mgr_stats(const keel_pool_mgr_t* mgr);
/* Serialize destruction with callers of the handle. Returns false while a
 * slot is borrowed, leaving the pool intact for a subsequent attempt. */
bool keel_pool_mgr_destroy(keel_pool_mgr_t* mgr);

/* Compiler ABI for scoped memory. Pair pushes and pops on the same execution. */
void* keel_mem_current(void);
void keel_mem_push(void* mgr);
void keel_mem_pop(void);
bool keel_mem_has_scoped_arena(void);
/* Runtime helpers for byte buffers. Capture the scope at construction so
 * later growth uses the same arena. Byte allocations have 16-byte alignment
 * and may be validated by generation, but do not have distinct borrow slots. */
keel_chunk_mgr_t* keel_mem_scoped_arena(void);
void* keel_chunk_mgr_alloc_bytes(keel_chunk_mgr_t* mgr, size_t size);
/* Allocate len bytes plus room for a terminator. Outside a scope the caller
 * owns the heap allocation. Inside a scope the arena owns it. */
char* keel_rt_alloc_cstr(size_t len);

#ifdef __cplusplus
}
#endif
