#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#endif
#include "rt_mem_internal.h"

static bool is_pow2(size_t x) { return x > 0 && (x & (x - 1)) == 0; }

enum {
    LOCAL_GC_SMALL_MAX = 128,
    LOCAL_GC_SMALL_CLASSES = LOCAL_GC_SMALL_MAX / 8,
    LOCAL_GC_LARGE_CLASS = LOCAL_GC_SMALL_CLASSES + 8, /* 64 KiB, one slot */
    LOCAL_GC_CLASS_COUNT = LOCAL_GC_LARGE_CLASS + 1,
    LOCAL_GC_CLASS_MASK = 0x7f,
    LOCAL_GC_SENSITIVE = 0x80,
    LOCAL_GC_SITE_SHIFT = 8,
};

typedef struct {
    const keel_type_trace_info_t* trace;
    uint32_t size_class;
    uint32_t mark_epoch;
} local_gc_object_t;

#if UINTPTR_MAX == UINT64_MAX
_Static_assert(sizeof(local_gc_object_t) == 16, "local GC object header size");
#endif
_Static_assert(LOCAL_GC_LARGE_CLASS <= LOCAL_GC_CLASS_MASK, "local GC size classes must fit");

typedef struct local_gc_slot {
    /* Freelist link when free, intrusive mark stack link during collection. */
    struct local_gc_slot* next;
    local_gc_object_t object;
} local_gc_slot_t;

typedef struct local_gc_chunk {
    keel_chunk_hdr_t header;
    struct local_gc_chunk* next;
#if !defined(KEEL_WASM_LEAN_MEM)
    chunk_record_t* entry;
#endif
    uint32_t size_class;
    uint32_t stride;
    uint32_t first_payload;
    uint32_t slot_capacity;
    uint32_t slot_count;
    struct local_gc_chunk* hash_next;
} local_gc_chunk_t;

#if defined(KEEL_NATIVE_ARENA_OBS)
typedef struct {
    keel_cleanup_node_t cleanup;
    keel_local_gc_t* gc;
} local_gc_scope_t;
#endif

struct keel_local_gc {
    uint64_t mgr_id;
    uint64_t budget_bytes;
    local_gc_chunk_t* chunks;
    local_gc_chunk_t** chunk_buckets;
    size_t chunk_bucket_count;
    size_t chunk_count;
    local_gc_chunk_t* current[LOCAL_GC_CLASS_COUNT];
    local_gc_slot_t* free_slots[LOCAL_GC_CLASS_COUNT];
    uint64_t pinned_fiber;
    uint32_t pin_depth;
    uint32_t mark_epoch;
    void* root;
    keel_island_t** imports;
    size_t import_count;
    size_t import_capacity;
    keel_local_gc_stats_t stats;
#if defined(KEEL_NATIVE_ARENA_OBS)
    local_gc_scope_t* scope;
    bool collection_requested;
#endif
};

KEEL_WASM_ABI keel_local_gc_t* keel_local_gc_create(int64_t budget_bytes) {
    keel_local_gc_t* gc = calloc(1, sizeof(*gc));
    if (!gc) return NULL;
#if defined(KEEL_WASM_LEAN_MEM)
    /* GC and arena managers allocate IDs independently in separate packs. */
    static uint64_t next_id = UINT64_C(1) << 63;
    gc->mgr_id = next_id++;
#else
    gc->mgr_id = keel_mem_next_id();
#endif
    gc->budget_bytes = budget_bytes > 0 ? (uint64_t)budget_bytes : KEEL_CHUNK_SIZE;
    return gc;
}

static size_t local_gc_chunk_bucket(const void* base, size_t bucket_count) {
    uintptr_t index = (uintptr_t)base / KEEL_CHUNK_SIZE;
    return (index ^ (index >> 12)) & (bucket_count - 1);
}

static void local_gc_index_chunk(local_gc_chunk_t** buckets, size_t count, local_gc_chunk_t* chunk) {
    size_t bucket = local_gc_chunk_bucket(chunk, count);
    chunk->hash_next = buckets[bucket];
    buckets[bucket] = chunk;
}

