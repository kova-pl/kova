#include "rt_mem_internal.h"

/* Kova owns both lists and uses only the low 32 bits as the atomic gate. */
static struct {
    union { uintptr_t align; KEEL_RT_ATOMIC(uint32_t) state; } gate;
    void* head;
    void* claims;
} foreign_shards[64];

KEEL_WASM_ABI void* keel_mem_foreign_shards(void) { return foreign_shards; }

KEEL_WASM_ABI void keel_mem_spin_pause(void) {
#if !defined(__wasm__)
    keel_wait_spin_pause();
#endif
}

/* The host allocator uses the CRT's aligned allocation pair. */
#if !defined(KEEL_WASM_MINIMAL)
#if defined(_WIN32)
#include <malloc.h>
#endif

static void* keel_aligned_alloc(size_t alignment, size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
#elif defined(__wasm__)
    return keel_wasm_aligned_alloc(alignment, size);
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

static bool is_pow2(size_t x) { return x > 0 && (x & (x - 1)) == 0; }

static void* sys_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    (void)ctx;
    if (layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t align = layout.align < sizeof(void*) ? sizeof(void*) : layout.align;
    if (layout.size > SIZE_MAX - (align - 1)) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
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
    if (ptr) {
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
#endif

#if !defined(__wasm__)
/* The registered value belongs to the exiting host thread or Windows fiber. */
static void drain_arena_cache(void);

#if defined(_WIN32)
static INIT_ONCE cache_once = INIT_ONCE_STATIC_INIT;
static DWORD cache_key;
static void CALLBACK exit_thread_cache(void* arg) {
    /* DeleteFiber can invoke this callback on behalf of a different fiber. */
    if (FlsGetValue(cache_key) == arg) FlsSetValue(cache_key, NULL);
    kova_mem_destroy_thread_cache(arg);
}
static BOOL CALLBACK create_cache_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    cache_key = FlsAlloc(exit_thread_cache);
    if (cache_key == FLS_OUT_OF_INDEXES) return FALSE;
    atexit(drain_arena_cache);
    return TRUE;
}
static bool init_cache_key(void) {
    return InitOnceExecuteOnce(&cache_once, create_cache_key, NULL, NULL) != 0;
}
/* FLS keeps the cleanup callback attached to the fiber that owns this cache. */
arena_cache_t* keel_mem_current_cache(void) {
    return init_cache_key() ? FlsGetValue(cache_key) : NULL;
}
static bool set_cache(arena_cache_t* cache) { return FlsSetValue(cache_key, cache) != 0; }
#else
static pthread_once_t cache_once = PTHREAD_ONCE_INIT;
static pthread_key_t cache_key;
static bool cache_key_ready;
static void exit_thread_cache(void* arg) { kova_mem_destroy_thread_cache(arg); }
static void create_cache_key(void) {
    cache_key_ready = pthread_key_create(&cache_key, exit_thread_cache) == 0;
    atexit(drain_arena_cache);
}
static bool init_cache_key(void) {
    return pthread_once(&cache_once, create_cache_key) == 0 && cache_key_ready;
}
arena_cache_t* keel_mem_current_cache(void) {
    return init_cache_key() ? pthread_getspecific(cache_key) : NULL;
}
static bool set_cache(arena_cache_t* cache) { return pthread_setspecific(cache_key, cache) == 0; }
#endif

static void drain_arena_cache(void) {
    arena_cache_t* cache = keel_mem_current_cache();
    if (cache && set_cache(NULL)) kova_mem_destroy_thread_cache(cache);
    keel_mem_lock_chunks();
    while (keel_mem_cached_arena_chunks.first) keel_mem_delete_first_chunk(&keel_mem_cached_arena_chunks);
    keel_mem_unlock_chunks();
}

bool keel_mem_cache_attach(arena_cache_t* cache) {
    return init_cache_key() && set_cache(cache);
}
#endif
