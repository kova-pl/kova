#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "rt_mem_internal.h"

#if !defined(__wasm__)
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#endif
#include "rt_alloc_alignment.h"

#if defined(_WIN32)
#if defined(MEMORY_ALLOCATION_ALIGNMENT)
#define KEEL_MEM_SYS_WIN_ALIGN ((size_t)MEMORY_ALLOCATION_ALIGNMENT)
#else
#define KEEL_MEM_SYS_WIN_ALIGN (sizeof(void*) * 2)
#endif
_Static_assert(KEEL_MEM_SYS_WIN_ALIGN >= sizeof(void*) * 2,
               "Windows CRT alignment must cover malloc provenance");
_Static_assert((KEEL_MEM_SYS_WIN_ALIGN & (KEEL_MEM_SYS_WIN_ALIGN - 1)) == 0,
               "Windows CRT alignment must be a power of two");
#define KEEL_MEM_SYS_ORDINARY_ALIGN \
    (KOVA_MALLOC_ALIGNMENT > KEEL_MEM_SYS_WIN_ALIGN \
         ? KOVA_MALLOC_ALIGNMENT : KEEL_MEM_SYS_WIN_ALIGN)
#else
#define KEEL_MEM_SYS_ORDINARY_ALIGN KOVA_MALLOC_ALIGNMENT
#endif
_Static_assert((KEEL_MEM_SYS_ORDINARY_ALIGN & (KEEL_MEM_SYS_ORDINARY_ALIGN - 1)) == 0,
               "ordinary alignment must be a power of two");

static bool keel_mem_sys_alignment_valid(size_t align) {
    return align != 0 && (align & (align - 1)) == 0;
}

#if !defined(_WIN32)
static bool keel_mem_sys_round_size(size_t align, size_t bytes, size_t* rounded) {
    if (bytes > SIZE_MAX - (align - 1)) return false;
    *rounded = (bytes + align - 1) & ~(align - 1);
    return true;
}
#endif

/* System-allocator PAL. Alignment selects an immutable allocation family.
 * Packaged in its own TU inside libkova_rt.a so linking
 * libkova_rt_alloc_mimalloc.a ahead of libkova_rt.a replaces all four
 * functions atomically on ELF, Mach-O, and COFF/MSVC without weak symbols. */
const char* keel_mem_sys_pal_name(void) {
    return "system";
}

void* keel_mem_sys_pal_alloc(size_t align, size_t bytes) {
    if (!keel_mem_sys_alignment_valid(align) || bytes == 0) return NULL;
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) return malloc(bytes);
#if defined(_WIN32)
    return _aligned_malloc(bytes, align);
#else
    size_t rounded = 0;
    if (!keel_mem_sys_round_size(align, bytes, &rounded)) return NULL;
    return aligned_alloc(align, rounded);
#endif
}

void keel_mem_sys_pal_free(void* ptr, size_t align) {
    if (!ptr || !keel_mem_sys_alignment_valid(align)) return;
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) {
        free(ptr);
        return;
    }
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

void* keel_mem_sys_pal_realloc(void* ptr, size_t old_bytes, size_t align, size_t new_bytes) {
#if defined(_WIN32)
    (void)old_bytes;
#endif
    if (!keel_mem_sys_alignment_valid(align)) return NULL;
    if (new_bytes == 0) {
        keel_mem_sys_pal_free(ptr, align);
        return NULL;
    }
    if (!ptr) return keel_mem_sys_pal_alloc(align, new_bytes);
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) return realloc(ptr, new_bytes);
#if defined(_WIN32)
    return _aligned_realloc(ptr, new_bytes, align);
#else
    void* replacement = keel_mem_sys_pal_alloc(align, new_bytes);
    if (!replacement) return NULL;
    size_t copy = old_bytes < new_bytes ? old_bytes : new_bytes;
    if (copy) memcpy(replacement, ptr, copy);
    free(ptr);
    return replacement;
#endif
}
#endif
