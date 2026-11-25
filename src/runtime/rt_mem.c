#include "keel/runtime/rt_mem.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#endif

static void* keel_aligned_alloc(size_t alignment, size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
#else
    return aligned_alloc(alignment, size);
#endif
}

static void keel_aligned_free(void* ptr) {
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

static _Atomic uint64_t g_next_mgr_id = 1;

#define KEEL_POOL_CAP 64
static keel_chunk_hdr_t* g_chunk_pool[KEEL_POOL_CAP];
static size_t g_chunk_pool_len = 0;

static keel_chunk_hdr_t* acquire_aligned_chunk(void) {
    if (g_chunk_pool_len > 0) {
        keel_chunk_hdr_t* c = g_chunk_pool[--g_chunk_pool_len];
        uint64_t next_gen = c->generation + 1;
        memset(c, 0, sizeof(keel_chunk_hdr_t));
        c->generation = next_gen;
        return c;
    }
    void* raw = keel_aligned_alloc(KEEL_CHUNK_SIZE, KEEL_CHUNK_SIZE);
    if (!raw) return NULL;
    memset(raw, 0, sizeof(keel_chunk_hdr_t));
    keel_chunk_hdr_t* hdr = (keel_chunk_hdr_t*)raw;
    hdr->generation = 1;
    return hdr;
}

static size_t hdr_aligned_offset(void) {
    return (sizeof(keel_chunk_hdr_t) + 15ULL) & ~15ULL;
}

static size_t slot_index_of(const keel_chunk_hdr_t* hdr, const void* ptr) {
    uintptr_t off = (uintptr_t)ptr - (uintptr_t)hdr;
    return (off / 64ULL) % KEEL_CHUNK_MAX_SLOTS;
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    keel_chunk_mgr_t* mgr = (keel_chunk_mgr_t*)calloc(1, sizeof(keel_chunk_mgr_t));
    if (!mgr) return NULL;
    keel_chunk_hdr_t* c = acquire_aligned_chunk();
    if (!c) { free(mgr); return NULL; }
    uint64_t id = atomic_fetch_add(&g_next_mgr_id, 1);
    c->mgr_id = id;
    c->destroyed = false;
    c->used_bytes = (int64_t)hdr_aligned_offset();
    mgr->chunk = c;
    mgr->mgr_id = id;
    mgr->generation = c->generation;
    mgr->budget_bytes = budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE;
    return mgr;
}

void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) {
    if (!mgr || !mgr->chunk) return;
    keel_chunk_hdr_t* c = mgr->chunk;
    c->destroyed = true;
    c->generation += 1;  // Invalidate all existing pointers to this chunk without munmap!
    c->live_objects = 0;
    if (g_chunk_pool_len < KEEL_POOL_CAP) {
        g_chunk_pool[g_chunk_pool_len++] = c;
    }
    mgr->chunk = NULL;
    // Keep handle tombstone intact so post-destroy alloc deterministically traps
}

keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size) {
    keel_managed_ref_t empty = {NULL, 0};
    if (!mgr || !mgr->chunk || mgr->chunk->destroyed) return empty;
    size_t aligned = (size + 63ULL) & ~63ULL;
    if (aligned == 0) aligned = 64;
    if (mgr->chunk->used_bytes + (int64_t)aligned > mgr->budget_bytes ||
        mgr->chunk->used_bytes + (int64_t)aligned > (int64_t)KEEL_CHUNK_SIZE) {
        return empty;
    }
    void* ptr = (uint8_t*)mgr->chunk + mgr->chunk->used_bytes;
    mgr->chunk->used_bytes += (int64_t)aligned;
    mgr->chunk->live_objects += 1;
    keel_managed_ref_t ref = {ptr, mgr->generation};
    return ref;
}

keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr) {
    if (!ptr) return NULL;
    return (keel_chunk_hdr_t*)((uintptr_t)ptr & KEEL_CHUNK_MASK);
}

bool keel_chunk_validate(keel_managed_ref_t ref) {
    if (!ref.ptr) return false;
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ref.ptr);
    return !hdr->destroyed && hdr->generation == ref.generation;
}

