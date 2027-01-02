#pragma once

/* Lightweight non-recursive, same-thread internal runtime lock.
 *
 * Properties:
 *   - Zero-initializable via KEEL_LIGHTLOCK_INIT ({0}) with no runtime init.
 *   - 4 bytes on Linux (SYS_futex) and macOS (os_unfair_lock).
 *   - Pointer-sized on Windows (SRWLOCK: kernel32 built-in, no extra link lib,
 *     unlike WaitOnAddress which requires Synchronization.lib for standalone
 *     downstream embedders).
 *   - NOT compatible with pthread_cond_wait / SleepConditionVariableCS.
 *   - MUST be unlocked by the same thread that locked it. Non-recursive.
 */

#include <stdbool.h>
#include <stdint.h>

#if defined(__linux__)
#  if defined(__cplusplus)
#    include <atomic>
#  else
#    include <stdatomic.h>
#  endif
#elif defined(__APPLE__)
#  include <os/lock.h>
#elif defined(_WIN32)
#  if !defined(WIN32_LEAN_AND_MEAN)
#    define WIN32_LEAN_AND_MEAN
#  endif
#  include <windows.h>
#elif defined(__wasm__) && !defined(__wasm_atomics__)
/* Single-threaded WASM: 4-byte placeholder. */
#else
#  include <pthread.h>
#  include <stdlib.h>
#endif

