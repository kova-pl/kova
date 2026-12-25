#include "rt_memchr_simd.h"

#if defined(__wasm__) || (!defined(__x86_64__) && !defined(_M_X64) && !defined(__aarch64__) && !defined(_M_ARM64))

int64_t kova_rt_memchr(uint8_t n, const uint8_t* d, size_t l) { (void)n; (void)d; (void)l; return KOVA_MEMCHR_UNAVAILABLE; }
int64_t kova_rt_memchr2(uint8_t a, uint8_t b, const uint8_t* d, size_t l) { (void)a; (void)b; (void)d; (void)l; return KOVA_MEMCHR_UNAVAILABLE; }
int64_t kova_rt_memchr3(uint8_t a, uint8_t b, uint8_t c, const uint8_t* d, size_t l) { (void)a; (void)b; (void)c; (void)d; (void)l; return KOVA_MEMCHR_UNAVAILABLE; }
int64_t kova_rt_memrchr(uint8_t n, const uint8_t* d, size_t l) { (void)n; (void)d; (void)l; return KOVA_MEMCHR_UNAVAILABLE; }
int64_t kova_rt_memchr_count(uint8_t n, const uint8_t* d, size_t l) { (void)n; (void)d; (void)l; return -1; }

#else /* Native x86_64 / ARM64 build */

#include "kova/runtime/rt_cpu_features.h"

#if defined(__x86_64__) || defined(_M_X64)
#include <immintrin.h>
#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
static inline unsigned ctz32(uint32_t m) { unsigned long i = 0; _BitScanForward(&i, m); return (unsigned)i; }
static inline unsigned msb32(uint32_t m) { unsigned long i = 0; _BitScanReverse(&i, m); return (unsigned)i; }
#else
static inline unsigned ctz32(uint32_t m) { return (unsigned)__builtin_ctz(m); }
static inline unsigned msb32(uint32_t m) { return 31u - (unsigned)__builtin_clz(m); }
#endif

#if defined(__GNUC__) || defined(__clang__)
#define KOVA_X86_AVX2_ATTR __attribute__((target("avx2")))
#else
#define KOVA_X86_AVX2_ATTR
#endif

#define KOVA_LD256(p) _mm256_loadu_si256((const void*)(p))
#define KOVA_LD128(p) _mm_loadu_si128((const void*)(p))
#define KOVA_AVX2_CMP1(b) _mm256_cmpeq_epi8((b), v1)
#define KOVA_AVX2_CMP2(b) _mm256_or_si256(_mm256_cmpeq_epi8((b), v1), _mm256_cmpeq_epi8((b), v2))
#define KOVA_AVX2_CMP3(b) _mm256_or_si256(KOVA_AVX2_CMP2(b), _mm256_cmpeq_epi8((b), v3))
#define KOVA_SSE2_CMP1(b) _mm_cmpeq_epi8((b), v1)
#define KOVA_SSE2_CMP2(b) _mm_or_si128(_mm_cmpeq_epi8((b), v1), _mm_cmpeq_epi8((b), v2))
#define KOVA_SSE2_CMP3(b) _mm_or_si128(KOVA_SSE2_CMP2(b), _mm_cmpeq_epi8((b), v3))

