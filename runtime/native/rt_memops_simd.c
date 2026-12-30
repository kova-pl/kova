#include "rt_memops_simd.h"

#if !defined(__wasm__)

#include <stdint.h>
#include <string.h>

#if defined(_MSC_VER)
#include <intrin.h>
#endif

#if defined(__BYTE_ORDER__) && defined(__ORDER_LITTLE_ENDIAN__)
#define KOVA_MEMOPS_LITTLE_ENDIAN (__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__)
#elif defined(__AARCH64EB__) || defined(__ARMEB__) || \
      (defined(__BIG_ENDIAN__) && __BIG_ENDIAN__)
#define KOVA_MEMOPS_LITTLE_ENDIAN 0
#elif defined(_WIN32) || defined(__x86_64__) || defined(_M_X64) || \
      defined(__AARCH64EL__) || defined(_M_ARM64) || defined(__ARMEL__)
#define KOVA_MEMOPS_LITTLE_ENDIAN 1
#else
#define KOVA_MEMOPS_LITTLE_ENDIAN 0
#endif

#if KOVA_MEMOPS_LITTLE_ENDIAN
static inline unsigned memops_tiny_ctz32(uint32_t v) {
#if defined(_MSC_VER) && !defined(__clang__)
    unsigned long idx = 0;
    _BitScanForward(&idx, v);
    return (unsigned)idx;
#else
    return (unsigned)__builtin_ctz(v);
#endif
}

static inline unsigned memops_tiny_ctz64(uint64_t v) {
#if defined(_MSC_VER) && !defined(__clang__)
#if defined(_M_X64) || defined(_M_ARM64)
    unsigned long idx = 0;
    _BitScanForward64(&idx, v);
    return (unsigned)idx;
#else
    unsigned long idx = 0;
    uint32_t lo = (uint32_t)v;
    if (lo != 0) {
        _BitScanForward(&idx, lo);
        return (unsigned)idx;
    }
    _BitScanForward(&idx, (uint32_t)(v >> 32));
    return (unsigned)idx + 32u;
#endif
#else
    return (unsigned)__builtin_ctzll(v);
#endif
}
#endif

/* Portable unaligned load/store helpers without strict-aliasing UB. */
static inline uint32_t memops_load_u32(const uint8_t *p) {
    uint32_t v;
#if defined(__GNUC__) || defined(__clang__)
    __builtin_memcpy(&v, p, sizeof(v));
#else
    memcpy(&v, p, sizeof(v));
#endif
    return v;
}

static inline void memops_store_u32(uint8_t *p, uint32_t v) {
#if defined(__GNUC__) || defined(__clang__)
    __builtin_memcpy(p, &v, sizeof(v));
#else
    memcpy(p, &v, sizeof(v));
#endif
}

static inline uint64_t memops_load_u64(const uint8_t *p) {
    uint64_t v;
#if defined(__GNUC__) || defined(__clang__)
    __builtin_memcpy(&v, p, sizeof(v));
#else
    memcpy(&v, p, sizeof(v));
#endif
    return v;
}

static inline void memops_store_u64(uint8_t *p, uint64_t v) {
#if defined(__GNUC__) || defined(__clang__)
    __builtin_memcpy(p, &v, sizeof(v));
#else
    memcpy(p, &v, sizeof(v));
#endif
}

/* Overlap-safe branchless copy for 1 <= n <= 16. */
static inline void memops_copy_tiny_1_16(uint8_t *d, const uint8_t *s, size_t n) {
    if (n <= 3) {
        uint8_t b0 = s[0];
        uint8_t b1 = s[n >> 1];
        uint8_t b2 = s[n - 1];
        d[0] = b0;
        d[n >> 1] = b1;
        d[n - 1] = b2;
    } else if (n <= 8) {
        uint32_t head = memops_load_u32(s);
        uint32_t tail = memops_load_u32(s + n - 4);
        memops_store_u32(d, head);
        memops_store_u32(d + n - 4, tail);
    } else {
        uint64_t head = memops_load_u64(s);
        uint64_t tail = memops_load_u64(s + n - 8);
        memops_store_u64(d, head);
        memops_store_u64(d + n - 8, tail);
    }
}

static inline int memops_cmp_tiny_1_16(const uint8_t *a, const uint8_t *b, size_t n) {
#if KOVA_MEMOPS_LITTLE_ENDIAN
    if (n >= 8) {
        uint64_t a0 = memops_load_u64(a);
        uint64_t b0 = memops_load_u64(b);
        if (a0 != b0) {
            unsigned idx = memops_tiny_ctz64(a0 ^ b0) >> 3;
            return (int)a[idx] - (int)b[idx];
        }
        if (n > 8) {
            size_t off = n - 8;
            uint64_t a1 = memops_load_u64(a + off);
            uint64_t b1 = memops_load_u64(b + off);
            if (a1 != b1) {
                unsigned idx = memops_tiny_ctz64(a1 ^ b1) >> 3;
                return (int)a[off + idx] - (int)b[off + idx];
            }
        }
        return 0;
    }
    if (n >= 4) {
        uint32_t a0 = memops_load_u32(a);
        uint32_t b0 = memops_load_u32(b);
        if (a0 != b0) {
            unsigned idx = memops_tiny_ctz32(a0 ^ b0) >> 3;
            return (int)a[idx] - (int)b[idx];
        }
        if (n > 4) {
            size_t off = n - 4;
            uint32_t a1 = memops_load_u32(a + off);
            uint32_t b1 = memops_load_u32(b + off);
            if (a1 != b1) {
                unsigned idx = memops_tiny_ctz32(a1 ^ b1) >> 3;
                return (int)a[off + idx] - (int)b[off + idx];
            }
        }
        return 0;
    }
#endif
    for (size_t i = 0; i < n; ++i) {
        if (a[i] != b[i]) return (int)a[i] - (int)b[i];
    }
    return 0;
}