#if defined(__cplusplus)
#  define KEEL_LIGHTLOCK_STATIC_ASSERT(cond, msg) static_assert(cond, msg)
extern "C" {
#else
#  define KEEL_LIGHTLOCK_STATIC_ASSERT(cond, msg) _Static_assert(cond, msg)
#endif

#if defined(__linux__)

/* Ulrich Drepper 3-state futex mutex:
 *   0 = unlocked
 *   1 = locked, uncontended (no waiters known)
 *   2 = locked, contended (waiters may be parked in kernel) */
typedef struct {
#if defined(__cplusplus)
    std::atomic<uint32_t> state;
#else
    _Atomic uint32_t state;
#endif
} keel_lightlock_t;

KEEL_LIGHTLOCK_STATIC_ASSERT(sizeof(keel_lightlock_t) == 4,
                             "Linux futex keel_lightlock_t must be 4 bytes");
KEEL_LIGHTLOCK_STATIC_ASSERT(_Alignof(keel_lightlock_t) == 4,
                             "Linux futex keel_lightlock_t must be 4-byte aligned");

#define KEEL_LIGHTLOCK_INIT { 0u }

void keel_lightlock_lock_slow(keel_lightlock_t* l);
void keel_lightlock_unlock_slow(keel_lightlock_t* l);

static inline bool keel_lightlock_init(keel_lightlock_t* l) {
#if defined(__cplusplus)
    l->state.store(0u, std::memory_order_relaxed);
#else
    atomic_init(&l->state, 0u);
#endif
    return true;
}

static inline void keel_lightlock_destroy(keel_lightlock_t* l) {
    (void)l;
}

static inline bool keel_lightlock_trylock(keel_lightlock_t* l) {
    uint32_t expected = 0u;
#if defined(__cplusplus)
    return l->state.compare_exchange_strong(expected, 1u,
                                            std::memory_order_acquire,
                                            std::memory_order_relaxed);
#else
    return atomic_compare_exchange_strong_explicit(&l->state, &expected, 1u,
                                                   memory_order_acquire,
                                                   memory_order_relaxed);
#endif
}

static inline void keel_lightlock_lock(keel_lightlock_t* l) {
    uint32_t expected = 0u;
#if defined(__cplusplus)
    bool ok = l->state.compare_exchange_strong(expected, 1u,
                                               std::memory_order_acquire,
                                               std::memory_order_relaxed);
#else
    bool ok = atomic_compare_exchange_strong_explicit(&l->state, &expected, 1u,
                                                      memory_order_acquire,
                                                      memory_order_relaxed);
#endif
#if defined(__GNUC__) || defined(__clang__)
    if (__builtin_expect(ok, 1)) return;
#else
    if (ok) return;
#endif
    keel_lightlock_lock_slow(l);
}

static inline void keel_lightlock_unlock(keel_lightlock_t* l) {
#if defined(__cplusplus)
    uint32_t prev = l->state.fetch_sub(1u, std::memory_order_release);
#else
    uint32_t prev = atomic_fetch_sub_explicit(&l->state, 1u, memory_order_release);
#endif
#if defined(__GNUC__) || defined(__clang__)
    if (__builtin_expect(prev != 1u, 0)) keel_lightlock_unlock_slow(l);
#else
    if (prev != 1u) keel_lightlock_unlock_slow(l);
#endif
}

#elif defined(__APPLE__)

typedef struct {
    os_unfair_lock lock;
} keel_lightlock_t;

KEEL_LIGHTLOCK_STATIC_ASSERT(sizeof(keel_lightlock_t) == 4,
                             "macOS os_unfair_lock keel_lightlock_t must be 4 bytes");
KEEL_LIGHTLOCK_STATIC_ASSERT(_Alignof(keel_lightlock_t) == 4,
                             "macOS os_unfair_lock keel_lightlock_t must be 4-byte aligned");

#define KEEL_LIGHTLOCK_INIT { OS_UNFAIR_LOCK_INIT }

static inline bool keel_lightlock_init(keel_lightlock_t* l) {
    l->lock = OS_UNFAIR_LOCK_INIT;
    return true;
}

static inline void keel_lightlock_destroy(keel_lightlock_t* l) {
    (void)l;
}

static inline bool keel_lightlock_trylock(keel_lightlock_t* l) {
    return os_unfair_lock_trylock(&l->lock);
}

static inline void keel_lightlock_lock(keel_lightlock_t* l) {
    os_unfair_lock_lock(&l->lock);
}

static inline void keel_lightlock_unlock(keel_lightlock_t* l) {
    os_unfair_lock_unlock(&l->lock);
}

#elif defined(_WIN32)

/* SRWLOCK is pointer-sized (8B on x64, 4B on x86), zero-initialized via
 * SRWLOCK_INIT, kernel-assisted, and built into kernel32.dll with zero extra
 * link library requirements (unlike WaitOnAddress -> Synchronization.lib). */
typedef struct {
    SRWLOCK lock;
} keel_lightlock_t;

KEEL_LIGHTLOCK_STATIC_ASSERT(sizeof(keel_lightlock_t) <= sizeof(void*),
                             "Windows SRWLOCK keel_lightlock_t must be pointer-sized");

#define KEEL_LIGHTLOCK_INIT { SRWLOCK_INIT }

static inline bool keel_lightlock_init(keel_lightlock_t* l) {
    InitializeSRWLock(&l->lock);
    return true;
}

static inline void keel_lightlock_destroy(keel_lightlock_t* l) {
    (void)l;
}

static inline bool keel_lightlock_trylock(keel_lightlock_t* l) {
    return TryAcquireSRWLockExclusive(&l->lock) != 0;
}

static inline void keel_lightlock_lock(keel_lightlock_t* l) {
    AcquireSRWLockExclusive(&l->lock);
}

static inline void keel_lightlock_unlock(keel_lightlock_t* l) {
    ReleaseSRWLockExclusive(&l->lock);
}

#elif defined(__wasm__) && !defined(__wasm_atomics__)

typedef struct {
    uint32_t state;
} keel_lightlock_t;

KEEL_LIGHTLOCK_STATIC_ASSERT(sizeof(keel_lightlock_t) == 4,
                             "WASM keel_lightlock_t must be 4 bytes");

#define KEEL_LIGHTLOCK_INIT { 0u }

static inline bool keel_lightlock_init(keel_lightlock_t* l) { l->state = 0u; return true; }
static inline void keel_lightlock_destroy(keel_lightlock_t* l) { (void)l; }
static inline bool keel_lightlock_trylock(keel_lightlock_t* l) {
    if (l->state != 0u) return false;
    l->state = 1u;
    return true;
}
static inline void keel_lightlock_lock(keel_lightlock_t* l) { l->state = 1u; }
static inline void keel_lightlock_unlock(keel_lightlock_t* l) { l->state = 0u; }

#else

#define KEEL_LIGHTLOCK_BACKEND_PTHREAD 1

typedef struct {
    pthread_mutex_t lock;
} keel_lightlock_t;

#define KEEL_LIGHTLOCK_INIT { PTHREAD_MUTEX_INITIALIZER }

static inline bool keel_lightlock_init(keel_lightlock_t* l) {
    return pthread_mutex_init(&l->lock, NULL) == 0;
}

static inline void keel_lightlock_destroy(keel_lightlock_t* l) {
    if (pthread_mutex_destroy(&l->lock) != 0) abort();
}

static inline bool keel_lightlock_trylock(keel_lightlock_t* l) {
    return pthread_mutex_trylock(&l->lock) == 0;
}

static inline void keel_lightlock_lock(keel_lightlock_t* l) {
    if (pthread_mutex_lock(&l->lock) != 0) abort();
}

static inline void keel_lightlock_unlock(keel_lightlock_t* l) {
    if (pthread_mutex_unlock(&l->lock) != 0) abort();
}

#endif

#if defined(__cplusplus)
}
#endif
