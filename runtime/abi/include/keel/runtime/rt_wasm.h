#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if defined(__wasm__) && defined(KEEL_RT_WASM_INTERNAL)
#include "keel/runtime/rt_mem.h"
#endif

#if defined(KEEL_WASM_LAYERED)
#define KEEL_WASM_ABI __attribute__((visibility("default")))
#else
#define KEEL_WASM_ABI
#endif

/* Reserve unconditional Wasm exports for required host ABI entries such as cabi_realloc. */
#if defined(__wasm__) && (!defined(KEEL_WASM_BRIDGE_EXPORTS) || KEEL_WASM_BRIDGE_EXPORTS)
#define KEEL_WASM_HOST_EXPORT(name) __attribute__((export_name(#name)))
#else
#define KEEL_WASM_HOST_EXPORT(name)
#endif

/* For internal checks only. User-provided trap messages bypass this helper. */
#if defined(KEEL_WASM_MINIMAL)
#define KEEL_RT_TRAP_TEXT(message) ""
#else
#define KEEL_RT_TRAP_TEXT(message) (message)
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* Drive the bridge from one host event-loop thread. Register a frame at
 * the suspension boundary, after installing its cleanup and backtrace nodes.
 * Those nodes must live in suspended storage until the frame resumes.
 * A successful registration returns a one-shot ID. Returns 0 for a null
 * callback or when all 256 waker slots are in use. */
uint32_t kova_wasm_register_waker(void* async_frame, void (*resume_fn)(void*));
/* Enqueue a live ID once. Duplicate, invalid, and consumed IDs are ignored. */
void kova_wasm_wake(uint32_t waker_id);
/* Resume the frames ready at entry, in wake order. Wakes from a callback
 * are queued for the next step. A recursive step returns 0. A runtime trap
 * aborts the current step, leaving unconsumed wakers queued for the next. */
uint32_t kova_wasm_step(void);

/* Returns NULL on exhaustion. Release storage through the same module. */
void* kova_wasm_alloc_bytes(size_t len);
void kova_wasm_free_bytes(void* ptr);

#if defined(__wasm__)
uint32_t keel_wasm_ready_count(void);

/* A trapped module exposes the last runtime trap's kind and NUL-terminated
 * message. Returns -1 and NULL before the first trap. */
int32_t kova_wasm_last_trap_kind(void);
const char* kova_wasm_last_trap_message(void);
#endif

#if defined(__wasm__) && defined(KEEL_RT_WASM_INTERNAL)
/* Internal freestanding runtime dependencies. LLVM also emits calls to the
 * memory routines for aggregate copies and initialization. */
/* The native rt_core.h currently requires 64-bit evidence frames. Mirror
 * its cleanup and trap ABI here until that header supports wasm32. */
typedef enum {
    KEEL_CLEANUP_NORMAL = 0,
    KEEL_CLEANUP_ERROR = 1,
    KEEL_CLEANUP_TRAP = 2,
    KEEL_CLEANUP_CANCEL = 3,
} keel_cleanup_reason_t;

typedef enum {
    KEEL_CLEANUP_KIND_DEFER = 0,
    KEEL_CLEANUP_KIND_ERRDEFER = 1,
    KEEL_CLEANUP_KIND_USING = 2,
    KEEL_CLEANUP_KIND_TASK_SCOPE = 3,
    KEEL_CLEANUP_KIND_LOCK_POISON = 4,
    KEEL_CLEANUP_KIND_ISLAND_UNPIN = 5,
    KEEL_CLEANUP_KIND_EVIDENCE = 6,
} keel_cleanup_kind_t;

typedef void (*keel_cleanup_fn_t)(void* ctx, keel_cleanup_reason_t reason);

typedef struct keel_cleanup_node {
    struct keel_cleanup_node* prev;
    keel_cleanup_fn_t fn;
    void* ctx;
    uint32_t kind;
    uint32_t armed;
} keel_cleanup_node_t;

/* Nodes belong to the current execution and must stay live until detached.
 * Pop detaches the top node without running it. Unwind runs and detaches every
 * node above the saved mark, including nodes registered by a cleanup. */
void keel_cleanup_push(keel_cleanup_node_t* node, keel_cleanup_kind_t kind,
                       keel_cleanup_fn_t fn, void* ctx);
void keel_cleanup_pop(keel_cleanup_node_t* node);
void keel_cleanup_register_owned(keel_cleanup_node_t* node, keel_cleanup_fn_t fn, void* owner);
void keel_cleanup_remove(keel_cleanup_node_t* node);
void keel_cleanup_disarm(keel_cleanup_node_t* node);
keel_cleanup_node_t* keel_cleanup_top(void);
void keel_cleanup_unwind_to(keel_cleanup_node_t* target_top, keel_cleanup_reason_t reason);

typedef enum {
    KEEL_TRAP_KIND_RUNTIME = 0,
    KEEL_TRAP_KIND_QUOTA_EXCEEDED,
    KEEL_TRAP_KIND_BOUNDS_OUT_OF_RANGE,
    KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW,
    KEEL_TRAP_KIND_DIV_BY_ZERO,
    KEEL_TRAP_KIND_POISONED_LOCK,
    KEEL_TRAP_KIND_REENTRANT_ITER,
    KEEL_TRAP_KIND_ISLAND_VIOLATION,
    KEEL_TRAP_KIND_EXPLICIT_PANIC,
} keel_trap_kind_t;

