#ifndef KOVA_EXEC_FLAGS_H
#define KOVA_EXEC_FLAGS_H

#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
#include <atomic>
#else
#include <stdalign.h>
#include <stdatomic.h>
#endif

#define KOVA_EXEC_CANCEL (UINT64_C(1) << 0)
#define KOVA_EXEC_OBS_CONTROL (UINT64_C(1) << 1)
#define KOVA_EXEC_PGO_SAMPLE (UINT64_C(1) << 2)
#define KOVA_EXEC_OBS_FLUSH (UINT64_C(1) << 3)
#define KOVA_EXEC_KNOWN_MASK UINT64_C(0x0f)

typedef struct kova_exec_flags {
#ifdef __cplusplus
    alignas(64) std::atomic<uint64_t> pending;
#else
    alignas(64) _Atomic(uint64_t) pending;
#endif
    uint8_t reserved[56];
} kova_exec_flags_t;

#ifdef __cplusplus
static_assert(sizeof(std::atomic<uint64_t>) == 8, "atomic width");
static_assert(offsetof(kova_exec_flags_t, pending) == 0, "pending offset");
static_assert(sizeof(kova_exec_flags_t) == 64, "flags size");
static_assert(alignof(kova_exec_flags_t) == 64, "flags alignment");
#else
_Static_assert(sizeof(_Atomic(uint64_t)) == 8, "atomic width");
_Static_assert(offsetof(kova_exec_flags_t, pending) == 0, "pending offset");
_Static_assert(sizeof(kova_exec_flags_t) == 64, "flags size");
_Static_assert(_Alignof(kova_exec_flags_t) == 64, "flags alignment");
#endif

static inline void kova_exec_request(kova_exec_flags_t *f, uint64_t mask) {
#ifdef __cplusplus
    f->pending.fetch_or(mask, std::memory_order_release);
#else
    atomic_fetch_or_explicit(&f->pending, mask, memory_order_release);
#endif
}

// A hint only. Consume published state after taking the bits.
static inline uint64_t kova_exec_peek(const kova_exec_flags_t *f) {
#ifdef __cplusplus
    return f->pending.load(std::memory_order_relaxed);
#else
    return atomic_load_explicit(&f->pending, memory_order_relaxed);
#endif
}

static inline uint64_t kova_exec_take(kova_exec_flags_t *f) {
#ifdef __cplusplus
    return f->pending.exchange(0, std::memory_order_acq_rel);
#else
    return atomic_exchange_explicit(&f->pending, 0, memory_order_acq_rel);
#endif
}
#endif