#define KOVA_AVX2_SCAN_BODY(CMP_EXPR, SCALAR_EXPR) \
    size_t i = 0; \
    for (; i + 128 <= len; i += 128) { \
        __m256i b0 = KOVA_LD256(data + i); \
        __m256i b1 = KOVA_LD256(data + i + 32); \
        __m256i b2 = KOVA_LD256(data + i + 64); \
        __m256i b3 = KOVA_LD256(data + i + 96); \
        __m256i c0 = CMP_EXPR(b0); \
        __m256i c1 = CMP_EXPR(b1); \
        __m256i c2 = CMP_EXPR(b2); \
        __m256i c3 = CMP_EXPR(b3); \
        if (_mm256_movemask_epi8(_mm256_or_si256(_mm256_or_si256(c0, c1), _mm256_or_si256(c2, c3)))) { \
            uint32_t m = (uint32_t)_mm256_movemask_epi8(c0); if (m) return (int64_t)(i + ctz32(m)); \
            m = (uint32_t)_mm256_movemask_epi8(c1); if (m) return (int64_t)(i + 32u + ctz32(m)); \
            m = (uint32_t)_mm256_movemask_epi8(c2); if (m) return (int64_t)(i + 64u + ctz32(m)); \
            return (int64_t)(i + 96u + ctz32((uint32_t)_mm256_movemask_epi8(c3))); \
        } \
    } \
    for (; i + 32 <= len; i += 32) { \
        __m256i blk = KOVA_LD256(data + i); \
        uint32_t m = (uint32_t)_mm256_movemask_epi8(CMP_EXPR(blk)); \
        if (m) return (int64_t)(i + ctz32(m)); \
    } \
    if (i < len && len >= 32) { \
        __m256i blk = KOVA_LD256(data + len - 32); \
        uint32_t m = (uint32_t)_mm256_movemask_epi8(CMP_EXPR(blk)); \
        return m ? (int64_t)(len - 32 + ctz32(m)) : KOVA_MEMCHR_NOT_FOUND; \
    } \
    for (; i < len; ++i) { uint8_t b = data[i]; if (SCALAR_EXPR) return (int64_t)i; } \
    return KOVA_MEMCHR_NOT_FOUND

KOVA_X86_AVX2_ATTR
static int64_t memchr_avx2(uint8_t n1, const uint8_t* data, size_t len) {
    const __m256i v1 = _mm256_set1_epi8((char)n1);
    KOVA_AVX2_SCAN_BODY(KOVA_AVX2_CMP1, b == n1);
}

KOVA_X86_AVX2_ATTR
static int64_t memchr2_avx2(uint8_t n1, uint8_t n2, const uint8_t* data, size_t len) {
    const __m256i v1 = _mm256_set1_epi8((char)n1), v2 = _mm256_set1_epi8((char)n2);
    KOVA_AVX2_SCAN_BODY(KOVA_AVX2_CMP2, b == n1 || b == n2);
}

KOVA_X86_AVX2_ATTR
static int64_t memchr3_avx2(uint8_t n1, uint8_t n2, uint8_t n3, const uint8_t* data, size_t len) {
    const __m256i v1 = _mm256_set1_epi8((char)n1), v2 = _mm256_set1_epi8((char)n2), v3 = _mm256_set1_epi8((char)n3);
    KOVA_AVX2_SCAN_BODY(KOVA_AVX2_CMP3, b == n1 || b == n2 || b == n3);
}

KOVA_X86_AVX2_ATTR
static int64_t memrchr_avx2(uint8_t needle, const uint8_t* data, size_t len) {
    const __m256i v1 = _mm256_set1_epi8((char)needle);
    size_t i = len;
    while (i >= 128) {
        i -= 128;
        __m256i c0 = KOVA_AVX2_CMP1(KOVA_LD256(data + i));
        __m256i c1 = KOVA_AVX2_CMP1(KOVA_LD256(data + i + 32));
        __m256i c2 = KOVA_AVX2_CMP1(KOVA_LD256(data + i + 64));
        __m256i c3 = KOVA_AVX2_CMP1(KOVA_LD256(data + i + 96));
        if (_mm256_movemask_epi8(_mm256_or_si256(_mm256_or_si256(c0, c1), _mm256_or_si256(c2, c3)))) {
            uint32_t m = (uint32_t)_mm256_movemask_epi8(c3); if (m) return (int64_t)(i + 96u + msb32(m));
            m = (uint32_t)_mm256_movemask_epi8(c2); if (m) return (int64_t)(i + 64u + msb32(m));
            m = (uint32_t)_mm256_movemask_epi8(c1); if (m) return (int64_t)(i + 32u + msb32(m));
            return (int64_t)(i + msb32((uint32_t)_mm256_movemask_epi8(c0)));
        }
    }
    while (i >= 32) {
        i -= 32;
        uint32_t m = (uint32_t)_mm256_movemask_epi8(KOVA_AVX2_CMP1(KOVA_LD256(data + i)));
        if (m) return (int64_t)(i + msb32(m));
    }
    if (i > 0 && len >= 32) {
        uint32_t m = (uint32_t)_mm256_movemask_epi8(KOVA_AVX2_CMP1(KOVA_LD256(data)));
        return m ? (int64_t)msb32(m) : KOVA_MEMCHR_NOT_FOUND;
    }
    while (i > 0) if (data[--i] == needle) return (int64_t)i;
    return KOVA_MEMCHR_NOT_FOUND;
}