static bool local_gc_reserve_chunk(keel_local_gc_t* gc) {
    if (gc->chunk_count < gc->chunk_bucket_count) return true;
    if (gc->chunk_bucket_count > SIZE_MAX / 2 / sizeof(*gc->chunk_buckets)) return false;
    size_t count = gc->chunk_bucket_count ? 2 * gc->chunk_bucket_count : 8;
    local_gc_chunk_t** buckets = calloc(count, sizeof(*buckets));
    if (!buckets) return false;
    for (local_gc_chunk_t* chunk = gc->chunks; chunk; chunk = chunk->next) {
        local_gc_index_chunk(buckets, count, chunk);
    }
    free(gc->chunk_buckets);
    gc->chunk_buckets = buckets;
    gc->chunk_bucket_count = count;
    return true;
}

static local_gc_slot_t* local_gc_slot_at(local_gc_chunk_t* chunk, uint32_t index) {
    size_t offset = chunk->first_payload + index * chunk->stride;
    return (local_gc_slot_t*)((unsigned char*)chunk + offset - sizeof(local_gc_slot_t));
}

static void local_gc_scrub_sensitive_payload(local_gc_slot_t* slot) {
    const keel_type_trace_info_t* trace = slot->object.trace;
    if (!trace || !(slot->object.size_class & LOCAL_GC_SENSITIVE)) return;
    size_t size = trace->size ? trace->size : 1;
    /* Keep the scrub observable even when the backing storage is released. */
    volatile unsigned char* bytes = (volatile unsigned char*)(slot + 1);
    for (size_t i = 0; i < size; ++i) bytes[i] = 0;
}

static void local_gc_return_chunk(keel_local_gc_t* gc, local_gc_chunk_t* chunk) {
    size_t bucket = local_gc_chunk_bucket(chunk, gc->chunk_bucket_count);
    local_gc_chunk_t** link = &gc->chunk_buckets[bucket];
    while (*link != chunk) link = &(*link)->hash_next;
    *link = chunk->hash_next;
    --gc->chunk_count;
#if defined(KEEL_WASM_LEAN_MEM)
    keel_wasm_release_pages(chunk, 1);
#else
    chunk->header.mgr_id = 0;
    keel_mem_lock_chunks();
    keel_mem_release_chunk(chunk->entry, false);
    keel_mem_unlock_chunks();
#endif
}

KEEL_WASM_ABI void keel_local_gc_destroy(keel_local_gc_t* gc) {
    if (!gc || !keel_mem_island_require_unpinned(gc->pin_depth)) return;
#if defined(KEEL_NATIVE_ARENA_OBS)
    /* A saved unwind mark can still name the scope's cleanup node. */
    if (gc->scope) gc->scope->gc = NULL;
#endif
    while (gc->chunks) {
        local_gc_chunk_t* chunk = gc->chunks;
        gc->chunks = chunk->next;
        for (uint32_t i = 0; i < chunk->slot_count; ++i) {
            local_gc_scrub_sensitive_payload(local_gc_slot_at(chunk, i));
        }
        local_gc_return_chunk(gc, chunk);
    }
#if defined(KEEL_WASM_LEAN_MEM)
    for (size_t i = 0; i < gc->import_count; ++i) keel_island_release_frozen(gc->imports[i]);
#else
    keel_island_t* pending = NULL;
    for (size_t i = 0; i < gc->import_count; ++i) keel_mem_island_drop_ref(gc->imports[i], &pending);
    keel_mem_island_reclaim(pending);
#endif
    free(gc->imports);
    free(gc->chunk_buckets);
    free(gc);
}

#if defined(KEEL_NATIVE_ARENA_OBS)
static void local_gc_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    local_gc_scope_t* scope = ctx;
    keel_local_gc_t* gc = scope->gc;
    if (gc) gc->scope = NULL;
    free(scope);
    keel_local_gc_destroy(gc);
}

keel_local_gc_t* keel_local_gc_create_scoped(int64_t budget_bytes) {
    keel_local_gc_t* gc = keel_local_gc_create(budget_bytes);
    if (!gc) return NULL;
    local_gc_scope_t* scope = malloc(sizeof(*scope));
    if (!scope) {
        keel_local_gc_destroy(gc);
        return NULL;
    }
    scope->gc = gc;
    gc->scope = scope;
    keel_cleanup_push(&scope->cleanup, KEEL_CLEANUP_KIND_USING, local_gc_cleanup, scope);
    return gc;
}

