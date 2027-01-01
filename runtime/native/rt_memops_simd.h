#ifndef KOVA_RT_MEMOPS_SIMD_H
#define KOVA_RT_MEMOPS_SIMD_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(__wasm__)
void *memcpy(void *dst, const void *src, size_t len);
void *memmove(void *dst, const void *src, size_t len);
int   memcmp(const void *lhs, const void *rhs, size_t len);

static inline void *keel_rt_memcpy_fast(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
    return memcpy(dst, src, n);
}

static inline void *keel_rt_memmove_fast(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
    return memmove(dst, src, n);
}

static inline int keel_rt_memcmp_fast(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
    return memcmp(a, b, n);
}

static inline const char *keel_rt_memops_simd_impl_name(void) {
    return "scalar";
}

#else

/* Runtime CPU-dispatched SIMD bulk memory primitives (zero-UB C11).
 *
 * - x86_64: one-time lock-free CPUID + XGETBV dispatch (no libgcc/glibc
 *   runtime dependency on static-musl) to AVX2 -> SSE2.
 * - AArch64: baseline NEON (64B unrolled 4x16B loops + overlapping head/tail).
 * - Other targets: portable C11 fallback.
 *
 * Guarantees:
 * - n == 0 is an immediate no-op (safe even when pointers are NULL).
 * - dst == src is an immediate no-op for keel_rt_memmove_fast.
 * - Exact C11 unsigned-char lexicographic semantics for keel_rt_memcmp_fast.
 * - Never reads or writes outside [ptr, ptr + n).
 */
void *keel_rt_memcpy_fast(void *dst, const void *src, size_t n);
void *keel_rt_memmove_fast(void *dst, const void *src, size_t n);
int   keel_rt_memcmp_fast(const void *a, const void *b, size_t n);
const char *keel_rt_memops_simd_impl_name(void);

#endif /* defined(__wasm__) */

#ifdef __cplusplus
}
#endif

#endif /* KOVA_RT_MEMOPS_SIMD_H */
