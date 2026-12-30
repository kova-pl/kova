#include "rt_memops_simd.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void *ref_memcpy(void *dst, const void *src, size_t n) {
    unsigned char *d = (unsigned char *)dst;
    const unsigned char *s = (const unsigned char *)src;
    for (size_t i = 0; i < n; ++i) d[i] = s[i];
    return dst;
}

static void *ref_memmove(void *dst, const void *src, size_t n) {
    unsigned char *d = (unsigned char *)dst;
    const unsigned char *s = (const unsigned char *)src;
    if (n == 0 || d == s) return dst;
    if ((uintptr_t)d < (uintptr_t)s) {
        for (size_t i = 0; i < n; ++i) d[i] = s[i];
    } else {
        for (size_t i = n; i > 0; --i) d[i - 1] = s[i - 1];
    }
    return dst;
}

static int ref_memcmp(const void *a, const void *b, size_t n) {
    const unsigned char *pa = (const unsigned char *)a;
    const unsigned char *pb = (const unsigned char *)b;
    for (size_t i = 0; i < n; ++i) {
        if (pa[i] != pb[i]) return (int)pa[i] - (int)pb[i];
    }
    return 0;
}

static int sign3(int x) { return (x > 0) - (x < 0); }

static uint8_t pattern_byte(size_t i, uint32_t seed) {
    uint32_t x = (uint32_t)(i * 1103515245u + seed * 12345u + 0x9e3779b9u);
    return (uint8_t)((x >> 16) ^ (x >> 8) ^ i);
}

static void fill_canary(uint8_t *buf, size_t total, uint8_t fill) {
    memset(buf, fill, total);
}

static int check_canary(const uint8_t *buf, size_t start, size_t end, uint8_t fill) {
    for (size_t i = start; i < end; ++i) {
        if (buf[i] != fill) {
            fprintf(stderr, "CANARY CORRUPTED at index %zu: got 0x%02x expected 0x%02x\n",
                    i, buf[i], fill);
            return 0;
        }
    }
    return 1;
}

static int test_zero_len_null(void) {
    if (keel_rt_memcpy_fast(NULL, NULL, 0) != NULL) return 0;
    if (keel_rt_memmove_fast(NULL, NULL, 0) != NULL) return 0;
    if (keel_rt_memcmp_fast(NULL, NULL, 0) != 0) return 0;
    uint8_t dummy = 42;
    if (keel_rt_memcpy_fast(&dummy, NULL, 0) != &dummy) return 0;
    if (keel_rt_memmove_fast(&dummy, NULL, 0) != &dummy) return 0;
    if (keel_rt_memmove_fast(&dummy, &dummy, 1) != &dummy) return 0;
    if (dummy != 42) return 0;
    return 1;
}