/* Portable scalar fallback (always available for testing and non-SIMD targets). */
#if defined(KEEL_RT_MEMOPS_FORCE_SCALAR) || \
    (!defined(__x86_64__) && !defined(_M_X64) && !defined(__aarch64__) && !defined(_M_ARM64))

static void *memops_memcpy_scalar(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    size_t i = 0;
    for (; i + 8 <= n; i += 8) {
        memops_store_u64(d + i, memops_load_u64(s + i));
    }
    memops_store_u64(d + n - 8, memops_load_u64(s + n - 8));
    return dst;
}

static void *memops_memmove_scalar(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    uintptr_t da = (uintptr_t)d;
    uintptr_t sa = (uintptr_t)s;
    if (da < sa) {
        if (sa - da >= n) return memops_memcpy_scalar(dst, src, n);
        uint64_t head = memops_load_u64(s);
        uint64_t tail = memops_load_u64(s + n - 8);
        size_t i = 8;
        for (; i + 8 <= n; i += 8) {
            memops_store_u64(d + i, memops_load_u64(s + i));
        }
        memops_store_u64(d, head);
        memops_store_u64(d + n - 8, tail);
        return dst;
    }
    if (da - sa >= n) return memops_memcpy_scalar(dst, src, n);
    uint64_t head = memops_load_u64(s);
    uint64_t tail = memops_load_u64(s + n - 8);
    size_t rem = n;
    while (rem >= 8) {
        rem -= 8;
        memops_store_u64(d + rem, memops_load_u64(s + rem));
    }
    memops_store_u64(d, head);
    memops_store_u64(d + n - 8, tail);
    return dst;
}

static int memops_memcmp_scalar(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
    const uint8_t *pa = (const uint8_t *)a;
    const uint8_t *pb = (const uint8_t *)b;
    if (n < 16) return memops_cmp_tiny_1_16(pa, pb, n);
    size_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t wa = memops_load_u64(pa + i);
        uint64_t wb = memops_load_u64(pb + i);
        if (wa != wb) {
            for (size_t j = 0; j < 8; ++j) {
                if (pa[i + j] != pb[i + j]) return (int)pa[i + j] - (int)pb[i + j];
            }
        }
    }
    for (; i < n; ++i) {
        if (pa[i] != pb[i]) return (int)pa[i] - (int)pb[i];
    }
    return 0;
}

void *keel_rt_memcpy_fast(void *dst, const void *src, size_t n) {
    return memops_memcpy_scalar(dst, src, n);
}

void *keel_rt_memmove_fast(void *dst, const void *src, size_t n) {
    return memops_memmove_scalar(dst, src, n);
}

int keel_rt_memcmp_fast(const void *a, const void *b, size_t n) {
    return memops_memcmp_scalar(a, b, n);
}

const char *keel_rt_memops_simd_impl_name(void) {
    return "scalar";
}

#elif defined(__x86_64__) || defined(_M_X64)

#include <immintrin.h>

#if defined(_MSC_VER) && !defined(__clang__)
static inline unsigned memops_ctz32(uint32_t m) {
    unsigned long idx = 0;
    _BitScanForward(&idx, m);
    return (unsigned)idx;
}
#else
#include <cpuid.h>
static inline unsigned memops_ctz32(uint32_t m) {
    return (unsigned)__builtin_ctz(m);
}
#endif

#if defined(__GNUC__) || defined(__clang__)
#define KOVA_MEMOPS_AVX2_ATTR __attribute__((target("avx2")))
#define KOVA_MEMOPS_HAS_AVX2_DISPATCH 1
#elif defined(__AVX2__)
#define KOVA_MEMOPS_AVX2_ATTR
#define KOVA_MEMOPS_HAS_AVX2_DISPATCH 1
#else
#define KOVA_MEMOPS_HAS_AVX2_DISPATCH 0
#endif

/* ── SSE2 (x86_64 baseline) ───────────────────────────────────────────── */

static inline void memops_copy_17_64_sse2(uint8_t *d, const uint8_t *s, size_t n) {
    if (n <= 32) {
        __m128i v0 = _mm_loadu_si128((const void *)s);
        __m128i v1 = _mm_loadu_si128((const void *)(s + n - 16));
        _mm_storeu_si128((void *)d, v0);
        _mm_storeu_si128((void *)(d + n - 16), v1);
    } else {
        __m128i v0 = _mm_loadu_si128((const void *)s);
        __m128i v1 = _mm_loadu_si128((const void *)(s + 16));
        __m128i v2 = _mm_loadu_si128((const void *)(s + n - 32));
        __m128i v3 = _mm_loadu_si128((const void *)(s + n - 16));
        _mm_storeu_si128((void *)d, v0);
        _mm_storeu_si128((void *)(d + 16), v1);
        _mm_storeu_si128((void *)(d + n - 32), v2);
        _mm_storeu_si128((void *)(d + n - 16), v3);
    }
}