KOVA_X86_AVX2_ATTR
static uint64_t hsum256_u8(__m256i acc) {
    __m256i sad = _mm256_sad_epu8(acc, _mm256_setzero_si256());
    __m128i sum = _mm_add_epi64(_mm256_castsi256_si128(sad), _mm256_extracti128_si256(sad, 1));
    return (uint64_t)_mm_cvtsi128_si64(sum) + (uint64_t)_mm_cvtsi128_si64(_mm_srli_si128(sum, 8));
}

KOVA_X86_AVX2_ATTR
static int64_t memchr_count_avx2(uint8_t needle, const uint8_t* data, size_t len) {
    const __m256i v1 = _mm256_set1_epi8((char)needle);
    uint64_t total = 0;
    size_t i = 0;
    while (i + 128 <= len) {
        __m256i a0 = _mm256_setzero_si256(), a1 = a0, a2 = a0, a3 = a0;
        size_t chunks = (len - i) / 128;
        if (chunks > 240) chunks = 240;
        for (size_t c = 0; c < chunks; ++c, i += 128) {
            a0 = _mm256_sub_epi8(a0, KOVA_AVX2_CMP1(KOVA_LD256(data + i)));
            a1 = _mm256_sub_epi8(a1, KOVA_AVX2_CMP1(KOVA_LD256(data + i + 32)));
            a2 = _mm256_sub_epi8(a2, KOVA_AVX2_CMP1(KOVA_LD256(data + i + 64)));
            a3 = _mm256_sub_epi8(a3, KOVA_AVX2_CMP1(KOVA_LD256(data + i + 96)));
        }
        total += hsum256_u8(a0) + hsum256_u8(a1) + hsum256_u8(a2) + hsum256_u8(a3);
    }
    __m256i rem = _mm256_setzero_si256();
    for (; i + 32 <= len; i += 32) rem = _mm256_sub_epi8(rem, KOVA_AVX2_CMP1(KOVA_LD256(data + i)));
    total += hsum256_u8(rem);
    for (; i < len; ++i) total += (uint64_t)(data[i] == needle);
    return (int64_t)total;
}

#define KOVA_SSE2_SCAN_BODY(CMP_EXPR, SCALAR_EXPR) \
    size_t i = 0; \
    for (; i + 16 <= len; i += 16) { \
        __m128i blk = KOVA_LD128(data + i); \
        uint32_t m = (uint32_t)_mm_movemask_epi8(CMP_EXPR(blk)); \
        if (m) return (int64_t)(i + ctz32(m)); \
    } \
    for (; i < len; ++i) { uint8_t b = data[i]; if (SCALAR_EXPR) return (int64_t)i; } \
    return KOVA_MEMCHR_NOT_FOUND