void keel_local_gc_unpin_mut_for_destroy(keel_local_gc_t* gc, uint64_t fiber_id) {
    if (gc) keel_mem_island_unpin_mut(&gc->pin_depth, &gc->pinned_fiber, fiber_id);
}

bool keel_local_gc_request_collect(keel_local_gc_t* gc) {
    if (!gc) return false;
    gc->collection_requested = true;
    return true;
}
#endif

KEEL_WASM_ABI void keel_local_gc_pin_mut(keel_local_gc_t* gc, uint64_t fiber_id) {
    if (gc) keel_mem_island_pin_mut(&gc->pin_depth, &gc->pinned_fiber, fiber_id);
}

KEEL_WASM_ABI void keel_local_gc_unpin_mut(keel_local_gc_t* gc, uint64_t fiber_id) {
    if (gc && keel_mem_island_unpin_mut(&gc->pin_depth, &gc->pinned_fiber, fiber_id)) {
        keel_local_gc_maybe_collect(gc);
    }
}

static local_gc_chunk_t* local_gc_add_chunk(keel_local_gc_t* gc, uint32_t size_class,
                                            size_t stride, size_t start, size_t capacity) {
    if (!local_gc_reserve_chunk(gc)) return NULL;
#if defined(KEEL_WASM_LEAN_MEM)
    local_gc_chunk_t* chunk = keel_wasm_acquire_pages(1);
    if (!chunk) return NULL;
#else
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_acquire_chunk(&keel_mem_global_chunks);
    if (entry) entry->kind = CHUNK_LOCAL_GC;
    keel_mem_unlock_chunks();
    if (!entry) return NULL;
    local_gc_chunk_t* chunk = entry->base;
#endif
    *chunk = (local_gc_chunk_t){
        .header = {.mgr_id = gc->mgr_id, .generation = gc->mgr_id},
        .next = gc->chunks,
#if !defined(KEEL_WASM_LEAN_MEM)
        .entry = entry,
#endif
        .size_class = size_class,
        .stride = (uint32_t)stride,
        .first_payload = (uint32_t)start,
        .slot_capacity = (uint32_t)capacity,
    };
    local_gc_index_chunk(gc->chunk_buckets, gc->chunk_bucket_count, chunk);
    ++gc->chunk_count;
    gc->chunks = chunk;
    gc->current[size_class] = chunk;
    return chunk;
}

KEEL_WASM_ABI void* keel_local_gc_alloc_at(keel_local_gc_t* gc, const keel_type_trace_info_t* trace,
                                          uint32_t site_id, bool sensitive) {
    if (!gc || !trace || !is_pow2(trace->align) || trace->align >= KEEL_CHUNK_SIZE ||
        trace->size >= KEEL_CHUNK_SIZE || (trace->ref_mut_count && !trace->ref_mut_offsets) ||
        site_id > KEEL_LOCAL_GC_SITE_MAX) return NULL;
    size_t size = trace->size ? trace->size : 1;
    if (size > gc->budget_bytes - gc->stats.live_bytes) return NULL;

    size_t align = trace->align < 8 ? 8 : trace->align;
    size_t needed = ALIGN_TO(sizeof(local_gc_slot_t) + size, align);
    size_t stride = needed;
    uint32_t size_class;
    if (needed <= LOCAL_GC_SMALL_MAX) {
        size_class = (uint32_t)(stride / 8 - 1);
    } else {
        stride = LOCAL_GC_SMALL_MAX;
        size_class = LOCAL_GC_SMALL_CLASSES - 1;
        do {
            stride *= 2;
            ++size_class;
        } while (stride < needed && size_class < LOCAL_GC_LARGE_CLASS);
    }

    local_gc_slot_t* slot = gc->free_slots[size_class];
    local_gc_chunk_t* chunk;
    if (slot) {
        gc->free_slots[size_class] = slot->next;
        chunk = (local_gc_chunk_t*)keel_chunk_from_ptr(slot);
    } else {
        chunk = gc->current[size_class];
        if (!chunk || chunk->slot_count == chunk->slot_capacity) {
            /* The low bit of a regular stride gives the alignment shared by
             * every payload in the class. The largest class uses one slot. */
            bool large = size_class == LOCAL_GC_LARGE_CLASS;
            size_t payload_align = large ? align : stride & (0 - stride);
            size_t start = ALIGN_TO(sizeof(local_gc_chunk_t) + sizeof(local_gc_slot_t), payload_align);
            if (start + size > KEEL_CHUNK_SIZE) return NULL;
            size_t capacity = large ? 1 : (KEEL_CHUNK_SIZE - start + sizeof(local_gc_slot_t)) / stride;
            chunk = local_gc_add_chunk(gc, size_class, stride, start, capacity);
            if (!chunk) return NULL;
        }
        slot = local_gc_slot_at(chunk, chunk->slot_count++);
    }
    uint32_t attribution = sensitive ? LOCAL_GC_SENSITIVE : site_id << LOCAL_GC_SITE_SHIFT;
    slot->object = (local_gc_object_t){.trace = trace, .size_class = size_class | attribution};
    void* payload = slot + 1;
    memset(payload, 0, size);
    ++chunk->header.live_objects;
    chunk->header.used_bytes += (int64_t)size;
    ++gc->stats.live_objects;
    gc->stats.live_bytes += size;
    return payload;
}

