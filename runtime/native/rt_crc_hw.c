#include "rt_crc_hw.h"

#if defined(__wasm__)

/* Freestanding Wasm stub: zero table bloat, delegates to pure-Kova fallback. */
int32_t kova_rt_crc32c_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out) {
    (void)remainder;
    (void)data;
    (void)len;
    (void)out;
    return KOVA_CRC_UNAVAILABLE;
}

int32_t kova_rt_crc32_ieee_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out) {
    (void)remainder;
    (void)data;
    (void)len;
    (void)out;
    return KOVA_CRC_UNAVAILABLE;
}

#else /* Native host build */

#include <stdbool.h>
#include <string.h>
#include "kova/runtime/rt_cpu_features.h"

#if defined(_WIN32)
#include <windows.h>
#else
#include <pthread.h>
#endif

#if defined(__x86_64__) || defined(_M_X64)
#include <immintrin.h>
#if defined(_MSC_VER)
#include <intrin.h>
#else
#include <cpuid.h>
#endif
#elif defined(__aarch64__) || defined(_M_ARM64)
#if defined(_MSC_VER)
#include <intrin.h>
#else
#include <arm_acle.h>
#endif
#endif

#define KOVA_CRC32_IEEE_POLY     0xedb88320u
#define KOVA_CRC32C_POLY         0x82f63b78u
#define KOVA_CRC_STRIPE_LEN      1024u
#define KOVA_CRC_MID_STRIPE_LEN  256u