bool keel_borrow_read_begin(const void* ptr) {
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ptr);
    if (!hdr || hdr->destroyed) return false;
    size_t idx = slot_index_of(hdr, ptr);
    if (hdr->slot_borrows[idx] < 0) return false;  // Exclusive write active -> conflict!
    hdr->slot_borrows[idx] += 1;
    hdr->active_borrows += 1;
    return true;
}

void keel_borrow_read_end(const void* ptr) {
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ptr);
    if (!hdr) return;
    size_t idx = slot_index_of(hdr, ptr);
    if (hdr->slot_borrows[idx] > 0) {
        hdr->slot_borrows[idx] -= 1;
        hdr->active_borrows -= 1;
    }
}

bool keel_borrow_write_begin(const void* ptr) {
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ptr);
    if (!hdr || hdr->destroyed) return false;
    size_t idx = slot_index_of(hdr, ptr);
    if (hdr->slot_borrows[idx] != 0) return false;  // Any active read or write -> conflict!
    hdr->slot_borrows[idx] = -1;
    hdr->active_borrows += 1;
    return true;
}

void keel_borrow_write_end(const void* ptr) {
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ptr);
    if (!hdr) return;
    size_t idx = slot_index_of(hdr, ptr);
    if (hdr->slot_borrows[idx] == -1) {
        hdr->slot_borrows[idx] = 0;
        hdr->active_borrows -= 1;
    }
}

#include "keel/runtime/rt_alloc.h"
#if !defined(_WIN32)
#include <sys/mman.h>
#endif

static bool is_pow2(size_t x) { return x > 0 && (x & (x - 1)) == 0; }

static void* sys_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    (void)ctx;
    if (layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t align = layout.align < sizeof(void*) ? sizeof(void*) : layout.align;
    size_t sz = (layout.size + align - 1) & ~(align - 1);
    void* p = keel_aligned_alloc(align, sz);
    if (!p) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    if (err) *err = KEEL_ALLOC_OK;
    return p;
}

static bool sys_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    (void)ctx; (void)align;
    // In-place shrink always succeeds without moving
    return ptr != NULL && new_size <= old_size;
}

static void* sys_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    if (new_size == 0) {
        keel_aligned_free(ptr);
        if (err) *err = KEEL_ALLOC_OK;
        return NULL;
    }
    void* np = sys_alloc_fn(ctx, (keel_layout_t){new_size, align}, err);
    if (!np) return NULL;
    if (ptr && old_size > 0) {
        size_t copy_n = old_size < new_size ? old_size : new_size;
        memcpy(np, ptr, copy_n);
        keel_aligned_free(ptr);
    }
    return np;
}

static void sys_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)size; (void)align;
    keel_aligned_free(ptr);
}

keel_allocator_t keel_system_allocator(void) {
    keel_allocator_t a = {NULL, sys_alloc_fn, sys_try_resize_fn, sys_realloc_fn, sys_free_fn};
    return a;
}

void keel_fixed_buf_alloc_init(keel_fixed_buf_alloc_t* fba, uint8_t* buf, size_t cap) {
    fba->buf = buf;
    fba->cap = cap;
    fba->offset = 0;
}

void keel_fixed_buf_alloc_reset(keel_fixed_buf_alloc_t* fba) { fba->offset = 0; }

static void* fba_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    keel_fixed_buf_alloc_t* fba = (keel_fixed_buf_alloc_t*)ctx;
    if (!fba || layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t aligned_off = (fba->offset + layout.align - 1) & ~(layout.align - 1);
    if (aligned_off + layout.size > fba->cap) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fba->buf + aligned_off;
    fba->offset = aligned_off + layout.size;
    if (err) *err = KEEL_ALLOC_OK;
    return p;
}

static bool fba_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    (void)ctx; (void)align;
    return ptr != NULL && new_size <= old_size;
}

static void* fba_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    void* np = fba_alloc_fn(ctx, (keel_layout_t){new_size, align}, err);
    if (!np) return NULL;
    if (ptr && old_size > 0) memcpy(np, ptr, old_size < new_size ? old_size : new_size);
    return np;
}

static void fba_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)ptr; (void)size; (void)align;
}

keel_allocator_t keel_fixed_buf_allocator(keel_fixed_buf_alloc_t* fba) {
    keel_allocator_t a = {fba, fba_alloc_fn, fba_try_resize_fn, fba_realloc_fn, fba_free_fn};
    return a;
}