KEEL_WASM_ABI void* keel_local_gc_alloc(keel_local_gc_t* gc, const keel_type_trace_info_t* trace) {
    return keel_local_gc_alloc_at(gc, trace, 0, false);
}

static local_gc_slot_t* local_gc_find_slot(const keel_local_gc_t* gc, const void* ptr) {
    if (!gc->chunk_bucket_count) return NULL;
    const void* base = keel_chunk_from_ptr(ptr);
    size_t bucket = local_gc_chunk_bucket(base, gc->chunk_bucket_count);
    local_gc_chunk_t* chunk = gc->chunk_buckets[bucket];
    /* A traced address may mask to an unmapped page or foreign payload. */
    while (chunk && chunk != base) chunk = chunk->hash_next;
    if (!chunk || !chunk->size_class || !chunk->stride) return NULL;
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)base;
    if (offset < chunk->first_payload) return NULL;
    offset -= chunk->first_payload;
    if (offset % chunk->stride || offset / chunk->stride >= chunk->slot_count) return NULL;
    local_gc_slot_t* slot = local_gc_slot_at(chunk, (uint32_t)(offset / chunk->stride));
    return slot->object.trace && (slot->object.size_class & LOCAL_GC_CLASS_MASK) == chunk->size_class
        ? slot : NULL;
}

KEEL_WASM_ABI void keel_local_gc_set_root(keel_local_gc_t* gc, void* root, const keel_type_trace_info_t* root_trace) {
    if (!gc) return;
    bool valid = !root && !root_trace;
    if (root && root_trace) {
        local_gc_slot_t* slot = local_gc_find_slot(gc, root);
        valid = slot && slot->object.trace == root_trace;
    }
    if (!valid) {
        keel_trap(KEEL_RT_TRAP_TEXT("local GC root must be a live object with its exact trace descriptor"));
        return;
    }
    gc->root = root;
}

KEEL_WASM_ABI void* keel_local_gc_get_root(const keel_local_gc_t* gc) { return gc ? gc->root : NULL; }
KEEL_WASM_ABI uint64_t keel_local_gc_mgr_id(const keel_local_gc_t* gc) { return gc ? gc->mgr_id : 0; }

KEEL_WASM_ABI const void* keel_local_gc_import_frozen(keel_local_gc_t* gc, keel_island_t* src) {
    if (!gc) return NULL;
    return keel_mem_island_import_frozen(&gc->imports, &gc->import_count, &gc->import_capacity, src);
}

static void local_gc_push(local_gc_slot_t** work, local_gc_slot_t* slot, uint32_t epoch) {
    slot->object.mark_epoch = epoch;
    slot->next = *work;
    *work = slot;
}

static bool local_gc_read_edge(const local_gc_slot_t* slot, uint32_t i, void** child) {
    const keel_type_trace_info_t* trace = slot->object.trace;
    uint32_t offset = trace->ref_mut_offsets[i];
    if (offset > trace->size || trace->size - offset < sizeof(*child)) return false;
    memcpy(child, (const unsigned char*)(slot + 1) + offset, sizeof(*child));
    return true;
}