static void *memops_memcpy_sse2(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 64) {
        memops_copy_17_64_sse2(d, s, n);
        return dst;
    }
    /* Align destination to 16B for aligned vector stores. */
    _mm_storeu_si128((void *)d, _mm_loadu_si128((const void *)s));
    size_t i = 16u - ((uintptr_t)d & 15u);
    for (; i + 64 <= n; i += 64) {
        __m128i v0 = _mm_loadu_si128((const void *)(s + i));
        __m128i v1 = _mm_loadu_si128((const void *)(s + i + 16));
        __m128i v2 = _mm_loadu_si128((const void *)(s + i + 32));
        __m128i v3 = _mm_loadu_si128((const void *)(s + i + 48));
        _mm_store_si128((void *)(d + i), v0);
        _mm_store_si128((void *)(d + i + 16), v1);
        _mm_store_si128((void *)(d + i + 32), v2);
        _mm_store_si128((void *)(d + i + 48), v3);
    }
    for (; i + 16 <= n; i += 16) {
        _mm_store_si128((void *)(d + i), _mm_loadu_si128((const void *)(s + i)));
    }
    _mm_storeu_si128((void *)(d + n - 16), _mm_loadu_si128((const void *)(s + n - 16)));
    return dst;
}

static void *memops_memmove_sse2(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 64) {
        memops_copy_17_64_sse2(d, s, n);
        return dst;
    }
    uintptr_t da = (uintptr_t)d;
    uintptr_t sa = (uintptr_t)s;
    if (da < sa) {
        if (sa - da >= n) return memops_memcpy_sse2(dst, src, n);
        /* Overlapping forward move: capture head & tail before any store. */
        __m128i h0 = _mm_loadu_si128((const void *)s);
        __m128i h1 = _mm_loadu_si128((const void *)(s + 16));
        __m128i h2 = _mm_loadu_si128((const void *)(s + 32));
        __m128i h3 = _mm_loadu_si128((const void *)(s + 48));
        __m128i t0 = _mm_loadu_si128((const void *)(s + n - 64));
        __m128i t1 = _mm_loadu_si128((const void *)(s + n - 48));
        __m128i t2 = _mm_loadu_si128((const void *)(s + n - 32));
        __m128i t3 = _mm_loadu_si128((const void *)(s + n - 16));
        size_t i = 64u - (da & 63u);
        for (; i + 64 <= n; i += 64) {
            __m128i v0 = _mm_loadu_si128((const void *)(s + i));
            __m128i v1 = _mm_loadu_si128((const void *)(s + i + 16));
            __m128i v2 = _mm_loadu_si128((const void *)(s + i + 32));
            __m128i v3 = _mm_loadu_si128((const void *)(s + i + 48));
            _mm_store_si128((void *)(d + i), v0);
            _mm_store_si128((void *)(d + i + 16), v1);
            _mm_store_si128((void *)(d + i + 32), v2);
            _mm_store_si128((void *)(d + i + 48), v3);
        }
        _mm_storeu_si128((void *)d, h0);
        _mm_storeu_si128((void *)(d + 16), h1);
        _mm_storeu_si128((void *)(d + 32), h2);
        _mm_storeu_si128((void *)(d + 48), h3);
        _mm_storeu_si128((void *)(d + n - 64), t0);
        _mm_storeu_si128((void *)(d + n - 48), t1);
        _mm_storeu_si128((void *)(d + n - 32), t2);
        _mm_storeu_si128((void *)(d + n - 16), t3);
        return dst;
    }
    if (da - sa >= n) return memops_memcpy_sse2(dst, src, n);
    /* Overlapping backward move: capture head & tail before any store. */
    __m128i h0 = _mm_loadu_si128((const void *)s);
    __m128i h1 = _mm_loadu_si128((const void *)(s + 16));
    __m128i h2 = _mm_loadu_si128((const void *)(s + 32));
    __m128i h3 = _mm_loadu_si128((const void *)(s + 48));
    __m128i t0 = _mm_loadu_si128((const void *)(s + n - 64));
    __m128i t1 = _mm_loadu_si128((const void *)(s + n - 48));
    __m128i t2 = _mm_loadu_si128((const void *)(s + n - 32));
    __m128i t3 = _mm_loadu_si128((const void *)(s + n - 16));
    size_t rem = n - ((da + n) & 63u);
    while (rem >= 64) {
        rem -= 64;
        __m128i v0 = _mm_loadu_si128((const void *)(s + rem));
        __m128i v1 = _mm_loadu_si128((const void *)(s + rem + 16));
        __m128i v2 = _mm_loadu_si128((const void *)(s + rem + 32));
        __m128i v3 = _mm_loadu_si128((const void *)(s + rem + 48));
        _mm_store_si128((void *)(d + rem), v0);
        _mm_store_si128((void *)(d + rem + 16), v1);
        _mm_store_si128((void *)(d + rem + 32), v2);
        _mm_store_si128((void *)(d + rem + 48), v3);
    }
    _mm_storeu_si128((void *)d, h0);
    _mm_storeu_si128((void *)(d + 16), h1);
    _mm_storeu_si128((void *)(d + 32), h2);
    _mm_storeu_si128((void *)(d + 48), h3);
    _mm_storeu_si128((void *)(d + n - 64), t0);
    _mm_storeu_si128((void *)(d + n - 48), t1);
    _mm_storeu_si128((void *)(d + n - 32), t2);
    _mm_storeu_si128((void *)(d + n - 16), t3);
    return dst;
}

static inline int memops_sse2_diff_at(const uint8_t *pa, const uint8_t *pb, uint32_t eq_mask) {
    uint32_t diff = (~eq_mask) & 0xFFFFu;
    unsigned idx = memops_ctz32(diff);
    return (int)pa[idx] - (int)pb[idx];
}