static inline uint32_t load_le32(const uint8_t* p) {
    return (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
}

static inline uint64_t load_le64(const uint8_t* p) {
    return (uint64_t)load_le32(p) | ((uint64_t)load_le32(p + 4) << 32);
}

/* ========================================================================== */
/* Slicing-by-8 Portable Tables + GF(2) Combine Matrices (initialized once)   */
/* ========================================================================== */

static uint32_t g_ieee_sb8[8][256];
static uint32_t g_crc32c_sb8[8][256];

/* GF(2) operator matrices for multiplying a reflected 32-bit CRC remainder by
 * x^(8 * KOVA_CRC_STRIPE_LEN) mod P (used for 3-way parallel hardware CRC). */
static uint32_t g_ieee_shift_1k[32];
static uint32_t g_crc32c_shift_1k[32];

static uint32_t gf2_matrix_times(const uint32_t mat[32], uint32_t vec) {
    uint32_t sum = 0;
    for (int i = 0; i < 32; ++i) {
        uint32_t mask = 0u - (vec & 1u);
        sum ^= mat[i] & mask;
        vec >>= 1;
    }
    return sum;
}

static void gf2_matrix_square(uint32_t square[32], const uint32_t mat[32]) {
    for (int i = 0; i < 32; ++i) {
        square[i] = gf2_matrix_times(mat, mat[i]);
    }
}

static void build_shift_matrix(uint32_t out_mat[32], uint32_t poly, size_t zero_bytes) {
    uint32_t odd[32];
    uint32_t even[32];
    odd[0] = poly;
    uint32_t row = 1u;
    for (int i = 1; i < 32; ++i) {
        odd[i] = row;
        row <<= 1;
    }
    /* Advance from 1 bit to 8 bits (1 byte): 3 squarings. */
    gf2_matrix_square(even, odd);   /* 2 bits */
    gf2_matrix_square(odd, even);   /* 4 bits */
    gf2_matrix_square(even, odd);   /* 8 bits = 1 byte */

    /* Identity matrix for accumulator. */
    uint32_t acc[32];
    for (int i = 0; i < 32; ++i) {
        acc[i] = 1u << i;
    }

    size_t len = zero_bytes;
    while (len != 0) {
        if (len & 1u) {
            uint32_t next[32];
            for (int i = 0; i < 32; ++i) {
                next[i] = gf2_matrix_times(even, acc[i]);
            }
            memcpy(acc, next, sizeof(acc));
        }
        len >>= 1;
        if (len != 0) {
            uint32_t sq[32];
            gf2_matrix_square(sq, even);
            memcpy(even, sq, sizeof(even));
        }
    }
    memcpy(out_mat, acc, sizeof(acc));
}

static void build_sb8_table(uint32_t table[8][256], uint32_t poly) {
    for (uint32_t i = 0; i < 256; ++i) {
        uint32_t c = i;
        for (int b = 0; b < 8; ++b) {
            c = (c & 1u) ? ((c >> 1) ^ poly) : (c >> 1);
        }
        table[0][i] = c;
    }
    for (uint32_t i = 0; i < 256; ++i) {
        uint32_t c = table[0][i];
        for (int t = 1; t < 8; ++t) {
            c = table[0][c & 0xffu] ^ (c >> 8);
            table[t][i] = c;
        }
    }
}

#if defined(__x86_64__) || defined(_M_X64)
static bool g_has_x86_sse42 = false;
static bool g_has_x86_pclmul = false;

static void detect_x86_crc_caps(void) {
    /* Respect KOVA_CPU_FEATURE_MASK / KOVA_CPU_MAX_LEVEL overrides. */
    uint64_t mask = kova_cpu_features_mask();
    if ((mask & KOVA_CPU_X86_V2) == 0) {
        g_has_x86_sse42 = false;
        g_has_x86_pclmul = false;
        return;
    }
    uint32_t regs[4] = {0, 0, 0, 0};
#if defined(_MSC_VER)
    int iv[4] = {0, 0, 0, 0};
    __cpuidex(iv, 1, 0);
    memcpy(regs, iv, sizeof(regs));
#else
    __cpuid_count(1, 0, regs[0], regs[1], regs[2], regs[3]);
#endif
    g_has_x86_sse42 = (regs[2] & (1u << 20)) != 0;
    bool has_sse41 = (regs[2] & (1u << 19)) != 0;
    bool has_pclmul = (regs[2] & (1u << 1)) != 0;
    g_has_x86_pclmul = has_sse41 && has_pclmul;
}
#endif

static void crc_tables_init_impl(void) {
    build_sb8_table(g_ieee_sb8, KOVA_CRC32_IEEE_POLY);
    build_sb8_table(g_crc32c_sb8, KOVA_CRC32C_POLY);
    build_shift_matrix(g_ieee_shift_1k, KOVA_CRC32_IEEE_POLY, KOVA_CRC_STRIPE_LEN);
    build_shift_matrix(g_crc32c_shift_1k, KOVA_CRC32C_POLY, KOVA_CRC_STRIPE_LEN);
#if defined(__x86_64__) || defined(_M_X64)
    detect_x86_crc_caps();
#endif
}

#if defined(_WIN32)
static INIT_ONCE g_crc_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK crc_once_cb(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once;
    (void)param;
    (void)ctx;
    crc_tables_init_impl();
    return TRUE;
}
static void ensure_crc_init(void) {
    InitOnceExecuteOnce(&g_crc_once, crc_once_cb, NULL, NULL);
}
#else
static pthread_once_t g_crc_once = PTHREAD_ONCE_INIT;
static void ensure_crc_init(void) {
    pthread_once(&g_crc_once, crc_tables_init_impl);
}
#endif

static uint32_t crc32_sb8_update(uint32_t crc, const uint8_t* p, size_t len,
    const uint32_t table[8][256]) {
    while (len >= 8) {
        uint32_t lo = load_le32(p) ^ crc;
        uint32_t hi = load_le32(p + 4);
        crc = table[7][lo & 0xffu]
            ^ table[6][(lo >> 8) & 0xffu]
            ^ table[5][(lo >> 16) & 0xffu]
            ^ table[4][lo >> 24]
            ^ table[3][hi & 0xffu]
            ^ table[2][(hi >> 8) & 0xffu]
            ^ table[1][(hi >> 16) & 0xffu]
            ^ table[0][hi >> 24];
        p += 8;
        len -= 8;
    }
    while (len > 0) {
        crc = (crc >> 8) ^ table[0][(crc ^ *p++) & 0xffu];
        --len;
    }
    return crc;
}

/* ========================================================================== */
/* ARM64 Hardware CRC32C & CRC32-IEEE (3-way parallel + GF(2) combine)        */
/* ========================================================================== */

#if defined(__aarch64__) || defined(_M_ARM64)

#if defined(__clang__)
#define KOVA_ARM64_CRC_ATTR __attribute__((target("crc")))
#elif defined(__GNUC__)
#define KOVA_ARM64_CRC_ATTR __attribute__((target("+crc")))
#else
#define KOVA_ARM64_CRC_ATTR
#endif

KOVA_ARM64_CRC_ATTR
static uint32_t crc32c_arm64_hw(uint32_t crc, const uint8_t* p, size_t len) {
    while (len >= 3 * KOVA_CRC_STRIPE_LEN) {
        uint32_t c0 = crc;
        uint32_t c1 = 0;
        uint32_t c2 = 0;
        const uint8_t* p0 = p;
        const uint8_t* p1 = p + KOVA_CRC_STRIPE_LEN;
        const uint8_t* p2 = p + 2 * KOVA_CRC_STRIPE_LEN;
        for (size_t i = 0; i < KOVA_CRC_STRIPE_LEN; i += 8) {
            c0 = __crc32cd(c0, load_le64(p0 + i));
            c1 = __crc32cd(c1, load_le64(p1 + i));
            c2 = __crc32cd(c2, load_le64(p2 + i));
        }
        uint32_t c01 = gf2_matrix_times(g_crc32c_shift_1k, c0) ^ c1;
        crc = gf2_matrix_times(g_crc32c_shift_1k, c01) ^ c2;
        p += 3 * KOVA_CRC_STRIPE_LEN;
        len -= 3 * KOVA_CRC_STRIPE_LEN;
    }
    while (len >= 8) {
        crc = __crc32cd(crc, load_le64(p));
        p += 8;
        len -= 8;
    }
    if (len >= 4) {
        crc = __crc32cw(crc, load_le32(p));
        p += 4;
        len -= 4;
    }
    if (len >= 2) {
        uint16_t v = (uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8);
        crc = __crc32ch(crc, v);
        p += 2;
        len -= 2;
    }
    if (len > 0) {
        crc = __crc32cb(crc, *p);
    }
    return crc;
}

KOVA_ARM64_CRC_ATTR
static uint32_t crc32_ieee_arm64_hw(uint32_t crc, const uint8_t* p, size_t len) {
    while (len >= 3 * KOVA_CRC_STRIPE_LEN) {
        uint32_t c0 = crc;
        uint32_t c1 = 0;
        uint32_t c2 = 0;
        const uint8_t* p0 = p;
        const uint8_t* p1 = p + KOVA_CRC_STRIPE_LEN;
        const uint8_t* p2 = p + 2 * KOVA_CRC_STRIPE_LEN;
        for (size_t i = 0; i < KOVA_CRC_STRIPE_LEN; i += 8) {
            c0 = __crc32d(c0, load_le64(p0 + i));
            c1 = __crc32d(c1, load_le64(p1 + i));
            c2 = __crc32d(c2, load_le64(p2 + i));
        }
        uint32_t c01 = gf2_matrix_times(g_ieee_shift_1k, c0) ^ c1;
        crc = gf2_matrix_times(g_ieee_shift_1k, c01) ^ c2;
        p += 3 * KOVA_CRC_STRIPE_LEN;
        len -= 3 * KOVA_CRC_STRIPE_LEN;
    }
    while (len >= 8) {
        crc = __crc32d(crc, load_le64(p));
        p += 8;
        len -= 8;
    }
    if (len >= 4) {
        crc = __crc32w(crc, load_le32(p));
        p += 4;
        len -= 4;
    }
    if (len >= 2) {
        uint16_t v = (uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8);
        crc = __crc32h(crc, v);
        p += 2;
        len -= 2;
    }
    if (len > 0) {
        crc = __crc32b(crc, *p);
    }
    return crc;
}

#endif /* ARM64 */

/* ========================================================================== */
/* x86_64 Hardware CRC32C (SSE4.2 / PCLMULQDQ) & CRC32-IEEE (PCLMULQDQ)       */
/* ========================================================================== */

#if defined(__x86_64__) || defined(_M_X64)

#if defined(__GNUC__) || defined(__clang__)
#define KOVA_X86_SSE42_ATTR        __attribute__((target("sse4.2")))
#define KOVA_X86_PCLMUL_ATTR       __attribute__((target("sse4.1,pclmul")))
#define KOVA_X86_SSE42_PCLMUL_ATTR __attribute__((target("sse4.2,pclmul")))
#else
#define KOVA_X86_SSE42_ATTR
#define KOVA_X86_PCLMUL_ATTR
#define KOVA_X86_SSE42_PCLMUL_ATTR
#endif

KOVA_X86_SSE42_PCLMUL_ATTR
static uint32_t crc32c_x86_sse42_pclmul(uint32_t crc, const uint8_t* p, size_t len) {
    /* Reflected GF(2) shift constants for CRC-32C:
     * low 64-bit lane = 2N-byte shift, high 64-bit lane = N-byte shift. */
    const __m128i k_1k = _mm_set_epi64x((long long)0x170076faULL, (long long)0xa51b6135ULL);
    const __m128i k_256 = _mm_set_epi64x((long long)0xb9e02b86ULL, (long long)0xdd7e3b0cULL);
    uint64_t acc = crc;

    while (len >= 3 * KOVA_CRC_STRIPE_LEN) {
        uint64_t c0 = acc;
        uint64_t c1 = 0;
        uint64_t c2 = 0;
        const uint8_t* p0 = p;
        const uint8_t* p1 = p + KOVA_CRC_STRIPE_LEN;
        const uint8_t* p2 = p + 2 * KOVA_CRC_STRIPE_LEN;
        for (size_t i = 0; i < KOVA_CRC_STRIPE_LEN; i += 8) {
            c0 = _mm_crc32_u64(c0, load_le64(p0 + i));
            c1 = _mm_crc32_u64(c1, load_le64(p1 + i));
            c2 = _mm_crc32_u64(c2, load_le64(p2 + i));
        }
        __m128i p0_prod = _mm_clmulepi64_si128(_mm_cvtsi64_si128((long long)c0), k_1k, 0x00);
        __m128i p1_prod = _mm_clmulepi64_si128(_mm_cvtsi64_si128((long long)c1), k_1k, 0x10);
        uint64_t combined = (uint64_t)_mm_cvtsi128_si64(_mm_xor_si128(p0_prod, p1_prod));
        acc = _mm_crc32_u64(0, combined) ^ c2;
        p += 3 * KOVA_CRC_STRIPE_LEN;
        len -= 3 * KOVA_CRC_STRIPE_LEN;
    }

    while (len >= 3 * KOVA_CRC_MID_STRIPE_LEN) {
        uint64_t c0 = acc;
        uint64_t c1 = 0;
        uint64_t c2 = 0;
        const uint8_t* p0 = p;
        const uint8_t* p1 = p + KOVA_CRC_MID_STRIPE_LEN;
        const uint8_t* p2 = p + 2 * KOVA_CRC_MID_STRIPE_LEN;
        for (size_t i = 0; i < KOVA_CRC_MID_STRIPE_LEN; i += 8) {
            c0 = _mm_crc32_u64(c0, load_le64(p0 + i));
            c1 = _mm_crc32_u64(c1, load_le64(p1 + i));
            c2 = _mm_crc32_u64(c2, load_le64(p2 + i));
        }
        __m128i p0_prod = _mm_clmulepi64_si128(_mm_cvtsi64_si128((long long)c0), k_256, 0x00);
        __m128i p1_prod = _mm_clmulepi64_si128(_mm_cvtsi64_si128((long long)c1), k_256, 0x10);
        uint64_t combined = (uint64_t)_mm_cvtsi128_si64(_mm_xor_si128(p0_prod, p1_prod));
        acc = _mm_crc32_u64(0, combined) ^ c2;
        p += 3 * KOVA_CRC_MID_STRIPE_LEN;
        len -= 3 * KOVA_CRC_MID_STRIPE_LEN;
    }

    while (len >= 8) {
        acc = _mm_crc32_u64(acc, load_le64(p));
        p += 8;
        len -= 8;
    }
    uint32_t rem = (uint32_t)acc;
    if (len >= 4) {
        rem = _mm_crc32_u32(rem, load_le32(p));
        p += 4;
        len -= 4;
    }
    while (len > 0) {
        rem = _mm_crc32_u8(rem, *p++);
        --len;
    }
    return rem;
}

KOVA_X86_SSE42_ATTR
static uint32_t crc32c_x86_sse42(uint32_t crc, const uint8_t* p, size_t len) {
    uint64_t acc = crc;
    while (len >= 3 * KOVA_CRC_STRIPE_LEN) {
        uint64_t c0 = acc;
        uint64_t c1 = 0;
        uint64_t c2 = 0;
        const uint8_t* p0 = p;
        const uint8_t* p1 = p + KOVA_CRC_STRIPE_LEN;
        const uint8_t* p2 = p + 2 * KOVA_CRC_STRIPE_LEN;
        for (size_t i = 0; i < KOVA_CRC_STRIPE_LEN; i += 8) {
            c0 = _mm_crc32_u64(c0, load_le64(p0 + i));
            c1 = _mm_crc32_u64(c1, load_le64(p1 + i));
            c2 = _mm_crc32_u64(c2, load_le64(p2 + i));
        }
        uint32_t c01 = gf2_matrix_times(g_crc32c_shift_1k, (uint32_t)c0) ^ (uint32_t)c1;
        acc = (uint64_t)(gf2_matrix_times(g_crc32c_shift_1k, c01) ^ (uint32_t)c2);
        p += 3 * KOVA_CRC_STRIPE_LEN;
        len -= 3 * KOVA_CRC_STRIPE_LEN;
    }
    while (len >= 8) {
        acc = _mm_crc32_u64(acc, load_le64(p));
        p += 8;
        len -= 8;
    }
    uint32_t rem = (uint32_t)acc;
    if (len >= 4) {
        rem = _mm_crc32_u32(rem, load_le32(p));
        p += 4;
        len -= 4;
    }
    while (len > 0) {
        rem = _mm_crc32_u8(rem, *p++);
        --len;
    }
    return rem;
}

KOVA_X86_PCLMUL_ATTR
static inline __m128i clmul_fold_step(__m128i v, __m128i k) {
    __m128i lo = _mm_clmulepi64_si128(v, k, 0x00);
    __m128i hi = _mm_clmulepi64_si128(v, k, 0x11);
    return _mm_xor_si128(lo, hi);
}

KOVA_X86_PCLMUL_ATTR
static uint32_t crc32_ieee_x86_pclmul(uint32_t crc, const uint8_t* p, size_t len) {
    if (len < 64) {
        return crc32_sb8_update(crc, p, len, g_ieee_sb8);
    }

    __m128i x0 = _mm_xor_si128(_mm_loadu_si128((const __m128i*)(p + 0)),
                               _mm_cvtsi32_si128((int)crc));
    __m128i x1 = _mm_loadu_si128((const __m128i*)(p + 16));
    __m128i x2 = _mm_loadu_si128((const __m128i*)(p + 32));
    __m128i x3 = _mm_loadu_si128((const __m128i*)(p + 48));
    p += 64;
    len -= 64;

    /* Reflected IEEE-802.3 folding constants:
     * k1 = bitrev(x^544 mod P) << 1, k2 = bitrev(x^480 mod P) << 1 */
    const __m128i k12 = _mm_set_epi64x((long long)0x1c6e41596ULL, (long long)0x154442bd4ULL);
    while (len >= 64) {
        x0 = _mm_xor_si128(clmul_fold_step(x0, k12), _mm_loadu_si128((const __m128i*)(p + 0)));
        x1 = _mm_xor_si128(clmul_fold_step(x1, k12), _mm_loadu_si128((const __m128i*)(p + 16)));
        x2 = _mm_xor_si128(clmul_fold_step(x2, k12), _mm_loadu_si128((const __m128i*)(p + 32)));
        x3 = _mm_xor_si128(clmul_fold_step(x3, k12), _mm_loadu_si128((const __m128i*)(p + 48)));
        p += 64;
        len -= 64;
    }

    /* Fold 4 x 128-bit lanes down to 1 x 128-bit:
     * k3 = bitrev(x^160 mod P) << 1, k4 = bitrev(x^96 mod P) << 1 */
    const __m128i k34 = _mm_set_epi64x((long long)0x0ccaa009eULL, (long long)0x1751997d0ULL);
    x1 = _mm_xor_si128(x1, clmul_fold_step(x0, k34));
    x2 = _mm_xor_si128(x2, clmul_fold_step(x1, k34));
    x3 = _mm_xor_si128(x3, clmul_fold_step(x2, k34));

    while (len >= 16) {
        x3 = _mm_xor_si128(clmul_fold_step(x3, k34), _mm_loadu_si128((const __m128i*)p));
        p += 16;
        len -= 16;
    }

    /* Fold 128 -> 96 bits using k4 (x^96) on low 64 bits XOR high 64 bits. */
    __m128i v96 = _mm_xor_si128(_mm_clmulepi64_si128(x3, k34, 0x10), _mm_srli_si128(x3, 8));

    /* Fold 96 -> 64 bits using k6 = bitrev(x^64 mod P) << 1 on low 32 bits XOR upper 64 bits. */
    const __m128i mask32 = _mm_set_epi32(0, 0, 0, -1);
    const __m128i k6 = _mm_set_epi64x(0, (long long)0x163cd6124ULL);
    __m128i v64 = _mm_xor_si128(
        _mm_clmulepi64_si128(_mm_and_si128(v96, mask32), k6, 0x00),
        _mm_srli_si128(v96, 4));

    /* Barrett reduction 64 -> 32 bits:
     * mu = 0x1f7011641, poly = 0x1db710641 */
    const __m128i barrett = _mm_set_epi64x((long long)0x1db710641ULL, (long long)0x1f7011641ULL);
    __m128i q = _mm_and_si128(
        _mm_clmulepi64_si128(_mm_and_si128(v64, mask32), barrett, 0x00),
        mask32);
    __m128i t2 = _mm_clmulepi64_si128(q, barrett, 0x10);
    uint32_t rem = (uint32_t)_mm_extract_epi32(_mm_xor_si128(v64, t2), 1);

    if (len > 0) {
        rem = crc32_sb8_update(rem, p, len, g_ieee_sb8);
    }
    return rem;
}

#endif /* x86_64 */

/* ========================================================================== */
/* Public Private-ABI Entry Points                                            */
/* ========================================================================== */

int32_t kova_rt_crc32c_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out) {
    if (!out || (len > 0 && !data)) return KOVA_CRC_INVALID;
    if (len == 0) {
        *out = remainder;
        return KOVA_CRC_OK;
    }
    ensure_crc_init();
#if defined(__aarch64__) || defined(_M_ARM64)
    if ((kova_cpu_features_mask() & KOVA_CPU_ARM64_CRC32) != 0) {
        *out = crc32c_arm64_hw(remainder, data, len);
        return KOVA_CRC_OK;
    }
#elif defined(__x86_64__) || defined(_M_X64)
    if (g_has_x86_sse42 && g_has_x86_pclmul) {
        *out = crc32c_x86_sse42_pclmul(remainder, data, len);
        return KOVA_CRC_OK;
    }
    if (g_has_x86_sse42) {
        *out = crc32c_x86_sse42(remainder, data, len);
        return KOVA_CRC_OK;
    }
#endif
    *out = crc32_sb8_update(remainder, data, len, g_crc32c_sb8);
    return KOVA_CRC_OK;
}

int32_t kova_rt_crc32_ieee_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out) {
    if (!out || (len > 0 && !data)) return KOVA_CRC_INVALID;
    if (len == 0) {
        *out = remainder;
        return KOVA_CRC_OK;
    }
    ensure_crc_init();
#if defined(__aarch64__) || defined(_M_ARM64)
    if ((kova_cpu_features_mask() & KOVA_CPU_ARM64_CRC32) != 0) {
        *out = crc32_ieee_arm64_hw(remainder, data, len);
        return KOVA_CRC_OK;
    }
#elif defined(__x86_64__) || defined(_M_X64)
    if (g_has_x86_pclmul) {
        *out = crc32_ieee_x86_pclmul(remainder, data, len);
        return KOVA_CRC_OK;
    }
#endif
    *out = crc32_sb8_update(remainder, data, len, g_ieee_sb8);
    return KOVA_CRC_OK;
}

#endif