static int test_memcpy_alignments_and_sizes(void) {
    enum { GUARD = 64, MAX_ALIGN = 64, MAX_SIZE = 65536 };
    const size_t total = GUARD + MAX_ALIGN + MAX_SIZE + GUARD;
    uint8_t *src = (uint8_t *)malloc(total);
    uint8_t *dst = (uint8_t *)malloc(total);
    uint8_t *exp = (uint8_t *)malloc(MAX_SIZE);
    if (!src || !dst || !exp) {
        free(src); free(dst); free(exp);
        return 0;
    }

    const size_t extra_sizes[] = {
        511, 512, 513, 514, 515,
        1023, 1024, 1025, 1026, 1027,
        4095, 4096, 4097, 4098, 4099,
        65536
    };
    const size_t n_extra = sizeof(extra_sizes) / sizeof(extra_sizes[0]);

    /* Full alignment matrix 0..63 x 0..63 across key sizes. */
    const size_t matrix_sizes[] = { 0, 1, 2, 3, 4, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 95, 127, 128, 129, 255, 256, 1025 };
    const size_t n_matrix = sizeof(matrix_sizes) / sizeof(matrix_sizes[0]);

    for (size_t si = 0; si < n_matrix; ++si) {
        const size_t sz = matrix_sizes[si];
        for (size_t da = 0; da < MAX_ALIGN; ++da) {
            for (size_t sa = 0; sa < MAX_ALIGN; ++sa) {
                uint8_t *s = src + GUARD + sa;
                uint8_t *d = dst + GUARD + da;
                for (size_t i = 0; i < sz; ++i) s[i] = pattern_byte(i, (uint32_t)(si * 97 + sa * 13 + da));
                ref_memcpy(exp, s, sz);
                fill_canary(dst, total, 0xA5);
                void *ret = keel_rt_memcpy_fast(d, s, sz);
                if (ret != d ||
                    !check_canary(dst, 0, GUARD + da, 0xA5) ||
                    !check_canary(dst, GUARD + da + sz, total, 0xA5) ||
                    (sz && memcmp(d, exp, sz) != 0)) {
                    fprintf(stderr, "memcpy FAIL sz=%zu da=%zu sa=%zu\n", sz, da, sa);
                    free(src); free(dst); free(exp);
                    return 0;
                }
            }
        }
    }

    /* Every size 0..256 plus boundary sizes across diverse alignments. */
    for (size_t sz = 0; sz <= 256 + n_extra; ++sz) {
        size_t n = (sz <= 256) ? sz : extra_sizes[sz - 257];
        for (size_t a = 0; a < 16; ++a) {
            size_t da = (a * 7) & 63u;
            size_t sa = (a * 11 + 3) & 63u;
            uint8_t *s = src + GUARD + sa;
            uint8_t *d = dst + GUARD + da;
            for (size_t i = 0; i < n; ++i) s[i] = pattern_byte(i, (uint32_t)(n + a * 31));
            fill_canary(dst, total, 0x5A);
            void *ret = keel_rt_memcpy_fast(d, s, n);
            if (ret != d ||
                !check_canary(dst, 0, GUARD + da, 0x5A) ||
                !check_canary(dst, GUARD + da + n, total, 0x5A) ||
                (n && memcmp(d, s, n) != 0)) {
                fprintf(stderr, "memcpy boundary FAIL n=%zu da=%zu sa=%zu\n", n, da, sa);
                free(src); free(dst); free(exp);
                return 0;
            }
        }
    }

    free(src); free(dst); free(exp);
    return 1;
}