typedef struct keel_evidence_frame {
    struct keel_evidence_frame* prev;
    void* payload;
} keel_evidence_frame_t;

void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg);
void keel_evidence_mem_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr);
void keel_evidence_mem_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup);
void* keel_chunk_mgr_alloc_aligned(keel_chunk_mgr_t* mgr, size_t size, size_t alignment);

void* memcpy(void* dst, const void* src, size_t len);
void* memmove(void* dst, const void* src, size_t len);
void* memset(void* dst, int value, size_t len);
int memcmp(const void* lhs, const void* rhs, size_t len);
void* memchr(const void* src, int value, size_t len);
size_t strlen(const char* str);
int strcmp(const char* lhs, const char* rhs);

void* malloc(size_t size);
void* calloc(size_t count, size_t size);
void* realloc(void* ptr, size_t size);
void free(void* ptr);

void* keel_wasm_aligned_alloc(size_t alignment, size_t size);
void* keel_wasm_acquire_pages(size_t pages);
void keel_wasm_release_pages(void* base, size_t pages);
void keel_wasm_cancel_waker(uint32_t id, void (*resume)(void*));

_Noreturn void keel_trap(const char* msg);
_Noreturn void keel_rt_fatal_trap(const char* msg);
void* keel_mem_scoped_alloc(void* arena, size_t size, size_t alignment);

#if !defined(__wasm_atomics__)
#define KEEL_WASM_TLS
typedef struct { unsigned char unused; } keel_wasm_lock_t;
static inline void keel_wasm_lock(keel_wasm_lock_t* lock) { (void)lock; }
static inline void keel_wasm_unlock(keel_wasm_lock_t* lock) { (void)lock; }
#else
#include <stdatomic.h>
#define KEEL_WASM_TLS _Thread_local
typedef _Atomic unsigned int keel_wasm_lock_t;
static inline void keel_wasm_lock(keel_wasm_lock_t* lock) {
    while (atomic_exchange_explicit(lock, 1, memory_order_acquire)) {}
}
static inline void keel_wasm_unlock(keel_wasm_lock_t* lock) {
    atomic_store_explicit(lock, 0, memory_order_release);
}
#endif
#endif

#ifdef __cplusplus
}
#endif

/* Core-runtime atomic operations compile to plain accesses in the default
 * WASM target. The threaded targets retain the original C11 memory orders. */
#if defined(KEEL_RT_WASM_INTERNAL)
#if defined(__wasm__) && !defined(__wasm_atomics__)
#define KEEL_RT_ATOMIC(type) type
#define keel_rt_atomic_init(ptr, value) (*(ptr) = (value))
#define keel_rt_atomic_load(ptr, order) (*(ptr))
#define keel_rt_atomic_store(ptr, value, order) (*(ptr) = (value))
#define keel_rt_atomic_update(ptr, op) __extension__ ({ \
    __auto_type keel_atomic_ptr = (ptr); \
    __auto_type keel_atomic_old = *keel_atomic_ptr; \
    *keel_atomic_ptr = op; \
    keel_atomic_old; \
})
#define keel_rt_atomic_exchange(ptr, value, order) keel_rt_atomic_update(ptr, (value))
#define keel_rt_atomic_add(ptr, value, order) keel_rt_atomic_update(ptr, keel_atomic_old + (value))
#define keel_rt_atomic_sub(ptr, value, order) keel_rt_atomic_update(ptr, keel_atomic_old - (value))
#define keel_rt_atomic_and(ptr, value, order) keel_rt_atomic_update(ptr, keel_atomic_old & (value))
#define keel_rt_atomic_cas(ptr, expected, value, success, failure) __extension__ ({ \
    __auto_type keel_atomic_ptr = (ptr); \
    __auto_type keel_atomic_expected = (expected); \
    bool keel_atomic_match = *keel_atomic_ptr == *keel_atomic_expected; \
    if (keel_atomic_match) *keel_atomic_ptr = (value); \
    else *keel_atomic_expected = *keel_atomic_ptr; \
    keel_atomic_match; \
})
#define keel_rt_atomic_cas_weak keel_rt_atomic_cas
#else
#include <stdatomic.h>
#define KEEL_RT_ATOMIC(type) _Atomic(type)
#define keel_rt_atomic_init atomic_init
#define keel_rt_atomic_load atomic_load_explicit
#define keel_rt_atomic_store atomic_store_explicit
#define keel_rt_atomic_exchange atomic_exchange_explicit
#define keel_rt_atomic_add atomic_fetch_add_explicit
#define keel_rt_atomic_sub atomic_fetch_sub_explicit
#define keel_rt_atomic_and atomic_fetch_and_explicit
#define keel_rt_atomic_cas atomic_compare_exchange_strong_explicit
#define keel_rt_atomic_cas_weak atomic_compare_exchange_weak_explicit
#endif
#endif