void keel_fault_alloc_init(keel_fault_alloc_t* fa, keel_allocator_t inner, size_t fail_after_allocs, size_t max_bytes) {
    memset(fa, 0, sizeof(*fa));
    fa->inner = inner;
    fa->fail_after_allocs = fail_after_allocs;
    fa->max_bytes = max_bytes;
    fa->fail_enabled = true;
}

static void* fault_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (fa->fail_enabled &&
        (fa->alloc_count >= fa->fail_after_allocs ||
         (fa->max_bytes > 0 && fa->used_bytes + layout.size > fa->max_bytes))) {
        fa->injected_failures++;
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fa->inner.alloc(fa->inner.ctx, layout, err);
    if (p) {
        fa->alloc_count++;
        fa->used_bytes += layout.size;
    }
    return p;
}

static bool fault_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    return fa->inner.try_resize(fa->inner.ctx, ptr, old_size, align, new_size);
}

static void* fault_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (fa->fail_enabled &&
        (fa->alloc_count >= fa->fail_after_allocs ||
         (fa->max_bytes > 0 && fa->used_bytes + new_size > fa->max_bytes))) {
        fa->injected_failures++;
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fa->inner.realloc(fa->inner.ctx, ptr, old_size, align, new_size, err);
    if (p) {
        fa->alloc_count++;
        if (new_size > old_size) fa->used_bytes += (new_size - old_size);
    }
    return p;
}

static void fault_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (ptr && fa->used_bytes >= size) fa->used_bytes -= size;
    fa->inner.free(fa->inner.ctx, ptr, size, align);
}

keel_allocator_t keel_fault_allocator(keel_fault_alloc_t* fa) {
    keel_allocator_t a = {fa, fault_alloc_fn, fault_try_resize_fn, fault_realloc_fn, fault_free_fn};
    return a;
}

void keel_chunk_pool_init(keel_chunk_pool_t* pool) { memset(pool, 0, sizeof(*pool)); }

void* keel_chunk_pool_acquire_64k(keel_chunk_pool_t* pool) {
    if (pool->free_count > 0) {
        void* p = pool->free_chunks[--pool->free_count];
        pool->total_reused++;
        return p;
    }
    void* p = keel_aligned_alloc(KEEL_CHUNK_SIZE, KEEL_CHUNK_SIZE);
    if (p) pool->total_allocated++;
    return p;
}

void keel_chunk_pool_release_64k(keel_chunk_pool_t* pool, void* chunk, bool madv_free) {
    if (!chunk) return;
    if (keel_chunk_pool_is_frozen(pool, chunk)) return;  // Never reuse frozen I/O chunk!
    if (madv_free) {
#if !defined(_WIN32)
#ifdef MADV_FREE
        madvise(chunk, KEEL_CHUNK_SIZE, MADV_FREE);
#else
        madvise(chunk, KEEL_CHUNK_SIZE, MADV_DONTNEED);
#endif
#endif
    }
    if (pool->free_count < KEEL_CHUNK_POOL_CAP) {
        pool->free_chunks[pool->free_count++] = chunk;
    } else {
        keel_aligned_free(chunk);
    }
}

void keel_chunk_pool_freeze_64k(keel_chunk_pool_t* pool, void* chunk) {
    if (!chunk || keel_chunk_pool_is_frozen(pool, chunk)) return;
    if (pool->frozen_count < KEEL_CHUNK_POOL_CAP) {
        pool->frozen_chunks[pool->frozen_count++] = chunk;
        pool->total_frozen++;
    }
}

bool keel_chunk_pool_is_frozen(const keel_chunk_pool_t* pool, const void* chunk) {
    for (size_t i = 0; i < pool->frozen_count; ++i) {
        if (pool->frozen_chunks[i] == chunk) return true;
    }
    return false;
}

void keel_chunk_pool_destroy(keel_chunk_pool_t* pool) {
    for (size_t i = 0; i < pool->free_count; ++i) keel_aligned_free(pool->free_chunks[i]);
    pool->free_count = 0;
    // Frozen chunks are intentionally kept isolated until process exit
}
