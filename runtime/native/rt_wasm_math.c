/* Binary64 libm subset for freestanding WebAssembly. */
/*
 * Polynomial coefficients and split constants from fdlibm (k_sin.c,
 * k_cos.c, e_rem_pio2.c, s_atan.c, e_exp.c). The log reconstruction uses the
 * identity described in fdlibm's e_log.c.
 * Copyright (C) 1993 by Sun Microsystems, Inc. All rights reserved.
 * Developed at SunSoft, a Sun Microsystems, Inc. business.
 * Permission to use, copy, modify, and distribute this software is freely
 * granted, provided that this notice is preserved.
 */
#include <float.h>
#include <stdint.h>

#pragma STDC FP_CONTRACT OFF

_Static_assert(FLT_RADIX == 2 && DBL_MANT_DIG == 53 && DBL_MAX_EXP == 1024 &&
               sizeof(double) == sizeof(uint64_t), "binary64 required");

#define PI 0x1.921fb54442d18p+1
#define INF __builtin_inf()
#define NAN_VALUE __builtin_nan("")
#define HIDDEN_BIT (UINT64_C(1) << 52)

typedef union {
    double number;
    uint64_t bits;
} binary64;

static uint64_t as_bits(double x) { return ((binary64){.number = x}).bits; }
static double from_bits(uint64_t x) { return ((binary64){.bits = x}).number; }

typedef struct {
    double hi;
    double lo;
} double_parts;

/* Dekker product residual for operands within the splitter's range. */
static double product_error(double x, double y, double product) {
    const double splitter = 0x1p27 + 1.0;
    const double xs = x * splitter, ys = y * splitter;
    const double xh = xs - (xs - x), xl = x - xh;
    const double yh = ys - (ys - y), yl = y - yh;
    return xl * yl - (((product - xh * yh) - xl * yh) - xh * yl);
}

/* FastTwoSum, with |a| >= |b| or a == 0. */
static double_parts renormalize(double a, double b) {
    const double hi = a + b;
    return (double_parts){hi, b - (hi - a)};
}

/* Public C fallbacks yield to definitions supplied by the application. */
__attribute__((weak)) double sqrt(double x) { return __builtin_sqrt(x); }
__attribute__((weak)) double floor(double x) { return __builtin_floor(x); }
__attribute__((weak)) double ceil(double x) { return __builtin_ceil(x); }
double trunc(double x) { return __builtin_trunc(x); }
double fabs(double x) { return __builtin_fabs(x); }
double copysign(double x, double y) { return __builtin_copysign(x, y); }

__attribute__((weak)) double round(double x) {
    const double magnitude = __builtin_fabs(x);
    const double integer = __builtin_floor(magnitude);
    return __builtin_copysign(integer + (magnitude - integer >= 0.5), x);
}

static double power_of_two(int exponent) {
    return from_bits((uint64_t)(exponent + 1023) << 52);
}

/* The last multiply is the one that may round into the subnormal range. */
static double scale_by_power_of_two(double x, int exponent) {
    if (exponent < -1022) return (x * power_of_two(exponent + 1022)) * 0x1p-1022;
    if (exponent == 1024) return (x * 2.0) * 0x1p1023;
    return x * power_of_two(exponent);
}

typedef struct {
    double mantissa;
    int exponent;
} normalized_double;

/* For positive, finite, nonzero inputs, x = mantissa * 2^exponent. */
static inline __attribute__((always_inline)) normalized_double normalize(double x) {
    int offset = 0;
    if (x < DBL_MIN) {
        x *= 0x1p52;
        offset = -52;
    }
    const uint64_t bits = as_bits(x);
    return (normalized_double){
        from_bits((bits & (HIDDEN_BIT - 1)) | (UINT64_C(1023) << 52)),
        (int)(bits >> 52) - 1023 + offset,
    };
}

