#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if !defined(__wasm__) || defined(__wasm_atomics__)
#ifdef __cplusplus
#include <atomic>
#else
#include <stdatomic.h>
#endif
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CHUNK_SIZE 65536ULL
#define KEEL_CHUNK_MASK (~(KEEL_CHUNK_SIZE - 1ULL))
enum { KEEL_CHUNK_FROZEN = 1, KEEL_MEM_POISON_BYTE = 0xdd };

/* Allocate a nonzero process-wide identity for a resource or claim. */
uint64_t keel_resource_next_incarnation(void);

/* One-shot ownership claim for a foreign buffer. A zero result indicates
 * allocation failure. Taking the claim transfers the release obligation. */
uint64_t kova_external_buffer_claim(void);
bool kova_external_buffer_take_claim(uint64_t claim);

/* Live foreign registrations keyed by runtime owner and generation. */
bool keel_foreign_borrow_acquire(uint64_t owner_id, uint64_t owner_gen, uint32_t limit);
void keel_foreign_borrow_release(uint64_t owner_id, uint64_t owner_gen);
uint32_t keel_foreign_borrow_count(uint64_t owner_id, uint64_t owner_gen);

typedef struct keel_chunk_mgr keel_chunk_mgr_t;
typedef struct keel_chunk_hdr {
    uint64_t mgr_id;
    uint64_t generation;
    int64_t used_bytes;
    int64_t live_objects;
#if !defined(KEEL_WASM_MINIMAL) || defined(__wasm_atomics__)
    int32_t active_borrows;
    bool destroyed;
#endif
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
    uint16_t arena_first_offset;  // physical start of arena payload
#endif
    const uint32_t* island_flags;  // modal flags are shared across all chunks
#if defined(KEEL_WASM_MINIMAL) && !defined(__wasm_atomics__)
    struct keel_chunk_hdr* next;
    size_t pages;
    keel_chunk_mgr_t* origin;
#endif
} keel_chunk_hdr_t;

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
/* Native arena growth provenance, stored in the chunk's header padding. */
typedef struct {
    uint64_t origin_mgr_id;
    uint32_t pc_stack_id;
    uint16_t start_offset;
    uint16_t reserved;
} keel_chunk_birth_t;
#endif

struct keel_chunk_mgr {
    keel_chunk_hdr_t* chunk;
    uint64_t mgr_id;
    uint64_t generation;
    int64_t budget_bytes;
};

/* Legacy allocator token. Ordinary language refs are bare pointers. */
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

#if !defined(__wasm__)
/* Host compiler diagnostics. Call only for an explicitly enabled trace. */
void keel_stage_mem_trace(const char* phase);
#endif

/* Pin the chunk containing ptr for an external I/O operation. The caller
 * keeps mgr live during admission and owns the submitted buffer range.
 * Every successful pin must be matched by an unpin after final completion.
 * Unpin can use the original handle after destroy or dispose. */
bool kova_arena_dma_pin(keel_chunk_mgr_t* mgr, const void* ptr);
bool kova_arena_dma_unpin(keel_chunk_mgr_t* mgr, const void* ptr);

typedef struct { uint64_t operation; } kova_arena_dma_completion_t;
/* OS adapter boundary. The adapter must have observed external access end
 * for this operation, including failed submissions with no kernel owner. */
kova_arena_dma_completion_t kova_arena_dma_final_completion(uint64_t operation);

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

/* Debug mode overwrites retired storage before it can be reused. */
void keel_mem_set_sanitize(bool enabled);
uint32_t keel_chunk_flags(const keel_chunk_hdr_t* chunk);

typedef enum {
    KEEL_ISLAND_LOCAL_MUT,
    KEEL_ISLAND_FROZEN_RO,
} keel_island_mode_t;

typedef struct keel_island {
#if defined(__wasm__) && !defined(__wasm_atomics__)
    uint32_t mode;
#elif defined(__cplusplus)
    std::atomic<uint32_t> mode;
#else
    _Atomic uint32_t mode;
#endif
    uint64_t mgr_id;
    keel_chunk_mgr_t* chunk_mgr;
    uint64_t pinned_fiber;
    uint32_t pin_depth;
#if defined(__wasm__) && !defined(__wasm_atomics__)
    uint64_t island_refs;
#elif defined(__cplusplus)
    std::atomic<uint64_t> island_refs;
#else
    _Atomic uint64_t island_refs;
#endif
    struct keel_island** imports;
    size_t import_count;
    size_t import_capacity;
    void* root;
    struct keel_island* release_next;
} keel_island_t;

/* LocalMut operations require exclusive ownership and may follow a logical
 * fiber across threads. Publication of a frozen handle uses normal external
 * synchronization. Retain and release may run concurrently on owned handles. */
