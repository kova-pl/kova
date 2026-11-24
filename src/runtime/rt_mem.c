#include "keel/runtime/rt_mem.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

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
    void* raw = aligned_alloc(KEEL_CHUNK_SIZE, KEEL_CHUNK_SIZE);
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
    free(mgr);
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