static int64_t memchr_sse2(uint8_t n1, const uint8_t* data, size_t len) {
    const __m128i v1 = _mm_set1_epi8((char)n1);
    KOVA_SSE2_SCAN_BODY(KOVA_SSE2_CMP1, b == n1);
}
static int64_t memchr2_sse2(uint8_t n1, uint8_t n2, const uint8_t* data, size_t len) {
    const __m128i v1 = _mm_set1_epi8((char)n1), v2 = _mm_set1_epi8((char)n2);
    KOVA_SSE2_SCAN_BODY(KOVA_SSE2_CMP2, b == n1 || b == n2);
}
static int64_t memchr3_sse2(uint8_t n1, uint8_t n2, uint8_t n3, const uint8_t* data, size_t len) {
    const __m128i v1 = _mm_set1_epi8((char)n1), v2 = _mm_set1_epi8((char)n2), v3 = _mm_set1_epi8((char)n3);
    KOVA_SSE2_SCAN_BODY(KOVA_SSE2_CMP3, b == n1 || b == n2 || b == n3);
}
static int64_t memrchr_sse2(uint8_t needle, const uint8_t* data, size_t len) {
    const __m128i v1 = _mm_set1_epi8((char)needle);
    size_t i = len;
    while (i >= 16) {
        i -= 16;
        uint32_t m = (uint32_t)_mm_movemask_epi8(KOVA_SSE2_CMP1(KOVA_LD128(data + i)));
        if (m) return (int64_t)(i + msb32(m));
    }
    while (i > 0) if (data[--i] == needle) return (int64_t)i;
    return KOVA_MEMCHR_NOT_FOUND;
}
static int64_t memchr_count_sse2(uint8_t needle, const uint8_t* data, size_t len) {
    const __m128i v1 = _mm_set1_epi8((char)needle), z = _mm_setzero_si128();
    uint64_t total = 0;
    size_t i = 0;
    while (i + 16 <= len) {
        __m128i acc = z;
        size_t chunks = (len - i) / 16;
        if (chunks > 240) chunks = 240;
        for (size_t c = 0; c < chunks; ++c, i += 16) acc = _mm_sub_epi8(acc, KOVA_SSE2_CMP1(KOVA_LD128(data + i)));
        __m128i sad = _mm_sad_epu8(acc, z);
        total += (uint64_t)_mm_cvtsi128_si64(sad) + (uint64_t)_mm_cvtsi128_si64(_mm_srli_si128(sad, 8));
    }
    for (; i < len; ++i) total += (uint64_t)(data[i] == needle);
    return (int64_t)total;
}

int64_t kova_rt_memchr(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_X86_V3) ? memchr_avx2(n, d, l) : memchr_sse2(n, d, l);
}
int64_t kova_rt_memchr2(uint8_t a, uint8_t b, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_X86_V3) ? memchr2_avx2(a, b, d, l) : memchr2_sse2(a, b, d, l);
}
int64_t kova_rt_memchr3(uint8_t a, uint8_t b, uint8_t c, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_X86_V3) ? memchr3_avx2(a, b, c, d, l) : memchr3_sse2(a, b, c, d, l);
}
int64_t kova_rt_memrchr(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_X86_V3) ? memrchr_avx2(n, d, l) : memrchr_sse2(n, d, l);
}
int64_t kova_rt_memchr_count(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return 0;
    return (kova_cpu_features_mask() & KOVA_CPU_X86_V3) ? memchr_count_avx2(n, d, l) : memchr_count_sse2(n, d, l);
}

#elif defined(__aarch64__) || defined(_M_ARM64)
#if defined(_MSC_VER) && !defined(__clang__)
#include <arm64_neon.h>
#include <intrin.h>
static inline unsigned ctz64(uint64_t m) { unsigned long i = 0; _BitScanForward64(&i, m); return (unsigned)i; }
static inline unsigned clz64(uint64_t m) { unsigned long i = 0; _BitScanReverse64(&i, m); return 63u - (unsigned)i; }
#else
#include <arm_neon.h>
static inline unsigned ctz64(uint64_t m) { return (unsigned)__builtin_ctzll(m); }
static inline unsigned clz64(uint64_t m) { return (unsigned)__builtin_clzll(m); }
#endif

