#include "keel/runtime/rt_mem.h"

#if defined(_MSC_VER)
#include <intrin.h>
#define CALLER_PC ((uintptr_t)_ReturnAddress())
#else
#define CALLER_PC ((uintptr_t)__builtin_extract_return_addr(__builtin_return_address(0)))
#endif

extern keel_managed_ref_t keel_mem_alloc_from(keel_chunk_mgr_t*, size_t, size_t, uint64_t);
extern void* keel_mem_alloc_aligned_from(keel_chunk_mgr_t*, size_t, size_t, uint64_t);

/* Keep the caller PC even when optimized Kova frames omit frame pointers. */
keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t bytes) {
    return keel_mem_alloc_from(mgr, bytes, 64, CALLER_PC);
}

void* keel_chunk_mgr_alloc_bytes(keel_chunk_mgr_t* mgr, size_t bytes) {
    return keel_mem_alloc_from(mgr, bytes, 16, CALLER_PC).ptr;
}

void* keel_chunk_mgr_alloc_aligned(keel_chunk_mgr_t* mgr, size_t bytes, size_t align) {
    return keel_mem_alloc_aligned_from(mgr, bytes, align, CALLER_PC);
}

#include "keel/runtime/rt_alloc.h"

extern void* keel_mem_sys_alloc(void*, keel_layout_t, keel_alloc_err_t*);
extern bool keel_mem_sys_resize(void*, void*, size_t, size_t, size_t);
extern void* keel_mem_sys_realloc(void*, void*, size_t, size_t, size_t, keel_alloc_err_t*);
extern void keel_mem_sys_free(void*, void*, size_t, size_t);

keel_allocator_t keel_system_allocator(void) {
    return (keel_allocator_t){NULL, keel_mem_sys_alloc, keel_mem_sys_resize, keel_mem_sys_realloc, keel_mem_sys_free};
}