static int test_memmove_overlaps(void) {
    enum { GUARD = 192, MAX_SIZE = 4096 };
    const size_t total = GUARD + MAX_SIZE + GUARD;
    uint8_t *buf = (uint8_t *)malloc(total);
    uint8_t *ref = (uint8_t *)malloc(total);
    if (!buf || !ref) {
        free(buf); free(ref);
        return 0;
    }

    const size_t sizes[] = {
        0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 16, 17,
        31, 32, 33, 47, 48, 63, 64, 65, 66, 79, 80,
        95, 96, 100, 127, 128, 129, 159, 160, 191, 192,
        255, 256, 257, 511, 512, 513, 4096
    };
    const size_t n_sizes = sizeof(sizes) / sizeof(sizes[0]);

    for (size_t si = 0; si < n_sizes; ++si) {
        const size_t n = sizes[si];
        for (int delta = -128; delta <= 128; ++delta) {
            size_t base_off = GUARD;
            /* Shift base_off across 0..63 alignments to catch head/tail alignment bugs. */
            if (delta != 0 && (delta >= -8 && delta <= 8)) {
                for (size_t align = 0; align < 64; ++align) {
                    size_t s_off = (base_off - 32) + align;
                    size_t d_off = (size_t)((ptrdiff_t)s_off + delta);
                    if (d_off < 16 || d_off + n + 16 > total || s_off + n + 16 > total) continue;
                    for (size_t i = 0; i < total; ++i) buf[i] = ref[i] = pattern_byte(i, (uint32_t)(n * 17 + align));
                    ref_memmove(ref + d_off, ref + s_off, n);
                    void *ret = keel_rt_memmove_fast(buf + d_off, buf + s_off, n);
                    if (ret != buf + d_off || memcmp(buf, ref, total) != 0) {
                        fprintf(stderr, "memmove FAIL n=%zu delta=%d align=%zu\n", n, delta, align);
                        free(buf); free(ref);
                        return 0;
                    }
                }
            } else {
                size_t s_off = base_off;
                size_t d_off = (size_t)((ptrdiff_t)s_off + delta);
                for (size_t i = 0; i < total; ++i) buf[i] = ref[i] = pattern_byte(i, (uint32_t)(n * 19 + (delta + 200)));
                ref_memmove(ref + d_off, ref + s_off, n);
                void *ret = keel_rt_memmove_fast(buf + d_off, buf + s_off, n);
                if (ret != buf + d_off || memcmp(buf, ref, total) != 0) {
                    fprintf(stderr, "memmove FAIL n=%zu delta=%d\n", n, delta);
                    free(buf); free(ref);
                    return 0;
                }
            }
        }
    }

    /* Large overlap around n/2 and n-1. */
    const size_t large_n = 65536;
    const size_t large_total = large_n + 4096;
    uint8_t *lbuf = (uint8_t *)malloc(large_total);
    uint8_t *lref = (uint8_t *)malloc(large_total);
    if (!lbuf || !lref) {
        free(lbuf); free(lref); free(buf); free(ref);
        return 0;
    }
    const ptrdiff_t large_deltas[] = { -1023, -129, -65, -64, -63, -1, 0, 1, 63, 64, 65, 129, 1023 };
    for (size_t i = 0; i < sizeof(large_deltas) / sizeof(large_deltas[0]); ++i) {
        ptrdiff_t delta = large_deltas[i];
        size_t s_off = 2048;
        size_t d_off = (size_t)((ptrdiff_t)s_off + delta);
        for (size_t j = 0; j < large_total; ++j) lbuf[j] = lref[j] = pattern_byte(j, (uint32_t)(i + 77));
        ref_memmove(lref + d_off, lref + s_off, large_n);
        if (keel_rt_memmove_fast(lbuf + d_off, lbuf + s_off, large_n) != lbuf + d_off ||
            memcmp(lbuf, lref, large_total) != 0) {
            fprintf(stderr, "memmove large FAIL delta=%td\n", delta);
            free(lbuf); free(lref); free(buf); free(ref);
            return 0;
        }
    }

    free(lbuf); free(lref); free(buf); free(ref);
    return 1;
}