static int memops_memcmp_sse2(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
    const uint8_t *pa = (const uint8_t *)a;
    const uint8_t *pb = (const uint8_t *)b;
    if (n < 16) return memops_cmp_tiny_1_16(pa, pb, n);

    size_t i = 0;
    for (; i + 64 <= n; i += 64) {
        __m128i c0 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + i)),
                                    _mm_loadu_si128((const void *)(pb + i)));
        __m128i c1 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + i + 16)),
                                    _mm_loadu_si128((const void *)(pb + i + 16)));
        __m128i c2 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + i + 32)),
                                    _mm_loadu_si128((const void *)(pb + i + 32)));
        __m128i c3 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + i + 48)),
                                    _mm_loadu_si128((const void *)(pb + i + 48)));
        __m128i all = _mm_and_si128(_mm_and_si128(c0, c1), _mm_and_si128(c2, c3));
        if (_mm_movemask_epi8(all) != 0xFFFF) {
            uint32_t m = (uint32_t)_mm_movemask_epi8(c0);
            if (m != 0xFFFFu) return memops_sse2_diff_at(pa + i, pb + i, m);
            m = (uint32_t)_mm_movemask_epi8(c1);
            if (m != 0xFFFFu) return memops_sse2_diff_at(pa + i + 16, pb + i + 16, m);
            m = (uint32_t)_mm_movemask_epi8(c2);
            if (m != 0xFFFFu) return memops_sse2_diff_at(pa + i + 32, pb + i + 32, m);
            return memops_sse2_diff_at(pa + i + 48, pb + i + 48,
                                       (uint32_t)_mm_movemask_epi8(c3));
        }
    }
    for (; i + 16 <= n; i += 16) {
        __m128i c = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + i)),
                                   _mm_loadu_si128((const void *)(pb + i)));
        uint32_t m = (uint32_t)_mm_movemask_epi8(c);
        if (m != 0xFFFFu) return memops_sse2_diff_at(pa + i, pb + i, m);
    }
    if (i < n) {
        size_t off = n - 16;
        __m128i c = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + off)),
                                   _mm_loadu_si128((const void *)(pb + off)));
        uint32_t m = (uint32_t)_mm_movemask_epi8(c);
        if (m != 0xFFFFu) return memops_sse2_diff_at(pa + off, pb + off, m);
    }
    return 0;
}

/* ── AVX2 (runtime CPUID + XGETBV dispatched) ─────────────────────────── */

#if KOVA_MEMOPS_HAS_AVX2_DISPATCH

KOVA_MEMOPS_AVX2_ATTR
static void *memops_memcpy_avx2(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 32) {
        __m128i v0 = _mm_loadu_si128((const void *)s);
        __m128i v1 = _mm_loadu_si128((const void *)(s + n - 16));
        _mm_storeu_si128((void *)d, v0);
        _mm_storeu_si128((void *)(d + n - 16), v1);
        return dst;
    }
    if (n <= 64) {
        __m256i v0 = _mm256_loadu_si256((const void *)s);
        __m256i v1 = _mm256_loadu_si256((const void *)(s + n - 32));
        _mm256_storeu_si256((void *)d, v0);
        _mm256_storeu_si256((void *)(d + n - 32), v1);
        return dst;
    }
    /* Align destination to 32B for aligned YMM stores. */
    _mm256_storeu_si256((void *)d, _mm256_loadu_si256((const void *)s));
    size_t i = 32u - ((uintptr_t)d & 31u);
    for (; i + 128 <= n; i += 128) {
        __m256i v0 = _mm256_loadu_si256((const void *)(s + i));
        __m256i v1 = _mm256_loadu_si256((const void *)(s + i + 32));
        __m256i v2 = _mm256_loadu_si256((const void *)(s + i + 64));
        __m256i v3 = _mm256_loadu_si256((const void *)(s + i + 96));
        _mm256_store_si256((void *)(d + i), v0);
        _mm256_store_si256((void *)(d + i + 32), v1);
        _mm256_store_si256((void *)(d + i + 64), v2);
        _mm256_store_si256((void *)(d + i + 96), v3);
    }
    for (; i + 32 <= n; i += 32) {
        _mm256_store_si256((void *)(d + i), _mm256_loadu_si256((const void *)(s + i)));
    }
    _mm256_storeu_si256((void *)(d + n - 32), _mm256_loadu_si256((const void *)(s + n - 32)));
    return dst;
}

