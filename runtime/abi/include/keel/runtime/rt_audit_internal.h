#pragma once

#include <stdbool.h>
#include <stddef.h>

#if defined(__wasm__)
#include "keel/runtime/rt_wasm.h"
#else
#include <stdlib.h>
#endif

#if defined(KEEL_WASM_MINIMAL)
#define keel_rt_audit_allow_alloc() true
#define keel_rt_audit_resize(old_size, new_size) ((void)(old_size), (void)(new_size))
#define keel_rt_audit_change_handles(delta) ((void)(delta))
#define keel_rt_audit_malloc(size) malloc(size)
#define keel_rt_audit_calloc(size) calloc(1, (size))
#define keel_rt_audit_realloc(ptr, old_size, new_size) ((void)(old_size), realloc((ptr), (new_size)))
#define keel_rt_audit_free(ptr, size) ((void)(size), free(ptr))
#else
bool keel_rt_audit_allow_alloc(void);
void keel_rt_audit_resize(size_t old_size, size_t new_size);
void keel_rt_audit_change_handles(int delta);

static inline void* keel_rt_audit_malloc(size_t size) {
    if (!keel_rt_audit_allow_alloc()) return NULL;
    void* ptr = malloc(size);
    if (ptr) keel_rt_audit_resize(0, size);
    return ptr;
}

static inline void* keel_rt_audit_calloc(size_t size) {
    if (!keel_rt_audit_allow_alloc()) return NULL;
    void* ptr = calloc(1, size);
    if (ptr) keel_rt_audit_resize(0, size);
    return ptr;
}

/* Audited growth always requests a positive size. */
static inline void* keel_rt_audit_realloc(void* ptr, size_t old_size, size_t new_size) {
    if (!keel_rt_audit_allow_alloc()) return NULL;
    void* data = realloc(ptr, new_size);
    if (data) keel_rt_audit_resize(old_size, new_size);
    return data;
}

static inline void keel_rt_audit_free(void* ptr, size_t size) {
    if (!ptr) return;
    free(ptr);
    keel_rt_audit_resize(size, 0);
}
#endif