static inline uint64_t neon_mask4(uint8x16_t v) {
    return vget_lane_u64(vreinterpret_u64_u8(vshrn_n_u16(vreinterpretq_u16_u8(v), 4)), 0);
}
static inline unsigned neon_first(uint8x16_t v) { return ctz64(neon_mask4(v)) >> 2; }
static inline unsigned neon_last(uint8x16_t v) { return (63u - clz64(neon_mask4(v))) >> 2; }

#define KOVA_NEON_CMP1(b) vceqq_u8((b), v1)
#define KOVA_NEON_CMP2(b) vorrq_u8(vceqq_u8((b), v1), vceqq_u8((b), v2))
#define KOVA_NEON_CMP3(b) vorrq_u8(KOVA_NEON_CMP2(b), vceqq_u8((b), v3))
#define KOVA_NEON_SCAN_BODY(CMP_EXPR, SCALAR_EXPR) \
    size_t i = 0; \
    for (; i + 64 <= len; i += 64) { \
        uint8x16_t b0 = vld1q_u8(data + i), b1 = vld1q_u8(data + i + 16); \
        uint8x16_t b2 = vld1q_u8(data + i + 32), b3 = vld1q_u8(data + i + 48); \
        uint8x16_t c0 = CMP_EXPR(b0), c1 = CMP_EXPR(b1); \
        uint8x16_t c2 = CMP_EXPR(b2), c3 = CMP_EXPR(b3); \
        if (vmaxvq_u8(vorrq_u8(vorrq_u8(c0, c1), vorrq_u8(c2, c3)))) { \
            if (vmaxvq_u8(c0)) return (int64_t)(i + neon_first(c0)); \
            if (vmaxvq_u8(c1)) return (int64_t)(i + 16u + neon_first(c1)); \
            if (vmaxvq_u8(c2)) return (int64_t)(i + 32u + neon_first(c2)); \
            return (int64_t)(i + 48u + neon_first(c3)); \
        } \
    } \
    for (; i + 16 <= len; i += 16) { \
        uint8x16_t blk = vld1q_u8(data + i); \
        uint8x16_t c = CMP_EXPR(blk); \
        if (vmaxvq_u8(c)) return (int64_t)(i + neon_first(c)); \
    } \
    for (; i < len; ++i) { uint8_t b = data[i]; if (SCALAR_EXPR) return (int64_t)i; } \
    return KOVA_MEMCHR_NOT_FOUND