KOVA_MEMOPS_AVX2_ATTR
static void *memops_memmove_avx2(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 32) {
        __m128i v0 = _mm_loadu_si128((const void *)s);
        __m128i v1 = _mm_loadu_si128((const void *)(s + n - 16));
        _mm_storeu_si128((void *)d, v0);
        _mm_storeu_si128((void *)(d + n - 16), v1);
        return dst;
    }
    if (n <= 64) {
        __m256i v0 = _mm256_loadu_si256((const void *)s);
        __m256i v1 = _mm256_loadu_si256((const void *)(s + n - 32));
        _mm256_storeu_si256((void *)d, v0);
        _mm256_storeu_si256((void *)(d + n - 32), v1);
        return dst;
    }
    uintptr_t da = (uintptr_t)d;
    uintptr_t sa = (uintptr_t)s;
    if (da < sa) {
        if (sa - da >= n) return memops_memcpy_avx2(dst, src, n);
        /* Overlapping forward move: capture 64B head & tail before any store. */
        __m256i h0 = _mm256_loadu_si256((const void *)s);
        __m256i h1 = _mm256_loadu_si256((const void *)(s + 32));
        __m256i t0 = _mm256_loadu_si256((const void *)(s + n - 64));
        __m256i t1 = _mm256_loadu_si256((const void *)(s + n - 32));
        size_t i = 64u - (da & 63u);
        for (; i + 64 <= n; i += 64) {
            __m256i v0 = _mm256_loadu_si256((const void *)(s + i));
            __m256i v1 = _mm256_loadu_si256((const void *)(s + i + 32));
            _mm256_store_si256((void *)(d + i), v0);
            _mm256_store_si256((void *)(d + i + 32), v1);
        }
        _mm256_storeu_si256((void *)d, h0);
        _mm256_storeu_si256((void *)(d + 32), h1);
        _mm256_storeu_si256((void *)(d + n - 64), t0);
        _mm256_storeu_si256((void *)(d + n - 32), t1);
        return dst;
    }
    if (da - sa >= n) return memops_memcpy_avx2(dst, src, n);
    /* Overlapping backward move: capture 64B head & tail before any store. */
    __m256i h0 = _mm256_loadu_si256((const void *)s);
    __m256i h1 = _mm256_loadu_si256((const void *)(s + 32));
    __m256i t0 = _mm256_loadu_si256((const void *)(s + n - 64));
    __m256i t1 = _mm256_loadu_si256((const void *)(s + n - 32));
    size_t rem = n - ((da + n) & 63u);
    while (rem >= 64) {
        rem -= 64;
        __m256i v0 = _mm256_loadu_si256((const void *)(s + rem));
        __m256i v1 = _mm256_loadu_si256((const void *)(s + rem + 32));
        _mm256_store_si256((void *)(d + rem), v0);
        _mm256_store_si256((void *)(d + rem + 32), v1);
    }
    _mm256_storeu_si256((void *)d, h0);
    _mm256_storeu_si256((void *)(d + 32), h1);
    _mm256_storeu_si256((void *)(d + n - 64), t0);
    _mm256_storeu_si256((void *)(d + n - 32), t1);
    return dst;
}

KOVA_MEMOPS_AVX2_ATTR
static inline int memops_avx2_diff_at(const uint8_t *pa, const uint8_t *pb, uint32_t eq_mask) {
    unsigned idx = memops_ctz32(~eq_mask);
    return (int)pa[idx] - (int)pb[idx];
}

KOVA_MEMOPS_AVX2_ATTR
static int memops_memcmp_avx2(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
    const uint8_t *pa = (const uint8_t *)a;
    const uint8_t *pb = (const uint8_t *)b;
    if (n < 16) return memops_cmp_tiny_1_16(pa, pb, n);
    if (n < 32) {
        __m128i c0 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)pa),
                                    _mm_loadu_si128((const void *)pb));
        uint32_t m0 = (uint32_t)_mm_movemask_epi8(c0);
        if (m0 != 0xFFFFu) return memops_sse2_diff_at(pa, pb, m0);
        size_t off = n - 16;
        __m128i c1 = _mm_cmpeq_epi8(_mm_loadu_si128((const void *)(pa + off)),
                                    _mm_loadu_si128((const void *)(pb + off)));
        uint32_t m1 = (uint32_t)_mm_movemask_epi8(c1);
        if (m1 != 0xFFFFu) return memops_sse2_diff_at(pa + off, pb + off, m1);
        return 0;
    }

    size_t i = 0;
    for (; i + 128 <= n; i += 128) {
        __m256i c0 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + i)),
                                       _mm256_loadu_si256((const void *)(pb + i)));
        __m256i c1 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + i + 32)),
                                       _mm256_loadu_si256((const void *)(pb + i + 32)));
        __m256i c2 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + i + 64)),
                                       _mm256_loadu_si256((const void *)(pb + i + 64)));
        __m256i c3 = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + i + 96)),
                                       _mm256_loadu_si256((const void *)(pb + i + 96)));
        __m256i all = _mm256_and_si256(_mm256_and_si256(c0, c1), _mm256_and_si256(c2, c3));
        if ((uint32_t)_mm256_movemask_epi8(all) != 0xFFFFFFFFu) {
            uint32_t m = (uint32_t)_mm256_movemask_epi8(c0);
            if (m != 0xFFFFFFFFu) return memops_avx2_diff_at(pa + i, pb + i, m);
            m = (uint32_t)_mm256_movemask_epi8(c1);
            if (m != 0xFFFFFFFFu) return memops_avx2_diff_at(pa + i + 32, pb + i + 32, m);
            m = (uint32_t)_mm256_movemask_epi8(c2);
            if (m != 0xFFFFFFFFu) return memops_avx2_diff_at(pa + i + 64, pb + i + 64, m);
            return memops_avx2_diff_at(pa + i + 96, pb + i + 96,
                                       (uint32_t)_mm256_movemask_epi8(c3));
        }
    }
    for (; i + 32 <= n; i += 32) {
        __m256i c = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + i)),
                                      _mm256_loadu_si256((const void *)(pb + i)));
        uint32_t m = (uint32_t)_mm256_movemask_epi8(c);
        if (m != 0xFFFFFFFFu) return memops_avx2_diff_at(pa + i, pb + i, m);
    }
    if (i < n) {
        size_t off = n - 32;
        __m256i c = _mm256_cmpeq_epi8(_mm256_loadu_si256((const void *)(pa + off)),
                                      _mm256_loadu_si256((const void *)(pb + off)));
        uint32_t m = (uint32_t)_mm256_movemask_epi8(c);
        if (m != 0xFFFFFFFFu) return memops_avx2_diff_at(pa + off, pb + off, m);
    }
    return 0;
}

