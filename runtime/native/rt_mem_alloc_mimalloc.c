#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "rt_mem_internal.h"

#if !defined(__wasm__)
#include <stddef.h>
#include <stdint.h>
#include "mimalloc.h"

/* mimalloc guarantees word-size alignment (8B on 64-bit) for all mi_malloc
 * size classes; smaller blocks (e.g. size 3) may be only 8B-aligned even
 * though MI_MAX_ALIGN_SIZE is 16. Route align > sizeof(void*) through
 * mi_malloc_aligned / mi_realloc_aligned so strict alignment always holds. */
#define KEEL_MEM_MI_ORDINARY_ALIGN sizeof(void*)

static bool keel_mem_mi_alignment_valid(size_t align) {
    return align != 0 && (align & (align - 1)) == 0;
}

/* Pluggable mimalloc PAL. Built into libkova_rt_alloc_mimalloc.a together with
 * third_party/mimalloc/src/static.c (compiled with MI_MALLOC_OVERRIDE unset
 * so libc malloc/free are never interposed). All four entry points live in one
 * TU so a program can never mix system malloc with mi_free or vice versa. */
const char* keel_mem_sys_pal_name(void) {
    return "mimalloc";
}

void* keel_mem_sys_pal_alloc(size_t align, size_t bytes) {
    if (!keel_mem_mi_alignment_valid(align) || bytes == 0) return NULL;
    if (align <= KEEL_MEM_MI_ORDINARY_ALIGN) return mi_malloc(bytes);
    return mi_malloc_aligned(bytes, align);
}

void keel_mem_sys_pal_free(void* ptr, size_t align) {
    if (!ptr || !keel_mem_mi_alignment_valid(align)) return;
    mi_free(ptr);
}

void* keel_mem_sys_pal_realloc(void* ptr, size_t old_bytes, size_t align, size_t new_bytes) {
    (void)old_bytes;
    if (!keel_mem_mi_alignment_valid(align)) return NULL;
    if (new_bytes == 0) {
        keel_mem_sys_pal_free(ptr, align);
        return NULL;
    }
    if (!ptr) return keel_mem_sys_pal_alloc(align, new_bytes);
    if (align <= KEEL_MEM_MI_ORDINARY_ALIGN) return mi_realloc(ptr, new_bytes);
    return mi_realloc_aligned(ptr, new_bytes, align);
}
#endif