static int64_t memchr_neon(uint8_t n1, const uint8_t* data, size_t len) {
    uint8x16_t v1 = vdupq_n_u8(n1);
    KOVA_NEON_SCAN_BODY(KOVA_NEON_CMP1, b == n1);
}
static int64_t memchr2_neon(uint8_t n1, uint8_t n2, const uint8_t* data, size_t len) {
    uint8x16_t v1 = vdupq_n_u8(n1), v2 = vdupq_n_u8(n2);
    KOVA_NEON_SCAN_BODY(KOVA_NEON_CMP2, b == n1 || b == n2);
}
static int64_t memchr3_neon(uint8_t n1, uint8_t n2, uint8_t n3, const uint8_t* data, size_t len) {
    uint8x16_t v1 = vdupq_n_u8(n1), v2 = vdupq_n_u8(n2), v3 = vdupq_n_u8(n3);
    KOVA_NEON_SCAN_BODY(KOVA_NEON_CMP3, b == n1 || b == n2 || b == n3);
}
static int64_t memrchr_neon(uint8_t needle, const uint8_t* data, size_t len) {
    uint8x16_t v1 = vdupq_n_u8(needle);
    size_t i = len;
    while (i >= 64) {
        i -= 64;
        uint8x16_t c0 = KOVA_NEON_CMP1(vld1q_u8(data + i)), c1 = KOVA_NEON_CMP1(vld1q_u8(data + i + 16));
        uint8x16_t c2 = KOVA_NEON_CMP1(vld1q_u8(data + i + 32)), c3 = KOVA_NEON_CMP1(vld1q_u8(data + i + 48));
        if (vmaxvq_u8(vorrq_u8(vorrq_u8(c0, c1), vorrq_u8(c2, c3)))) {
            if (vmaxvq_u8(c3)) return (int64_t)(i + 48u + neon_last(c3));
            if (vmaxvq_u8(c2)) return (int64_t)(i + 32u + neon_last(c2));
            if (vmaxvq_u8(c1)) return (int64_t)(i + 16u + neon_last(c1));
            return (int64_t)(i + neon_last(c0));
        }
    }
    while (i >= 16) {
        i -= 16;
        uint8x16_t c = KOVA_NEON_CMP1(vld1q_u8(data + i));
        if (vmaxvq_u8(c)) return (int64_t)(i + neon_last(c));
    }
    while (i > 0) if (data[--i] == needle) return (int64_t)i;
    return KOVA_MEMCHR_NOT_FOUND;
}
static int64_t memchr_count_neon(uint8_t needle, const uint8_t* data, size_t len) {
    uint8x16_t v1 = vdupq_n_u8(needle);
    uint64_t total = 0;
    size_t i = 0;
    while (i + 64 <= len) {
        uint8x16_t a0 = vdupq_n_u8(0), a1 = a0, a2 = a0, a3 = a0;
        size_t chunks = (len - i) / 64;
        if (chunks > 240) chunks = 240;
        for (size_t c = 0; c < chunks; ++c, i += 64) {
            a0 = vsubq_u8(a0, KOVA_NEON_CMP1(vld1q_u8(data + i)));
            a1 = vsubq_u8(a1, KOVA_NEON_CMP1(vld1q_u8(data + i + 16)));
            a2 = vsubq_u8(a2, KOVA_NEON_CMP1(vld1q_u8(data + i + 32)));
            a3 = vsubq_u8(a3, KOVA_NEON_CMP1(vld1q_u8(data + i + 48)));
        }
        total += (uint64_t)vaddlvq_u8(a0) + (uint64_t)vaddlvq_u8(a1)
               + (uint64_t)vaddlvq_u8(a2) + (uint64_t)vaddlvq_u8(a3);
    }
    uint8x16_t rem = vdupq_n_u8(0);
    for (; i + 16 <= len; i += 16) rem = vsubq_u8(rem, KOVA_NEON_CMP1(vld1q_u8(data + i)));
    total += (uint64_t)vaddlvq_u8(rem);
    for (; i < len; ++i) total += (uint64_t)(data[i] == needle);
    return (int64_t)total;
}

int64_t kova_rt_memchr(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_ARM64_NEON) ? memchr_neon(n, d, l) : KOVA_MEMCHR_UNAVAILABLE;
}
int64_t kova_rt_memchr2(uint8_t a, uint8_t b, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_ARM64_NEON) ? memchr2_neon(a, b, d, l) : KOVA_MEMCHR_UNAVAILABLE;
}
int64_t kova_rt_memchr3(uint8_t a, uint8_t b, uint8_t c, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_ARM64_NEON) ? memchr3_neon(a, b, c, d, l) : KOVA_MEMCHR_UNAVAILABLE;
}
int64_t kova_rt_memrchr(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return KOVA_MEMCHR_NOT_FOUND;
    return (kova_cpu_features_mask() & KOVA_CPU_ARM64_NEON) ? memrchr_neon(n, d, l) : KOVA_MEMCHR_UNAVAILABLE;
}
int64_t kova_rt_memchr_count(uint8_t n, const uint8_t* d, size_t l) {
    if (l == 0 || !d) return 0;
    return (kova_cpu_features_mask() & KOVA_CPU_ARM64_NEON) ? memchr_count_neon(n, d, l) : -1;
}
#endif
#endif