static void memops_cpuid_count(uint32_t leaf, uint32_t subleaf, uint32_t regs[4]) {
#if defined(_MSC_VER) && !defined(__clang__)
    int vals[4];
    __cpuidex(vals, (int)leaf, (int)subleaf);
    memcpy(regs, vals, sizeof(vals));
#else
    __cpuid_count(leaf, subleaf, regs[0], regs[1], regs[2], regs[3]);
#endif
}

static uint32_t memops_xgetbv0(void) {
#if defined(_MSC_VER) && !defined(__clang__)
    return (uint32_t)_xgetbv(0);
#else
    uint32_t lo, hi;
    __asm__ volatile("xgetbv" : "=a"(lo), "=d"(hi) : "c"(0));
    return lo;
#endif
}

static int memops_cpu_has_avx2(void) {
    uint32_t regs[4];
    memops_cpuid_count(0, 0, regs);
    if (regs[0] < 7u) return 0;

    memops_cpuid_count(1, 0, regs);
    const uint32_t osxsave_avx = (1u << 27) | (1u << 28);
    if ((regs[2] & osxsave_avx) != osxsave_avx) return 0;

    /* Must confirm OS saves XMM (bit 1) and YMM (bit 2) register state. */
    if ((memops_xgetbv0() & 0x6u) != 0x6u) return 0;

    memops_cpuid_count(7, 0, regs);
    return (regs[1] & (1u << 5)) != 0;
}

#endif /* KOVA_MEMOPS_HAS_AVX2_DISPATCH */

typedef void *(*memops_copy_fn)(void *, const void *, size_t);
typedef int (*memops_cmp_fn)(const void *, const void *, size_t);

static void *memops_memcpy_init(void *dst, const void *src, size_t n);
static void *memops_memmove_init(void *dst, const void *src, size_t n);
static int memops_memcmp_init(const void *a, const void *b, size_t n);

#if defined(_MSC_VER) && !defined(__clang__)
static void *volatile g_memcpy_fn = (void *)memops_memcpy_init;
static void *volatile g_memmove_fn = (void *)memops_memmove_init;
static void *volatile g_memcmp_fn = (void *)memops_memcmp_init;
static const char *volatile g_impl_name = NULL;

static inline void *memops_load_ptr(void *volatile *slot) {
    return _InterlockedCompareExchangePointer(slot, NULL, NULL);
}
static inline void memops_store_ptr(void *volatile *slot, void *val) {
    _InterlockedExchangePointer(slot, val);
}
#else
static memops_copy_fn g_memcpy_fn = memops_memcpy_init;
static memops_copy_fn g_memmove_fn = memops_memmove_init;
static memops_cmp_fn g_memcmp_fn = memops_memcmp_init;
static const char *g_impl_name = NULL;

#define memops_load_fn(slot) __atomic_load_n(&(slot), __ATOMIC_ACQUIRE)
#define memops_store_fn(slot, val) __atomic_store_n(&(slot), (val), __ATOMIC_RELEASE)
#endif

static void memops_dispatch_resolve(void) {
#if KOVA_MEMOPS_HAS_AVX2_DISPATCH
    const int use_avx2 = memops_cpu_has_avx2();
    memops_copy_fn cp = use_avx2 ? memops_memcpy_avx2 : memops_memcpy_sse2;
    memops_copy_fn mv = use_avx2 ? memops_memmove_avx2 : memops_memmove_sse2;
    memops_cmp_fn cm = use_avx2 ? memops_memcmp_avx2 : memops_memcmp_sse2;
    const char *name = use_avx2 ? "avx2" : "sse2";
#else
    memops_copy_fn cp = memops_memcpy_sse2;
    memops_copy_fn mv = memops_memmove_sse2;
    memops_cmp_fn cm = memops_memcmp_sse2;
    const char *name = "sse2";
#endif
#if defined(_MSC_VER) && !defined(__clang__)
    memops_store_ptr(&g_memcpy_fn, (void *)cp);
    memops_store_ptr(&g_memmove_fn, (void *)mv);
    memops_store_ptr(&g_memcmp_fn, (void *)cm);
    _InterlockedExchangePointer((void *volatile *)&g_impl_name, (void *)name);
#else
    memops_store_fn(g_memcpy_fn, cp);
    memops_store_fn(g_memmove_fn, mv);
    memops_store_fn(g_memcmp_fn, cm);
    memops_store_fn(g_impl_name, name);
#endif
}

static void *memops_memcpy_init(void *dst, const void *src, size_t n) {
    memops_dispatch_resolve();
    return keel_rt_memcpy_fast(dst, src, n);
}

static void *memops_memmove_init(void *dst, const void *src, size_t n) {
    memops_dispatch_resolve();
    return keel_rt_memmove_fast(dst, src, n);
}

static int memops_memcmp_init(const void *a, const void *b, size_t n) {
    memops_dispatch_resolve();
    return keel_rt_memcmp_fast(a, b, n);
}

void *keel_rt_memcpy_fast(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
#if defined(_MSC_VER) && !defined(__clang__)
    return ((memops_copy_fn)memops_load_ptr(&g_memcpy_fn))(dst, src, n);
#else
    return memops_load_fn(g_memcpy_fn)(dst, src, n);
#endif
}

