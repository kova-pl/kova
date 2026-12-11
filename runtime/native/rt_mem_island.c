#include "rt_mem_internal.h"

typedef struct foreign_borrow_owner {
    struct foreign_borrow_owner* next;
    uint64_t id;
    uint64_t generation;
    uint32_t count;
} foreign_borrow_owner_t;

typedef struct {
    KEEL_RT_ATOMIC(bool) locked;
    foreign_borrow_owner_t* owners;
} foreign_borrow_shard_t;

static foreign_borrow_shard_t foreign_borrow_shards[64];

static foreign_borrow_shard_t* foreign_borrow_lock(uint64_t id, uint64_t generation) {
    uint64_t hash = id * UINT64_C(0x9e3779b97f4a7c15) ^ generation;
    hash ^= hash >> 32;
    foreign_borrow_shard_t* shard = &foreign_borrow_shards[hash % 64];
#if !defined(__wasm__) || defined(__wasm_atomics__)
    while (keel_rt_atomic_exchange(&shard->locked, true, memory_order_acquire)) {
#if !defined(__wasm__)
        while (keel_rt_atomic_load(&shard->locked, memory_order_relaxed)) keel_wait_spin_pause();
#endif
    }
#endif
    return shard;
}

static void foreign_borrow_unlock(foreign_borrow_shard_t* shard) {
#if defined(__wasm__) && !defined(__wasm_atomics__)
    (void)shard;
#else
    keel_rt_atomic_store(&shard->locked, false, memory_order_release);
#endif
}

static foreign_borrow_owner_t** foreign_borrow_find(foreign_borrow_shard_t* shard,
                                                   uint64_t id, uint64_t generation) {
    foreign_borrow_owner_t** link = &shard->owners;
    while (*link && ((*link)->id != id || (*link)->generation != generation)) {
        link = &(*link)->next;
    }
    return link;
}

KEEL_WASM_ABI bool keel_foreign_borrow_acquire(uint64_t id, uint64_t generation, uint32_t limit) {
    if (!limit) return false;
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t* owner = *foreign_borrow_find(shard, id, generation);
    if (owner) {
        bool granted = owner->count < limit;
        if (granted) ++owner->count;
        foreign_borrow_unlock(shard);
        return granted;
    }
    foreign_borrow_unlock(shard);

    /* Allocate before taking the shard lock. Threaded targets recheck after locking. */
    foreign_borrow_owner_t* fresh = malloc(sizeof(*fresh));
    if (!fresh) return false;
#if !defined(__wasm__) || defined(__wasm_atomics__)
    shard = foreign_borrow_lock(id, generation);
    owner = *foreign_borrow_find(shard, id, generation);
    if (owner) {
        bool granted = owner->count < limit;
        if (granted) ++owner->count;
        foreign_borrow_unlock(shard);
        free(fresh);
        return granted;
    }
#endif
    *fresh = (foreign_borrow_owner_t){shard->owners, id, generation, 1};
    shard->owners = fresh;
    foreign_borrow_unlock(shard);
    return true;
}

KEEL_WASM_ABI void keel_foreign_borrow_release(uint64_t id, uint64_t generation) {
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t** link = foreign_borrow_find(shard, id, generation);
    foreign_borrow_owner_t* owner = *link;
    if (!owner) {
        keel_trap(KEEL_RT_TRAP_TEXT("no active foreign borrow for owner"));
    }
    if (--owner->count != 0) {
        foreign_borrow_unlock(shard);
        return;
    }
    *link = owner->next;
    foreign_borrow_unlock(shard);
    free(owner);
}

KEEL_WASM_ABI uint32_t keel_foreign_borrow_count(uint64_t id, uint64_t generation) {
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t* owner = *foreign_borrow_find(shard, id, generation);
    uint32_t count = owner ? owner->count : 0;
    foreign_borrow_unlock(shard);
    return count;
}