keel_island_t* keel_island_create(int64_t budget_bytes);
/* Tests the first aligned allocation against a fresh island's budget. */
bool keel_island_root_fits_budget(int64_t budget_bytes, size_t size, size_t alignment);
void keel_island_pin_mut(keel_island_t* island, uint64_t fiber_id);
void keel_island_unpin_mut(keel_island_t* island, uint64_t fiber_id);
void keel_island_set_root(keel_island_t* island, void* root);
void* keel_island_get_root(const keel_island_t* island);
bool keel_island_is_pinned(const keel_island_t* island);
bool keel_island_is_frozen(const keel_island_t* island);
uint64_t keel_island_mgr_id(const keel_island_t* island);
keel_chunk_mgr_t* keel_island_get_manager(const keel_island_t* island);
keel_island_t* keel_island_freeze(keel_island_t* island);
/* Claims the sole frozen reference. On failure the caller still owns it. */
bool keel_island_try_thaw(keel_island_t* island);
/* Both return the root of the input island. Adopt consumes child on success. */
const void* keel_island_import_frozen(keel_island_t* dst_mut, keel_island_t* src_frozen);
void* keel_island_adopt(keel_island_t* parent_mut, keel_island_t* child_mut);
keel_island_t* keel_island_retain_frozen(keel_island_t* island);
void keel_island_release_frozen(keel_island_t* island);
void keel_island_destroy(keel_island_t* island);

/* Static descriptors and their offset arrays must outlive every allocation
 * that uses them. Only ref mut fields belong in ref_mut_offsets. */
typedef struct {
    const char* type_name;
    uint32_t size;
    uint32_t align;
    uint32_t ref_mut_count;
    const uint32_t* ref_mut_offsets;
    uint32_t ref_frozen_count;
} keel_type_trace_info_t;

typedef struct keel_local_gc keel_local_gc_t;
typedef struct {
    uint64_t live_objects;
    uint64_t live_bytes;
    uint64_t total_collections;
    uint64_t total_reclaimed_objects;
    uint64_t total_reclaimed_bytes;
    uint64_t empty_chunks_returned;
} keel_local_gc_stats_t;

/* LocalMut ownership follows the logical fiber. At quiescence, root is the
 * sole entry into the graph. Traced pointers name object bases in live islands.
 * Collect and destroy require an unpinned manager. The last unpin collects
 * when live bytes exceed the budget's three-quarter threshold (rounded up). */
keel_local_gc_t* keel_local_gc_create(int64_t budget_bytes);
void keel_local_gc_destroy(keel_local_gc_t* gc);
void keel_local_gc_pin_mut(keel_local_gc_t* gc, uint64_t fiber_id);
void keel_local_gc_unpin_mut(keel_local_gc_t* gc, uint64_t fiber_id);
/* The budget counts payload bytes (at least one per object). A nonpositive
 * budget defaults to 64 KiB. Allocations are zeroed and must fit one chunk.
 * Returns NULL on an invalid layout, exhausted budget or allocation failure. */
void* keel_local_gc_alloc(keel_local_gc_t* gc, const keel_type_trace_info_t* trace);
/* A zero site ID is unattributed. Sensitive allocations discard the supplied
 * site ID. Other IDs must fit in 24 bits. */
#define KEEL_LOCAL_GC_SITE_MAX UINT32_C(0xffffff)
void* keel_local_gc_alloc_at(keel_local_gc_t* gc, const keel_type_trace_info_t* trace,
                             uint32_t site_id, bool sensitive);
/* A non-null root must be a live allocation with this exact descriptor.
 * Pass NULL for both arguments of the root pair to clear it. */
void keel_local_gc_set_root(keel_local_gc_t* gc, void* root, const keel_type_trace_info_t* root_trace);
void* keel_local_gc_get_root(const keel_local_gc_t* gc);
uint64_t keel_local_gc_mgr_id(const keel_local_gc_t* gc);
const void* keel_local_gc_import_frozen(keel_local_gc_t* gc, keel_island_t* src_frozen);
void keel_local_gc_collect(keel_local_gc_t* gc);
void keel_local_gc_maybe_collect(keel_local_gc_t* gc);
keel_local_gc_stats_t keel_local_gc_stats(const keel_local_gc_t* gc);
/* Scalar ABI for std.mem. */
uint64_t keel_local_gc_used_bytes(const keel_local_gc_t* gc);
uint64_t keel_local_gc_live_objects(const keel_local_gc_t* gc);
uint64_t keel_local_gc_reclaimed_objects(const keel_local_gc_t* gc);

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
/* Register destruction on the current execution's cleanup chain. Register
 * resource releases and unpins above it. Explicit destruction releases the GC
 * immediately. Its cleanup node remains a valid mark until unwound. */
keel_local_gc_t* keel_local_gc_create_scoped(int64_t budget_bytes);
/* Use in cleanup when the GC will be destroyed before it can be used again.
 * Releases a mutable pin without running collection. */
void keel_local_gc_unpin_mut_for_destroy(keel_local_gc_t* gc, uint64_t fiber_id);
/* Coalesces requests until an unpinned maybe_collect or the final unpin. */
bool keel_local_gc_request_collect(keel_local_gc_t* gc);
#endif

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