static bool local_gc_mark(keel_local_gc_t* gc, uint32_t epoch) {
    if (!gc->root) return true;
    local_gc_slot_t* work = NULL;
    local_gc_push(&work, (local_gc_slot_t*)gc->root - 1, epoch);
    while (work) {
        local_gc_slot_t* slot = work;
        work = slot->next;
        for (uint32_t i = 0; i < slot->object.trace->ref_mut_count; ++i) {
            void* child;
            if (!local_gc_read_edge(slot, i, &child)) {
                keel_trap(KEEL_RT_TRAP_TEXT("local GC trace offset exceeds object size"));
                return false;
            }
            if (!child) continue;
            local_gc_slot_t* next = local_gc_find_slot(gc, child);
            if (next && next->object.mark_epoch != epoch) local_gc_push(&work, next, epoch);
        }
    }
    return true;
}

static void local_gc_sweep(keel_local_gc_t* gc, uint32_t epoch) {
    memset(gc->free_slots, 0, sizeof(gc->free_slots));
#if !defined(KEEL_WASM_LEAN_MEM)
    bool poison = keel_mem_sanitize_enabled();
#endif
    for (local_gc_chunk_t** link = &gc->chunks; *link;) {
        local_gc_chunk_t* chunk = *link;
        uint32_t size_class = chunk->size_class;
        local_gc_slot_t* free_slots = gc->free_slots[size_class];
        for (uint32_t i = 0; i < chunk->slot_count; ++i) {
            local_gc_slot_t* slot = local_gc_slot_at(chunk, i);
            const keel_type_trace_info_t* trace = slot->object.trace;
            if (trace) {
                if (slot->object.mark_epoch == epoch) continue;
                size_t size = trace->size ? trace->size : 1;
                local_gc_scrub_sensitive_payload(slot);
#if !defined(KEEL_WASM_LEAN_MEM)
                if (poison) memset(slot + 1, KEEL_MEM_POISON_BYTE, size);
#endif
                slot->object.trace = NULL;
                --chunk->header.live_objects;
                chunk->header.used_bytes -= (int64_t)size;
                --gc->stats.live_objects;
                gc->stats.live_bytes -= size;
                ++gc->stats.total_reclaimed_objects;
                gc->stats.total_reclaimed_bytes += size;
            }
            slot->next = free_slots;
            free_slots = slot;
        }
        if (chunk->header.live_objects) {
            gc->free_slots[size_class] = free_slots;
            link = &chunk->next;
        } else {
            *link = chunk->next;
            if (gc->current[size_class] == chunk) gc->current[size_class] = NULL;
            local_gc_return_chunk(gc, chunk);
            ++gc->stats.empty_chunks_returned;
        }
    }
}

static uint32_t local_gc_next_epoch(keel_local_gc_t* gc) {
    if (++gc->mark_epoch == 0) {
        /* Clear old marks before reusing the first nonzero epoch. */
        for (local_gc_chunk_t* chunk = gc->chunks; chunk; chunk = chunk->next) {
            for (uint32_t i = 0; i < chunk->slot_count; ++i) {
                local_gc_slot_at(chunk, i)->object.mark_epoch = 0;
            }
        }
        gc->mark_epoch = 1;
    }
    return gc->mark_epoch;
}

KEEL_WASM_ABI void keel_local_gc_collect(keel_local_gc_t* gc) {
    if (!gc || !keel_mem_island_require_unpinned(gc->pin_depth)) return;
    uint32_t epoch = local_gc_next_epoch(gc);
    if (!local_gc_mark(gc, epoch)) return;
#if !defined(KEEL_WASM_MINIMAL)
    const uint64_t previously_reclaimed = gc->stats.total_reclaimed_objects;
#endif
    local_gc_sweep(gc, epoch);
    ++gc->stats.total_collections;
#if defined(KEEL_NATIVE_ARENA_OBS)
    gc->collection_requested = false;
#endif
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_local_gc_collections, 1);
    keel_perf_count(KEEL_PERF_local_gc_reclaimed_objects,
                    gc->stats.total_reclaimed_objects - previously_reclaimed);
#endif
}

KEEL_WASM_ABI void keel_local_gc_maybe_collect(keel_local_gc_t* gc) {
    if (!gc || gc->pin_depth) return;
    bool due = gc->stats.live_bytes > gc->budget_bytes - gc->budget_bytes / 4;
#if defined(KEEL_NATIVE_ARENA_OBS)
    due |= gc->collection_requested;
#endif
    if (due) keel_local_gc_collect(gc);
}