static int test_memcmp_exhaustive(void) {
    enum { GUARD = 64, MAX_ALIGN = 64, MAX_SIZE = 4099 };
    const size_t total = GUARD + MAX_ALIGN + MAX_SIZE + GUARD;
    uint8_t *a = (uint8_t *)malloc(total);
    uint8_t *b = (uint8_t *)malloc(total);
    if (!a || !b) {
        free(a); free(b);
        return 0;
    }

    /* Check equal buffers and every single differing position for sizes 0..256. */
    for (size_t n = 0; n <= 256; ++n) {
        size_t aa = n & 63u;
        size_t ba = (n * 5 + 7) & 63u;
        uint8_t *pa = a + GUARD + aa;
        uint8_t *pb = b + GUARD + ba;
        /* Distinct sentinel bytes outside [0, n) to detect 1-byte over-read. */
        fill_canary(a, total, 0x11);
        fill_canary(b, total, 0xEE);
        for (size_t i = 0; i < n; ++i) pa[i] = pb[i] = pattern_byte(i, (uint32_t)(n + 3));
        if (keel_rt_memcmp_fast(pa, pb, n) != 0) {
            fprintf(stderr, "memcmp eq FAIL n=%zu aa=%zu ba=%zu\n", n, aa, ba);
            free(a); free(b);
            return 0;
        }
        for (size_t pos = 0; pos < n; ++pos) {
            uint8_t orig = pa[pos];
            /* Test signedness boundaries and both directions. */
            const uint8_t pairs[][2] = {
                { 0x00, 0xFF }, { 0xFF, 0x00 },
                { 0x7F, 0x80 }, { 0x80, 0x7F },
                { 0x01, 0x02 }, { 0xFE, 0xFD },
            };
            for (size_t p = 0; p < sizeof(pairs) / sizeof(pairs[0]); ++p) {
                pa[pos] = pairs[p][0];
                pb[pos] = pairs[p][1];
                int got = keel_rt_memcmp_fast(pa, pb, n);
                int exp = ref_memcmp(pa, pb, n);
                if (sign3(got) != sign3(exp)) {
                    fprintf(stderr, "memcmp FAIL n=%zu pos=%zu a=0x%02x b=0x%02x got=%d exp=%d\n",
                            n, pos, pairs[p][0], pairs[p][1], got, exp);
                    free(a); free(b);
                    return 0;
                }
            }
            /* Also ensure a later mismatch never overrides an earlier mismatch. */
            if (pos + 1 < n) {
                uint8_t next_orig = pa[pos + 1];
                pa[pos] = 0x10; pb[pos] = 0x20;
                pa[pos + 1] = 0xFF; pb[pos + 1] = 0x00;
                int got = keel_rt_memcmp_fast(pa, pb, n);
                if (sign3(got) != -1) {
                    fprintf(stderr, "memcmp order FAIL n=%zu pos=%zu got=%d\n", n, pos, got);
                    free(a); free(b);
                    return 0;
                }
                pa[pos + 1] = pb[pos + 1] = next_orig;
            }
            pa[pos] = pb[pos] = orig;
        }
    }

    /* Boundary sizes with mismatches at head, middle, and tail across alignments. */
    const size_t b_sizes[] = { 511, 512, 513, 1023, 1024, 1025, 4095, 4096, 4097, 4099 };
    for (size_t si = 0; si < sizeof(b_sizes) / sizeof(b_sizes[0]); ++si) {
        size_t n = b_sizes[si];
        for (size_t al = 0; al < 64; al += 7) {
            uint8_t *pa = a + GUARD + al;
            uint8_t *pb = b + GUARD + ((al + 13) & 63u);
            fill_canary(a, total, 0x22);
            fill_canary(b, total, 0xDD);
            for (size_t i = 0; i < n; ++i) pa[i] = pb[i] = pattern_byte(i, (uint32_t)(si * 41 + al));
            if (keel_rt_memcmp_fast(pa, pb, n) != 0) {
                fprintf(stderr, "memcmp large eq FAIL n=%zu al=%zu\n", n, al);
                free(a); free(b);
                return 0;
            }
            const size_t positions[] = { 0, 1, 15, 16, 31, 32, 63, 64, 127, 128, n / 2, n - 33, n - 32, n - 17, n - 16, n - 2, n - 1 };
            for (size_t pi = 0; pi < sizeof(positions) / sizeof(positions[0]); ++pi) {
                size_t pos = positions[pi];
                if (pos >= n) continue;
                uint8_t orig = pa[pos];
                pa[pos] = 0x7F; pb[pos] = 0x80;
                if (sign3(keel_rt_memcmp_fast(pa, pb, n)) != -1) {
                    fprintf(stderr, "memcmp large lt FAIL n=%zu pos=%zu al=%zu\n", n, pos, al);
                    free(a); free(b);
                    return 0;
                }
                pa[pos] = 0x80; pb[pos] = 0x7F;
                if (sign3(keel_rt_memcmp_fast(pa, pb, n)) != 1) {
                    fprintf(stderr, "memcmp large gt FAIL n=%zu pos=%zu al=%zu\n", n, pos, al);
                    free(a); free(b);
                    return 0;
                }
                pa[pos] = pb[pos] = orig;
            }
        }
    }

    free(a); free(b);
    return 1;
}

int main(void) {
    const char *impl = keel_rt_memops_simd_impl_name();
    if (!impl || !impl[0]) {
        fprintf(stderr, "keel_rt_memops_simd_impl_name returned empty\n");
        return 1;
    }
    if (!test_zero_len_null()) {
        fprintf(stderr, "test_zero_len_null failed\n");
        return 1;
    }
    if (!test_memcpy_alignments_and_sizes()) {
        fprintf(stderr, "test_memcpy_alignments_and_sizes failed\n");
        return 1;
    }
    if (!test_memmove_overlaps()) {
        fprintf(stderr, "test_memmove_overlaps failed\n");
        return 1;
    }
    if (!test_memcmp_exhaustive()) {
        fprintf(stderr, "test_memcmp_exhaustive failed\n");
        return 1;
    }
    printf("PASS test_rt_memops_simd (impl=%s)\n", impl);
    return 0;
}