void *keel_rt_memmove_fast(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
#if defined(_MSC_VER) && !defined(__clang__)
    return ((memops_copy_fn)memops_load_ptr(&g_memmove_fn))(dst, src, n);
#else
    return memops_load_fn(g_memmove_fn)(dst, src, n);
#endif
}

int keel_rt_memcmp_fast(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
#if defined(_MSC_VER) && !defined(__clang__)
    return ((memops_cmp_fn)memops_load_ptr(&g_memcmp_fn))(a, b, n);
#else
    return memops_load_fn(g_memcmp_fn)(a, b, n);
#endif
}

const char *keel_rt_memops_simd_impl_name(void) {
#if defined(_MSC_VER) && !defined(__clang__)
    const char *name = (const char *)_InterlockedCompareExchangePointer(
        (void *volatile *)&g_impl_name, NULL, NULL);
    if (!name) {
        memops_dispatch_resolve();
        name = (const char *)_InterlockedCompareExchangePointer(
            (void *volatile *)&g_impl_name, NULL, NULL);
    }
    return name;
#else
    const char *name = memops_load_fn(g_impl_name);
    if (!name) {
        memops_dispatch_resolve();
        name = memops_load_fn(g_impl_name);
    }
    return name;
#endif
}

#elif defined(__aarch64__) || defined(_M_ARM64)

#if defined(_MSC_VER) && !defined(__clang__)
#include <arm64_neon.h>
#if KOVA_MEMOPS_LITTLE_ENDIAN
static inline unsigned memops_ctz64(uint64_t m) {
    unsigned long idx = 0;
    _BitScanForward64(&idx, m);
    return (unsigned)idx;
}
#endif
#else
#include <arm_neon.h>
#if KOVA_MEMOPS_LITTLE_ENDIAN
static inline unsigned memops_ctz64(uint64_t m) {
    return (unsigned)__builtin_ctzll(m);
}
#endif
#endif

static inline void memops_copy_17_64_neon(uint8_t *d, const uint8_t *s, size_t n) {
    if (n <= 32) {
        uint8x16_t v0 = vld1q_u8(s);
        uint8x16_t v1 = vld1q_u8(s + n - 16);
        vst1q_u8(d, v0);
        vst1q_u8(d + n - 16, v1);
    } else {
        uint8x16_t v0 = vld1q_u8(s);
        uint8x16_t v1 = vld1q_u8(s + 16);
        uint8x16_t v2 = vld1q_u8(s + n - 32);
        uint8x16_t v3 = vld1q_u8(s + n - 16);
        vst1q_u8(d, v0);
        vst1q_u8(d + 16, v1);
        vst1q_u8(d + n - 32, v2);
        vst1q_u8(d + n - 16, v3);
    }
}

void *keel_rt_memcpy_fast(void *dst, const void *src, size_t n) {
    if (n == 0) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 64) {
        memops_copy_17_64_neon(d, s, n);
        return dst;
    }
    /* Write initial 16B and align destination to 16B for main 64B loop. */
    vst1q_u8(d, vld1q_u8(s));
    size_t i = 16u - ((uintptr_t)d & 15u);
    for (; i + 64 <= n; i += 64) {
        uint8x16_t v0 = vld1q_u8(s + i);
        uint8x16_t v1 = vld1q_u8(s + i + 16);
        uint8x16_t v2 = vld1q_u8(s + i + 32);
        uint8x16_t v3 = vld1q_u8(s + i + 48);
        vst1q_u8(d + i, v0);
        vst1q_u8(d + i + 16, v1);
        vst1q_u8(d + i + 32, v2);
        vst1q_u8(d + i + 48, v3);
    }
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(d + i, vld1q_u8(s + i));
    }
    vst1q_u8(d + n - 16, vld1q_u8(s + n - 16));
    return dst;
}