#if defined(KEEL_NATIVE_ARENA_OBS)
typedef struct {
    local_gc_slot_t* slot;
    uint32_t next_edge;
} local_gc_path_frame_t;

static void local_gc_record_path(keel_obs_gc_retention_t* out, const local_gc_path_frame_t* path,
                                 size_t depth) {
    out->truncated = depth > KEEL_MEM_GC_ROOT_DEPTH;
    out->depth = out->truncated ? KEEL_MEM_GC_ROOT_DEPTH : (uint8_t)depth;
    for (uint32_t i = 0; i < out->depth; ++i) {
        uint32_t packed = path[depth - i - 1].slot->object.size_class;
        out->site_ids[i] = packed >> LOCAL_GC_SITE_SHIFT;
        if (packed & LOCAL_GC_SENSITIVE) out->redacted_mask |= (uint8_t)(1u << i);
    }
}

keel_obs_status_t keel_obs_gc_retention(keel_local_gc_t* gc, uint32_t site_id,
                                       keel_obs_gc_retention_t* out) {
    if (!out) return KEEL_OBS_BAD_REQUEST;
    *out = (keel_obs_gc_retention_t){0};
    if (!gc || !site_id || site_id > KEEL_LOCAL_GC_SITE_MAX) return KEEL_OBS_BAD_REQUEST;
    if (gc->pin_depth) return KEEL_OBS_PARTIAL;
    if (!gc->root) return KEEL_OBS_OK;

    uint32_t epoch = local_gc_next_epoch(gc);
    local_gc_path_frame_t short_path[KEEL_MEM_GC_ROOT_DEPTH];
    local_gc_path_frame_t* path = short_path;
    size_t capacity = KEEL_MEM_GC_ROOT_DEPTH;
    size_t depth = 0;
    local_gc_slot_t* next = (local_gc_slot_t*)gc->root - 1;
    keel_obs_gc_retention_t result = {0};
    keel_obs_status_t status = KEEL_OBS_OK;

    /* Keep the current DFS ancestry. The collection's intrusive links stay
     * available to the collector, including the links of free slots. */
    while (next || depth) {
        if (next) {
            if (depth == capacity) {
                if (capacity > SIZE_MAX / 2 / sizeof(*path)) {
                    status = KEEL_OBS_UNAVAILABLE;
                    break;
                }
                size_t bytes = 2 * capacity * sizeof(*path);
                bool on_stack = path == short_path;
                local_gc_path_frame_t* larger = realloc(on_stack ? NULL : path, bytes);
                if (!larger) {
                    status = KEEL_OBS_UNAVAILABLE;
                    break;
                }
                if (on_stack) memcpy(larger, short_path, sizeof(short_path));
                path = larger;
                capacity *= 2;
            }
            next->object.mark_epoch = epoch;
            path[depth++] = (local_gc_path_frame_t){.slot = next};
            if ((next->object.size_class >> LOCAL_GC_SITE_SHIFT) == site_id) {
                uint32_t size = next->object.trace->size;
                ++result.reachable_objects;
                result.reachable_bytes += size ? size : 1;
                if (!result.depth) local_gc_record_path(&result, path, depth);
            }
            next = NULL;
        }

        local_gc_path_frame_t* frame = &path[depth - 1];
        if (frame->next_edge == frame->slot->object.trace->ref_mut_count) {
            --depth;
            continue;
        }
        void* child;
        if (!local_gc_read_edge(frame->slot, frame->next_edge++, &child)) {
            status = KEEL_OBS_UNAVAILABLE;
            break;
        }
        if (child) {
            local_gc_slot_t* slot = local_gc_find_slot(gc, child);
            if (slot && slot->object.mark_epoch != epoch) next = slot;
        }
    }
    if (path != short_path) free(path);
    if (status == KEEL_OBS_OK) *out = result;
    return status;
}
#endif

KEEL_WASM_ABI keel_local_gc_stats_t keel_local_gc_stats(const keel_local_gc_t* gc) {
    return gc ? gc->stats : (keel_local_gc_stats_t){0};
}

KEEL_WASM_ABI uint64_t keel_local_gc_used_bytes(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).live_bytes;
}

KEEL_WASM_ABI uint64_t keel_local_gc_live_objects(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).live_objects;
}

KEEL_WASM_ABI uint64_t keel_local_gc_reclaimed_objects(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).total_reclaimed_objects;
}