double fmod(double x, double y) {
    const double a = __builtin_fabs(x), b = __builtin_fabs(y);
    if (!(a < INF) || b == 0.0 || b != b) return NAN_VALUE;
    if (a < b) return x;
    if (a == b) return __builtin_copysign(0.0, x);

    const normalized_double nx = normalize(a), ny = normalize(b);
    uint64_t remainder = (as_bits(nx.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    const uint64_t divisor = (as_bits(ny.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    for (int exponent = nx.exponent; exponent > ny.exponent && remainder; --exponent) {
        if (remainder >= divisor) remainder -= divisor;
        remainder <<= 1;
    }
    if (remainder >= divisor) remainder -= divisor;
    return __builtin_copysign(scale_by_power_of_two((double)remainder, ny.exponent - 52), x);
}

/* floor(2/pi * 2^1280), least significant word first. The full precision
 * keeps quadrant selection and the small remainder valid up to DBL_MAX. */
static const uint32_t two_over_pi[] = {
    0x9af4361d, 0xf0cfbc20, 0xfc7b6bab, 0x56033046, 0x1f8d5d08,
    0x6bfb5fb1, 0x8a5292ea, 0x3d0739f7, 0xebe5f17b, 0x7527bac7,
    0x9e5fea2d, 0x4f463f66, 0x27cb09b7, 0x6d367ecf, 0x5a0a6d1f,
    0xef2f118b, 0xde05980f, 0x1ff897ff, 0xbdf9283b, 0x9c845f8b,
    0x835339f4, 0x3991d639, 0xb45f7e41, 0xe99c7026, 0x2ebb4484,
    0xe88235f5, 0xb129a73e, 0xfe1deb1c, 0x09d1921c, 0x06492eea,
    0x424dd2e0, 0xb7246e3a, 0xdebbc561, 0xfe5163ab, 0x3c439041,
    0xdb629599, 0xf534ddc0, 0xfc2757d1, 0x4e441529, 0xa2f9836e,
};

static unsigned reduce_large_angle(double* x, double magnitude) {
    const uint64_t bits = as_bits(magnitude);
    const uint64_t m = (bits & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    enum { words = sizeof(two_over_pi) / sizeof(*two_over_pi) };
    uint32_t product[words + 3];
    uint64_t carry = 0;
    int i = 0;
    do {
        const uint64_t low = (uint64_t)two_over_pi[i] * (uint32_t)m + (uint32_t)carry;
        product[i] = (uint32_t)low;
        carry = (low >> 32) + two_over_pi[i] * (m >> 32) + (carry >> 32);
    } while (++i < words);
    product[words] = (uint32_t)carry;
    product[words + 1] = (uint32_t)(carry >> 32);
    product[words + 2] = 0;

    const int point = 32 * words + 52 + 1023 - (int)(bits >> 52);
    int word = (point - 1) / 32;
    const int shift = (point - 1) % 32;
    const uint64_t integer_words = product[word] | (uint64_t)product[word + 1] << 32;
    const unsigned above_half = (unsigned)(integer_words >> shift);
    const unsigned round_up = above_half & 1;
    const unsigned quadrant = (above_half + 1) >> 1;

    /* For a negative remainder, inspect the one's complement of the
     * fraction. The extra unit matters only if we reach the last word. */
    const uint32_t complement = 0u - round_up;
    uint32_t head = (product[word] ^ complement) & ((UINT32_C(2) << shift) - 1);
    while (word > 2 && !head) head = product[--word] ^ complement;
    const double middle = (product[word - 1] ^ complement) * 0x1p-32;
    const double low = (double)(product[word - 2] ^ complement) + (word == 2 && round_up);
    const double fraction = head + (middle + low * 0x1p-64);
    const double remainder = scale_by_power_of_two(fraction * (PI / 2), word * 32 - point);
    const unsigned negative = (unsigned)(as_bits(*x) >> 63);
    *x = (negative ^ round_up) ? -remainder : remainder;
    return (negative ? -quadrant : quadrant) & 3;
}

/* Cody-Waite reduction. The first two chunks have 33 bits, so their
 * products with the integer quadrant are exact throughout this interval. */
static unsigned reduce_angle(double* x) {
    const double magnitude = __builtin_fabs(*x);
    if (magnitude < 0x1p19) {
        const double n = __builtin_roundeven(*x * 0x1.45f306dc9c883p-1);
        double r = *x - n * 0x1.921fb54400000p+0;
        r -= n * 0x1.0b4611a600000p-34;
        *x = r - n * 0x1.3198a2e037073p-69;
        return (unsigned)(int)n & 3;
    }
    if (magnitude < INF) return reduce_large_angle(x, magnitude);
    *x = *x - *x;
    return 0;
}

/* Minimax kernels on [-pi/4, pi/4]. */
static double sin_small(double x) {
    const double z = x * x;
    const double p = -0x1.5555555555549p-3 + z * (0x1.111111110f8a6p-7 +
        z * (-0x1.a01a019c161d5p-13 + z * (0x1.71de357b1fe7dp-19 +
        z * (-0x1.ae5e68a2b9cebp-26 + z * 0x1.5d93a5acfd57cp-33))));
    return __builtin_copysign(x + (x * z) * p, x);
}

static double cos_small(double x) {
    const double z = x * x;
    const double p = 0x1.555555555554cp-5 + z * (-0x1.6c16c16c15177p-10 +
        z * (0x1.a01a019cb1590p-16 + z * (-0x1.27e4f809c52adp-22 +
        z * (0x1.1ee9ebdb4b1c4p-29 - z * 0x1.8fae9be8838d4p-37))));
    return 1.0 - (0.5 * z - (z * z) * p);
}

static double sin_or_cos_reduced(double x, unsigned shift) {
    const unsigned quadrant = reduce_angle(&x) + shift;
    const double value = quadrant & 1 ? cos_small(x) : sin_small(x);
    return quadrant & 2 ? -value : value;
}

double sin(double x) {
    if (__builtin_fabs(x) <= PI / 4) return sin_small(x);
    return sin_or_cos_reduced(x, 0);
}

double cos(double x) {
    if (__builtin_fabs(x) <= PI / 4) return cos_small(x);
    return sin_or_cos_reduced(x, 1);
}

double tan(double x) {
    const unsigned quadrant = __builtin_fabs(x) <= PI / 4 ? 0 : reduce_angle(&x);
    const double s = sin_small(x), c = cos_small(x);
    return quadrant & 1 ? -c / s : s / c;
}

double atan(double x) {
    double a = __builtin_fabs(x);
    double hi = 0.0, lo = 0.0;
    if (a > 0x1.3504f333f9de6p+1) { /* tan(3*pi/8) */
        a = -1.0 / a;
        hi = PI / 2;
        lo = 0x1.1a62633145c07p-54;
    } else if (a > 0x1.a827999fcef32p-2) { /* tan(pi/8) */
        a = (a - 1.0) / (a + 1.0);
        hi = PI / 4;
        lo = 0x1.1a62633145c07p-55;
    }
    const double z = a * a;
    const double w = z * z;
    const double odd = z * (0x1.555555555550dp-2 + w * (0x1.24924920083ffp-3 +
        w * (0x1.745cdc54c206ep-4 + w * (0x1.10d66a0d03d51p-4 +
        w * (0x1.97b4b24760debp-5 + w * 0x1.0ad3ae322da11p-6)))));
    const double even = w * (-0x1.999999998ebc4p-3 + w * (-0x1.c71c6fe231671p-4 +
        w * (-0x1.3b0f2af749a6dp-4 + w * (-0x1.dde2d52defd9ap-5 -
        w * 0x1.2b4442c6a6c2fp-5))));
    return __builtin_copysign(hi - ((a * (odd + even) - lo) - a), x);
}

double atan2(double y, double x) {
    if (x != x || y != y) return NAN_VALUE;
    const int x_negative = (int)(as_bits(x) >> 63);
    double a;
    if (y == 0.0) a = x_negative ? PI : 0.0;
    else if (x == 0.0) a = PI / 2;
    else if (__builtin_fabs(x) == INF && __builtin_fabs(y) == INF) a = x_negative ? 3 * PI / 4 : PI / 4;
    else {
        const double ratio = __builtin_fabs(y / x);
        if (ratio >= 0x1p60) a = PI / 2;
        else {
            a = atan(ratio);
            if (x_negative) a = PI - (a - 0x1.1a62633145c07p-53);
        }
    }
    return __builtin_copysign(a, y);
}

static double complement_root(double x) {
    const double square = __builtin_fabs(x) < 0.5 ? 1.0 - x * x : (1.0 - x) * (1.0 + x);
    return __builtin_sqrt(square);
}

double asin(double x) { return atan2(x, complement_root(x)); }
double acos(double x) { return atan2(complement_root(x), x); }

static const double_parts ln2 = {0x1.62e42fefa39efp-1, 0x1.abc9e3b39803fp-56};
static const double_parts inv_ln2 = {0x1.71547652b82fep+0, 0x1.777d0ffda0d24p-56};
/* Use a short high part when multiplying ln(2) by an integer exponent. */
static const double ln2_hi = 0x1.62e42fee00000p-1;
static const double ln2_lo = 0x1.a39ef35793c76p-33;

static inline __attribute__((always_inline)) normalized_double normalize_log(double x) {
    int offset = 0;
    if (x < DBL_MIN) {
        x *= 0x1p52;
        offset = -52;
    }
    /* Bias the exponent extraction so the mantissa is in [sqrt(2)/2, sqrt(2)). */
    const uint64_t lower = UINT64_C(0x3fe6a09e667f3bcd);
    const uint64_t shifted = as_bits(x) - lower;
    return (normalized_double){
        from_bits((shifted & (HIDDEN_BIT - 1)) + lower),
        (int)((int64_t)shifted >> 52) + offset,
    };
}

/* ln(m) = 2*atanh((m-1)/(m+1)). Compensate the leading terms for
 * pow, where a large exponent can amplify error in the logarithm. */
static double log2_positive(double x, double* tail) {
    const normalized_double n = normalize_log(x);
    const double f = n.mantissa - 1.0;
    const double d = n.mantissa + 1.0;
    const double s = f / d;
    const double z = s * s;
    const double w = z * z;
    /* Chebyshev interpolant of (atanh(s) - s - s^3/3) / s^5
     * on 0 <= z <= 0.02944. */
    const double even = 0x1.999999999999ap-3 + w * (0x1.c71c71c6eaa18p-4 +
        w * (0x1.3b1395d249ed7p-4 + w * 0x1.df7ccb122450bp-5));
    const double odd = 0x1.2492492492521p-3 + w * (0x1.745d177a95904p-4 +
        w * (0x1.1118c7da4e209p-4 + w * 0x1.e02e59475f3c5p-5));
    const double p = even + z * odd;
    const double third = 1.0 / 3.0;
    if (!tail) {
        const double half_square = 0.5 * f * f;
        const double remainder = (2.0 * z) * (third + z * p);
        const double log_mantissa = f - (half_square - s * (half_square + remainder));
        return n.exponent + log_mantissa * inv_ln2.hi;
    }
    const double cube = s * z;
    const double cube_term = cube * third;
    const double den_lo = n.mantissa - (d - 1.0);
    const double sd = s * d;
    const double s_err = ((f - sd) - (product_error(s, d, sd) + s * den_lo)) / d;
    const double cube_err = product_error(s, z, cube) + s * product_error(s, s, z);
    const double cube_term_err = product_error(cube, third, cube_term) +
        (cube_err * third + cube * 0x1.5555555555555p-56);

    const double_parts sum = renormalize(s, cube_term);
    const double error = sum.lo + (s_err / (1.0 - z) + (cube_term_err + (cube * z) * p));
    const double conversion = 2.0 * inv_ln2.hi;
    const double binary = sum.hi * conversion;
    const double binary_error = product_error(sum.hi, conversion, binary) +
        (error * conversion + sum.hi * (2.0 * inv_ln2.lo));
    const double_parts result = renormalize(n.exponent, binary);
    *tail = result.lo + binary_error;
    return result.hi;
}

double log2(double x) {
    if (x == 0.0) return -INF;
    if (!(x > 0.0)) return NAN_VALUE;
    if (x == INF) return x;
    return log2_positive(x, 0);
}

double log(double x) { return log2(x) * ln2.hi; }

double log10(double x) { return log2(x) * 0x1.34413509f79ffp-2; }

/* Round in units of the minimum subnormal. At a halfway point the
 * sign of the low part determines which way to round. */
static double round_subnormal(double units, double lo) {
    double rounded = __builtin_roundeven(units);
    const double delta = units - rounded;
    if (__builtin_fabs(delta) == 0.5 && delta * lo > 0.0) rounded += 2.0 * delta;
    return rounded * 0x1p-1074;
}

/* For |r| <= ln(2)/2, approximate r*coth(r/2) - 2 as a
 * polynomial in r^2. Solving for exp(r) gives its residual after 1+r. */
static inline __attribute__((always_inline)) double exp_correction(double r) {
    const double z = r * r;
    const double p = 0x1.555555555553ep-3 + z * (-0x1.6c16c16bebd93p-9 +
        z * (0x1.1566aaf25de2cp-14 + z * (-0x1.bbd41c5d26bf1p-20 +
        z * 0x1.6376972bea4d0p-25)));
    const double c = r - z * p;
    return r * c / (2.0 - c);
}

static double exp_minus_one_small(double x) {
    if (__builtin_fabs(x) < 0x1p-54) return x;
    /* Halve the argument to stay in the exponential kernel's interval. */
    const double t = x * 0.5 + exp_correction(x * 0.5);
    return t * (2.0 + t);
}

static double exp_reconstruct(double hi, double lo, int k) {
    const double r = hi + lo;
    const double correction = exp_correction(r);
    if (k > -1022) return (2.0 * (1.0 + (hi + (lo + correction)))) * power_of_two(k - 1);

    /* Retain the low part until rounding in units of the minimum subnormal. */
    const double_parts head = renormalize(1.0, hi);
    const double_parts value = renormalize(head.hi, head.lo + (lo + correction));
    return round_subnormal(value.hi * power_of_two(k + 1074), value.lo);
}

static double exp2_parts(double hi, double lo) {
    if (hi != hi) return hi;
    if (hi > 1024.0) return INF;
    if (hi < -1075.0) return 0.0;
    const int k = (int)__builtin_roundeven(hi);
    hi -= k;
    const double radians = hi * ln2.hi;
    const double tail = product_error(hi, ln2.hi, radians) + (lo * ln2.hi + hi * ln2.lo);
    return exp_reconstruct(radians, tail, k);
}

static double exp_scaled(double x, int shift) {
    if (!(x < 711.0)) return x + INF;
    /* Below this point exp rounds to zero, and the rounded exponent of
     * every remaining input is at least -1075. Only positive x uses a shift. */
    if (x < -745.25) return 0.0;
    const double n = __builtin_roundeven(x * inv_ln2.hi);
    const int k = (int)n + shift;
    if (k > 1024) return INF;
    return exp_reconstruct(x - n * ln2_hi, -n * ln2_lo, k);
}

double exp(double x) { return exp_scaled(x, 0); }
double exp2(double x) { return exp2_parts(x, 0.0); }

static __attribute__((noinline)) double pow_general(double x, double y) {
    if (y == 0.0 || x == 1.0) return 1.0;
    if (x != x || y != y) return NAN_VALUE;
    const double a = __builtin_fabs(x);
    /* At and above 2^64, exponents are even and every finite base with
     * |x| != 1 already gives overflow or underflow in the same direction. */
    if (__builtin_fabs(y) > 0x1p64) y = __builtin_copysign(0x1p64, y);
    double sign = 1.0;
    if (as_bits(x) >> 63) {
        if (__builtin_trunc(y) == y) {
            if (__builtin_trunc(0.5 * y) != 0.5 * y) sign = -1.0;
        } else if (x < 0.0 && x > -INF) {
            return NAN_VALUE;
        }
    }
    if (a == 0.0 || a == INF) return sign * ((a == INF) == (y > 0.0) ? INF : 0.0);

    double tail;
    const double logarithm = log2_positive(a, &tail);
    const double product = logarithm * y;
    const double error = product_error(logarithm, y, product) + tail * y;
    const double_parts exponent = renormalize(product, error);
    return sign * exp2_parts(exponent.hi, exponent.lo);
}

double pow(double x, double y) {
    if (y == 1.5 && x >= 0x1p-500 && x <= 0x1p500) {
        /* The product is normal and finite across this interval. */
        return x * __builtin_sqrt(x);
    }
    return pow_general(x, y);
}

double cbrt(double x) {
    const double a = __builtin_fabs(x);
    if (!(a < INF) || a == 0.0) return x;
    const normalized_double n = normalize(a);
    const int exponent = n.exponent < 0 ? (n.exponent - 2) / 3 : n.exponent / 3;
    const double m = scale_by_power_of_two(n.mantissa, n.exponent - 3 * exponent);
    double root = 1.0 + (m - 1.0) * 0.14;
    for (int i = 0; i < 6; ++i) root = (2.0 * root + m / (root * root)) / 3.0;
    return __builtin_copysign(scale_by_power_of_two(root, exponent), x);
}

double hypot(double x, double y) {
    double a = __builtin_fabs(x), b = __builtin_fabs(y);
    if (a == INF || b == INF) return INF;
    if (a < b) {
        const double tmp = a;
        a = b;
        b = tmp;
    }
    if (b <= a * 0x1p-27) return a;

    /* Keep both squares and their product residuals in range. */
    double scale = a > 0x1p500 ? 0x1p600 : 1.0;
    if (a < 0x1p-450) scale = 0x1p-600;
    a /= scale;
    b /= scale;
    const double aa = a * a, bb = b * b;
    const double_parts sum = renormalize(aa, bb);
    const double a_lo = product_error(a, a, aa), b_lo = product_error(b, b, bb);
    const double root = __builtin_sqrt(sum.hi);
    const double squared = root * root;
    /* Recover the square-root correction before rescaling the result. */
    const double residual = ((sum.hi - squared) - product_error(root, root, squared)) +
                            (sum.lo + (a_lo + b_lo));
    const double_parts norm = renormalize(root, residual / (2.0 * root));
    const double result = norm.hi * scale;
    if (result >= DBL_MAX) {
        /* Compare the squared norm with the squared overflow midpoint
         * in scaled units: (2^424 - 2^370)^2. */
        const double delta = ((sum.hi - 0x1.fffffffffffffp847) + sum.lo + a_lo) +
                             (b_lo - 0x1p740);
        return delta >= 0.0 ? INF : DBL_MAX;
    }
    if (result <= DBL_MIN) {
        return round_subnormal(norm.hi * 0x1p474, norm.lo);
    }
    return result;
}

double sinh(double x) {
    const double a = __builtin_fabs(x);
    if (a > 22.0) return __builtin_copysign(exp_scaled(a, -1), x);
    const double t = a <= 0.5 ? exp_minus_one_small(a) : exp(a) - 1.0;
    return __builtin_copysign(0.5 * (t + t / (1.0 + t)), x);
}

double cosh(double x) {
    const double a = __builtin_fabs(x);
    if (a > 22.0) return exp_scaled(a, -1);
    const double t = exp(a);
    return 0.5 * (t + 1.0 / t);
}

double tanh(double x) {
    const double a = __builtin_fabs(x);
    if (a > 20.0) return __builtin_copysign(1.0, x);
    const double t = a <= 0.25 ? exp_minus_one_small(2.0 * a) : exp(2.0 * a) - 1.0;
    return __builtin_copysign(t / (t + 2.0), x);
}

double expm1(double x) {
    if (x == 0.0) return x;
    if (__builtin_fabs(x) <= 0.5) return exp_minus_one_small(x);
    return exp(x) - 1.0;
}

double log1p(double x) {
    if (__builtin_fabs(x) < 0x1p-54 || x == INF) return x;
    const double sum = 1.0 + x;
    if (!(sum > 0.0)) return log(sum);

    /* Restore the part of 1+x lost to rounding. Near zero, use twice
     * atanh(x/(2+x)) to avoid cancellation in the logarithm kernel. */
    if (__builtin_fabs(x) <= 0.25) {
        const double t = x / (2.0 + x), square = t * t;
        double term = t, result = t;
        for (int n = 3; n <= 19; n += 2) {
            term *= square;
            result += term / n;
        }
        return 2.0 * result;
    }
    const double error = __builtin_fabs(x) > 1.0 ? 1.0 - (sum - x) : x - (sum - 1.0);
    if (sum == 1.0) return x;
    return log(sum) + error / sum;
}

double asinh(double x) {
    const double a = __builtin_fabs(x);
    if (a < 0x1p-28) return x;
    const double result = a >= 0x1p28 ? log(a) + ln2.hi
        : log1p(a + a * (a / (1.0 + __builtin_sqrt(1.0 + a * a))));
    return __builtin_copysign(result, x);
}

static double acosh_in_domain(double x) {
    if (x >= 0x1p28) return log(x) + ln2.hi;
    const double d = x - 1.0;
    return log1p(d + __builtin_sqrt(d * (x + 1.0)));
}

double acosh(double x) {
    if (!(x >= 1.0)) return NAN_VALUE;
    return acosh_in_domain(x);
}

float acoshf(float x) {
    if (!(x >= 1.0f)) return (float)NAN_VALUE;
    return (float)acosh_in_domain(x);
}

double atanh(double x) {
    const double a = __builtin_fabs(x);
    if (a < 0x1p-28) return x;
    return __builtin_copysign(0.5 * log1p((2.0 * a) / (1.0 - a)), x);
}

double scalbn(double x, int exponent) {
    if (exponent > 1023) {
        x *= 0x1p1023;
        exponent -= 1023;
        if (exponent > 1023) {
            x *= 0x1p1023;
            exponent -= 1023;
            if (exponent > 1023) exponent = 1023;
        }
    } else if (exponent < -1022) {
        /* Leave room for subnormal rounding in the final multiply. */
        x *= 0x1p-969;
        exponent += 969;
        if (exponent < -1022) {
            x *= 0x1p-969;
            exponent += 969;
            if (exponent < -1022) exponent = -1022;
        }
    }
    return x * power_of_two(exponent);
}

/* LLVM may legalize minnum/maxnum to these functions on Wasm. */
double fmin(double x, double y) {
    if (x != x) return y;
    if (y != y) return x;
    if (x == 0.0 && y == 0.0) return from_bits(as_bits(x) | as_bits(y));
    return x < y ? x : y;
}

double fmax(double x, double y) {
    if (x != x) return y;
    if (y != y) return x;
    if (x == 0.0 && y == 0.0) return from_bits(as_bits(x) & as_bits(y));
    return x > y ? x : y;
}

/* LLVM handles binary32 sqrt, floor, ceil, trunc, abs and copysign directly.
 * For operations that can call the runtime, widen inputs exactly and round
 * the result back to binary32. */
#define FLOAT_UNARY(name) float name##f(float x) { return (float)name(x); }
#define FLOAT_BINARY(name) float name##f(float x, float y) { return (float)name(x, y); }
FLOAT_UNARY(round)
FLOAT_UNARY(sin)
FLOAT_UNARY(cos)
FLOAT_UNARY(tan)
FLOAT_UNARY(asin)
FLOAT_UNARY(acos)
FLOAT_UNARY(atan)
FLOAT_UNARY(sinh)
FLOAT_UNARY(cosh)
FLOAT_UNARY(tanh)
FLOAT_UNARY(asinh)
FLOAT_UNARY(atanh)
FLOAT_UNARY(exp)
FLOAT_UNARY(exp2)
FLOAT_UNARY(expm1)
FLOAT_UNARY(log)
FLOAT_UNARY(log2)
FLOAT_UNARY(log10)
FLOAT_UNARY(log1p)
FLOAT_UNARY(cbrt)
FLOAT_BINARY(atan2)
FLOAT_BINARY(pow)
FLOAT_BINARY(hypot)
FLOAT_BINARY(fmod)
FLOAT_BINARY(fmin)
FLOAT_BINARY(fmax)
#undef FLOAT_UNARY
#undef FLOAT_BINARY

float scalbnf(float x, int exponent) { return (float)scalbn(x, exponent); }

/* Wasm lacks fused multiply-add. Keep the exact product in two words,
 * align the addend with a sticky bit, and round once to the output format. */
typedef struct { uint64_t hi, lo; } math_words;

static math_words product_words(uint64_t x, uint64_t y) {
    const uint64_t low = (uint64_t)(uint32_t)x * (uint32_t)y;
    const uint64_t middle = (x >> 32) * (uint32_t)y + (y >> 32) * (uint32_t)x + (low >> 32);
    return (math_words){(x >> 32) * (y >> 32) + (middle >> 32), (middle << 32) | (uint32_t)low};
}

static math_words shift_left_words(math_words x, unsigned shift) {
    if (shift == 0) return x;
    if (shift >= 64) return (math_words){x.lo << (shift - 64), 0};
    return (math_words){(x.hi << shift) | (x.lo >> (64 - shift)), x.lo << shift};
}

static math_words shift_right_sticky(math_words x, unsigned shift) {
    if (shift == 0) return x;
    if (shift >= 128) return (math_words){0, (x.hi | x.lo) != 0};
    if (shift >= 64) {
        const unsigned tail = shift - 64;
        const uint64_t lost = tail == 0 ? 0 : x.hi << (64 - tail);
        return (math_words){0, (x.hi >> tail) | ((lost | x.lo) != 0)};
    }
    return (math_words){x.hi >> shift,
        (x.hi << (64 - shift)) | (x.lo >> shift) | ((x.lo << (64 - shift)) != 0)};
}

/* The bit at index 126 has weight 2^exponent. Output is represented
 * as a binary64 value exactly, even when rounding to binary32. */
static double round_fused(math_words x, int exponent, int precision, int min_exp, int max_exp) {
    if ((x.hi | x.lo) == 0) return 0.0;
    if (x.hi >> 63) {
        x = shift_right_sticky(x, 1);
        exponent++;
    } else {
        const unsigned shift = x.hi ? (unsigned)__builtin_clzll(x.hi) - 1
                                   : 63 + (unsigned)__builtin_clzll(x.lo);
        x = shift_left_words(x, shift);
        exponent -= (int)shift;
    }
    if (exponent > max_exp) return INF;
    if (exponent < min_exp - precision) return 0.0;

    const int floor_exp = exponent < min_exp ? min_exp : exponent;
    const unsigned shift = (unsigned)(127 - precision + floor_exp - exponent);
    const uint64_t extended = shift_right_sticky(x, shift - 2).lo;
    const uint64_t fraction = (extended >> 2) + ((extended & 3) == 3 || (extended & 7) == 6);
    if (exponent == max_exp && fraction == (UINT64_C(1) << precision)) return INF;
    return scalbn((double)fraction, floor_exp - (precision - 1));
}

static double fused(double x, double y, double z, int precision, int min_exp, int max_exp) {
    const double ax = __builtin_fabs(x), ay = __builtin_fabs(y), az = __builtin_fabs(z);
    if (!(ax < INF) || !(ay < INF) || ax == 0.0 || ay == 0.0) return x * y + z;
    if (!(az < INF)) return z;

    const normalized_double nx = normalize(ax), ny = normalize(ay);
    const uint64_t mx = (as_bits(nx.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    const uint64_t my = (as_bits(ny.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    math_words product = product_words(mx, my);
    const unsigned product_shift = product.hi >> 41 ? 21 : 22;
    product = shift_left_words(product, product_shift);
    int exponent = nx.exponent + ny.exponent + (22 - (int)product_shift);
    uint64_t sign = (as_bits(x) ^ as_bits(y)) >> 63;

    if (az != 0.0) {
        const normalized_double nz = normalize(az);
        const uint64_t mz = (as_bits(nz.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
        math_words addend = {mz << 10, 0};
        const uint64_t addend_sign = as_bits(z) >> 63;
        if (nz.exponent > exponent) {
            const math_words small = shift_right_sticky(product, (unsigned)(nz.exponent - exponent));
            product = addend;
            addend = small;
            exponent = nz.exponent;
            sign = addend_sign;
        } else {
            addend = shift_right_sticky(addend, (unsigned)(exponent - nz.exponent));
        }

        if ((as_bits(x) ^ as_bits(y) ^ as_bits(z)) >> 63) {
            if (product.hi < addend.hi || (product.hi == addend.hi && product.lo < addend.lo)) {
                const math_words larger = addend;
                addend = product;
                product = larger;
                sign ^= 1;
            }
            product.hi -= addend.hi + (product.lo < addend.lo);
            product.lo -= addend.lo;
            if ((product.hi | product.lo) == 0) return 0.0;
        } else {
            const uint64_t lo = product.lo + addend.lo;
            product.hi += addend.hi + (lo < product.lo);
            product.lo = lo;
        }
    }

    const double magnitude = round_fused(product, exponent, precision, min_exp, max_exp);
    return sign ? -magnitude : magnitude;
}

double fma(double x, double y, double z) { return fused(x, y, z, 53, -1022, 1023); }
float fmaf(float x, float y, float z) { return (float)fused(x, y, z, 24, -126, 127); }