void *keel_rt_memmove_fast(void *dst, const void *src, size_t n) {
    if (n == 0 || dst == src) return dst;
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if (n <= 16) {
        memops_copy_tiny_1_16(d, s, n);
        return dst;
    }
    if (n <= 64) {
        memops_copy_17_64_neon(d, s, n);
        return dst;
    }
    uintptr_t da = (uintptr_t)d;
    uintptr_t sa = (uintptr_t)s;
    if (da < sa) {
        if (sa - da >= n) return keel_rt_memcpy_fast(dst, src, n);
        /* Overlapping forward move: capture 64B head & tail before any store. */
        uint8x16_t h0 = vld1q_u8(s);
        uint8x16_t h1 = vld1q_u8(s + 16);
        uint8x16_t h2 = vld1q_u8(s + 32);
        uint8x16_t h3 = vld1q_u8(s + 48);
        uint8x16_t t0 = vld1q_u8(s + n - 64);
        uint8x16_t t1 = vld1q_u8(s + n - 48);
        uint8x16_t t2 = vld1q_u8(s + n - 32);
        uint8x16_t t3 = vld1q_u8(s + n - 16);
        size_t i = 64u - (da & 63u);
        for (; i + 64 <= n; i += 64) {
            uint8x16_t v0 = vld1q_u8(s + i);
            uint8x16_t v1 = vld1q_u8(s + i + 16);
            uint8x16_t v2 = vld1q_u8(s + i + 32);
            uint8x16_t v3 = vld1q_u8(s + i + 48);
            vst1q_u8(d + i, v0);
            vst1q_u8(d + i + 16, v1);
            vst1q_u8(d + i + 32, v2);
            vst1q_u8(d + i + 48, v3);
        }
        vst1q_u8(d, h0);
        vst1q_u8(d + 16, h1);
        vst1q_u8(d + 32, h2);
        vst1q_u8(d + 48, h3);
        vst1q_u8(d + n - 64, t0);
        vst1q_u8(d + n - 48, t1);
        vst1q_u8(d + n - 32, t2);
        vst1q_u8(d + n - 16, t3);
        return dst;
    }
    if (da - sa >= n) return keel_rt_memcpy_fast(dst, src, n);
    /* Overlapping backward move: capture 64B head & tail before any store. */
    uint8x16_t h0 = vld1q_u8(s);
    uint8x16_t h1 = vld1q_u8(s + 16);
    uint8x16_t h2 = vld1q_u8(s + 32);
    uint8x16_t h3 = vld1q_u8(s + 48);
    uint8x16_t t0 = vld1q_u8(s + n - 64);
    uint8x16_t t1 = vld1q_u8(s + n - 48);
    uint8x16_t t2 = vld1q_u8(s + n - 32);
    uint8x16_t t3 = vld1q_u8(s + n - 16);
    size_t rem = n - ((da + n) & 63u);
    while (rem >= 64) {
        rem -= 64;
        uint8x16_t v0 = vld1q_u8(s + rem);
        uint8x16_t v1 = vld1q_u8(s + rem + 16);
        uint8x16_t v2 = vld1q_u8(s + rem + 32);
        uint8x16_t v3 = vld1q_u8(s + rem + 48);
        vst1q_u8(d + rem, v0);
        vst1q_u8(d + rem + 16, v1);
        vst1q_u8(d + rem + 32, v2);
        vst1q_u8(d + rem + 48, v3);
    }
    vst1q_u8(d, h0);
    vst1q_u8(d + 16, h1);
    vst1q_u8(d + 32, h2);
    vst1q_u8(d + 48, h3);
    vst1q_u8(d + n - 64, t0);
    vst1q_u8(d + n - 48, t1);
    vst1q_u8(d + n - 32, t2);
    vst1q_u8(d + n - 16, t3);
    return dst;
}

#if KOVA_MEMOPS_LITTLE_ENDIAN
static inline uint64_t memops_neon_eq_mask4(uint8x16_t eq) {
    return vget_lane_u64(
        vreinterpret_u64_u8(vshrn_n_u16(vreinterpretq_u16_u8(eq), 4)), 0);
}
#endif

static inline int memops_neon_diff_at(const uint8_t *pa, const uint8_t *pb, uint8x16_t eq) {
#if !KOVA_MEMOPS_LITTLE_ENDIAN
    (void)eq;
    for (size_t j = 0; j < 16; ++j) {
        if (pa[j] != pb[j]) return (int)pa[j] - (int)pb[j];
    }
    return 0;
#else
    uint64_t neq_mask = ~memops_neon_eq_mask4(eq);
    unsigned idx = memops_ctz64(neq_mask) >> 2;
    return (int)pa[idx] - (int)pb[idx];
#endif
}

int keel_rt_memcmp_fast(const void *a, const void *b, size_t n) {
    if (n == 0) return 0;
    const uint8_t *pa = (const uint8_t *)a;
    const uint8_t *pb = (const uint8_t *)b;
    if (n < 16) return memops_cmp_tiny_1_16(pa, pb, n);

    size_t i = 0;
    for (; i + 64 <= n; i += 64) {
        uint8x16_t d0 = veorq_u8(vld1q_u8(pa + i), vld1q_u8(pb + i));
        uint8x16_t d1 = veorq_u8(vld1q_u8(pa + i + 16), vld1q_u8(pb + i + 16));
        uint8x16_t d2 = veorq_u8(vld1q_u8(pa + i + 32), vld1q_u8(pb + i + 32));
        uint8x16_t d3 = veorq_u8(vld1q_u8(pa + i + 48), vld1q_u8(pb + i + 48));
        uint8x16_t any = vorrq_u8(vorrq_u8(d0, d1), vorrq_u8(d2, d3));
        if (vmaxvq_u8(any) != 0) {
            uint8x16_t z = vdupq_n_u8(0);
            if (vmaxvq_u8(d0) != 0) return memops_neon_diff_at(pa + i, pb + i, vceqq_u8(d0, z));
            if (vmaxvq_u8(d1) != 0) return memops_neon_diff_at(pa + i + 16, pb + i + 16, vceqq_u8(d1, z));
            if (vmaxvq_u8(d2) != 0) return memops_neon_diff_at(pa + i + 32, pb + i + 32, vceqq_u8(d2, z));
            return memops_neon_diff_at(pa + i + 48, pb + i + 48, vceqq_u8(d3, z));
        }
    }
    for (; i + 16 <= n; i += 16) {
        uint8x16_t d = veorq_u8(vld1q_u8(pa + i), vld1q_u8(pb + i));
        if (vmaxvq_u8(d) != 0) {
            return memops_neon_diff_at(pa + i, pb + i, vceqq_u8(d, vdupq_n_u8(0)));
        }
    }
    if (i < n) {
        size_t off = n - 16;
        uint8x16_t d = veorq_u8(vld1q_u8(pa + off), vld1q_u8(pb + off));
        if (vmaxvq_u8(d) != 0) {
            return memops_neon_diff_at(pa + off, pb + off, vceqq_u8(d, vdupq_n_u8(0)));
        }
    }
    return 0;
}

const char *keel_rt_memops_simd_impl_name(void) {
    return "neon";
}

#endif

#endif /* !defined(__wasm__) */
