/* Binary64 libm subset for freestanding WebAssembly. */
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

double sqrt(double x) { return __builtin_sqrt(x); }
double floor(double x) { return __builtin_floor(x); }
double ceil(double x) { return __builtin_ceil(x); }
double trunc(double x) { return __builtin_trunc(x); }
double fabs(double x) { return __builtin_fabs(x); }
double copysign(double x, double y) { return __builtin_copysign(x, y); }

double round(double x) {
    const double magnitude = fabs(x);
    const double integer = floor(magnitude);
    return copysign(integer + (magnitude - integer >= 0.5), x);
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
static normalized_double normalize(double x) {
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
    const double a = fabs(x), b = fabs(y);
    if (!(a < INF) || b == 0.0 || b != b) return NAN_VALUE;
    if (a < b) return x;
    if (a == b) return copysign(0.0, x);

    const normalized_double nx = normalize(a), ny = normalize(b);
    uint64_t remainder = (as_bits(nx.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    const uint64_t divisor = (as_bits(ny.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    for (int exponent = nx.exponent; exponent > ny.exponent && remainder; --exponent) {
        if (remainder >= divisor) remainder -= divisor;
        remainder <<= 1;
    }
    if (remainder >= divisor) remainder -= divisor;
    return copysign(scale_by_power_of_two((double)remainder, ny.exponent - 52), x);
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

static unsigned reduce_angle(double* x) {
    const double magnitude = fabs(*x);
    if (magnitude <= PI / 4) return 0;
    if (!(magnitude < INF)) {
        *x = *x - *x;
        return 0;
    }

    const normalized_double angle = normalize(magnitude);
    const uint64_t m = (as_bits(angle.mantissa) & (HIDDEN_BIT - 1)) | HIDDEN_BIT;
    enum { words = sizeof(two_over_pi) / sizeof(*two_over_pi) };
    uint32_t product[words + 3];
    uint64_t carry = 0;
    for (int i = 0; i < words; ++i) {
        const uint64_t low = (uint64_t)two_over_pi[i] * (uint32_t)m + (uint32_t)carry;
        product[i] = (uint32_t)low;
        carry = (low >> 32) + two_over_pi[i] * (m >> 32) + (carry >> 32);
    }
    product[words] = (uint32_t)carry;
    product[words + 1] = (uint32_t)(carry >> 32);
    product[words + 2] = 0;

    const int point = 32 * words + 52 - angle.exponent;
    int word = point / 32;
    const int shift = point % 32;
    const uint64_t integer_words = product[word] | (uint64_t)product[word + 1] << 32;
    const unsigned round_up = (product[(point - 1) / 32] >> ((point - 1) % 32)) & 1;
    const unsigned quadrant = (unsigned)(integer_words >> shift) + round_up;

    /* When rounding up, use the fixed-point complement to retain small
     * remainders beside multiples of pi/2. */
    if (round_up) {
        carry = 1;
        for (int i = 0; i <= word; ++i) {
            carry += (uint32_t)~product[i];
            product[i] = (uint32_t)carry;
            carry >>= 32;
        }
    }
    product[word] &= (UINT32_C(1) << shift) - 1;
    while (word > 2 && !product[word]) --word;
    const double top = product[word] +
        (product[word - 1] + product[word - 2] * 0x1p-32) * 0x1p-32;
    const double remainder = scale_by_power_of_two(top, word * 32 - point) * (PI / 2);
    const unsigned negative = (unsigned)(as_bits(*x) >> 63);
    *x = (negative ^ round_up) ? -remainder : remainder;
    return (negative ? -quadrant : quadrant) & 3;
}

static double sin_small(double x) {
    const double z = x * x;
    double p = 1.0;
    for (int n = 17; n >= 3; n -= 2) p = 1.0 - z * p / (n * (n - 1));
    return x * p;
}

static double cos_small(double x) {
    const double z = x * x;
    double p = 1.0;
    for (int n = 18; n >= 2; n -= 2) p = 1.0 - z * p / (n * (n - 1));
    return p;
}

double sin(double x) {
    const unsigned quadrant = reduce_angle(&x);
    const double value = quadrant & 1 ? cos_small(x) : sin_small(x);
    return quadrant & 2 ? -value : value;
}

double cos(double x) {
    const unsigned quadrant = reduce_angle(&x);
    const double value = quadrant & 1 ? sin_small(x) : cos_small(x);
    return (quadrant + 1) & 2 ? -value : value;
}

double tan(double x) {
    const unsigned quadrant = reduce_angle(&x);
    const double s = sin_small(x), c = cos_small(x);
    return quadrant & 1 ? -c / s : s / c;
}

double atan(double x) {
    double a = fabs(x);
    double offset = 0.0;
    if (a > 0x1.3504f333f9de6p+1) { /* tan(3*pi/8) */
        a = -1.0 / a;
        offset = PI / 2;
    } else if (a > 0x1.a827999fcef32p-2) { /* tan(pi/8) */
        a = (a - 1.0) / (a + 1.0);
        offset = PI / 4;
    }
    const double z = a * a;
    double p = 0.0;
    for (int n = 43; n >= 3; n -= 2) p = 1.0 / n - z * p;
    return copysign(offset + (a - a * z * p), x);
}

double atan2(double y, double x) {
    if (x != x || y != y) return NAN_VALUE;
    const int x_negative = (int)(as_bits(x) >> 63);
    double a;
    if (y == 0.0) a = x_negative ? PI : 0.0;
    else if (x == 0.0) a = PI / 2;
    else if (fabs(x) == INF && fabs(y) == INF) a = x_negative ? 3 * PI / 4 : PI / 4;
    else {
        a = atan(fabs(y / x));
        if (x_negative) a = PI - a;
    }
    return copysign(a, y);
}

double asin(double x) { return atan2(x, sqrt((1.0 - x) * (1.0 + x))); }
double acos(double x) { return atan2(sqrt((1.0 - x) * (1.0 + x)), x); }

static double exp_minus_one_small(double x) {
    double p = 1.0;
    for (int n = 17; n >= 2; --n) p = 1.0 + x * p / n;
    return x * p;
}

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

static double_parts add_parts(double_parts a, double_parts b) {
    const double_parts sum = renormalize(a.hi, b.hi);
    return renormalize(sum.hi, sum.lo + (a.lo + b.lo));
}

static double_parts multiply_parts(double_parts a, double_parts b) {
    const double hi = a.hi * b.hi;
    return renormalize(hi, product_error(a.hi, b.hi, hi) + (a.hi * b.lo + a.lo * b.hi));
}

static double_parts divide_parts(double_parts a, double_parts b) {
    const double hi = a.hi / b.hi;
    const double product = hi * b.hi;
    const double remainder = (a.hi - product) - product_error(hi, b.hi, product);
    return renormalize(hi, (remainder + (a.lo - hi * b.lo)) / b.hi);
}

static const double_parts ln2 = {0x1.62e42fefa39efp-1, 0x1.abc9e3b39803fp-56};
static const double_parts inv_ln2 = {0x1.71547652b82fep+0, 0x1.777d0ffda0d24p-56};

/* ln(m) = 2*atanh((m-1)/(m+1)). Reduce m to [1/sqrt(2), sqrt(2)]
 * so |t| <= 0.172 and the odd terms past t^39 are below double-double precision. */
static double_parts log2_parts(double x) {
    normalized_double n = normalize(x);
    if (n.mantissa > 0x1.6a09e667f3bcdp+0) {
        n.mantissa *= 0.5;
        ++n.exponent;
    }
    const double_parts exponent = {n.exponent, 0.0};
    if (n.mantissa == 1.0) return exponent;
    const double denominator = n.mantissa + 1.0;
    const double den_lo = n.mantissa - (denominator - 1.0);
    const double_parts t = divide_parts((double_parts){n.mantissa - 1.0, 0.0},
                                        (double_parts){denominator, den_lo});
    const double_parts z = multiply_parts(t, t);
    double_parts term = t, series = t;
    for (int k = 3; k <= 39; k += 2) {
        term = multiply_parts(term, z);
        const double_parts quotient = divide_parts(term, (double_parts){k, 0.0});
        const double_parts sum = renormalize(series.hi, quotient.hi);
        series = (double_parts){sum.hi, series.lo + (sum.lo + quotient.lo)};
    }
    const double_parts log_mantissa = {2.0 * series.hi, 2.0 * series.lo};
    return add_parts(exponent, multiply_parts(log_mantissa, inv_ln2));
}

double log2(double x) {
    if (x == 0.0) return -INF;
    if (x < 0.0 || x != x) return NAN_VALUE;
    if (x == INF) return x;
    return log2_parts(x).hi;
}

double log(double x) { return log2(x) * ln2.hi; }

double log10(double x) { return log2(x) * 0x1.34413509f79ffp-2; }

/* Round in units of the minimum subnormal. At a halfway point the
 * sign of the low part determines which way to round. */
static double round_subnormal(double units, double lo) {
    double rounded = __builtin_roundeven(units);
    const double delta = units - rounded;
    if (fabs(delta) == 0.5 && delta * lo > 0.0) rounded += 2.0 * delta;
    return rounded * 0x1p-1074;
}

static double exp2_parts(double hi, double lo) {
    if (hi > 1024.0) return INF;
    if (hi < -1075.0) return 0.0;
    const int k = (int)__builtin_roundeven(hi);
    const double_parts r = multiply_parts(renormalize(hi - k, lo), ln2);

    /* Horner recurrence 1 + r*value/n for exp(r), with |r| <= ln(2)/2. */
    double_parts value = {1.0, 0.0};
    for (int n = 23; n >= 1; --n) {
        const double product = r.hi * value.hi;
        const double correction = product_error(r.hi, value.hi, product) +
                                  (r.hi * value.lo + r.lo * value.hi);
        const double quotient = product / n;
        const double rounded_product = quotient * n;
        const double remainder = (product - rounded_product) -
                                 product_error(quotient, n, rounded_product);
        const double head = 1.0 + quotient;
        value = renormalize(head, ((1.0 - head) + quotient) + (remainder + correction) / n);
    }
    if (k > -1022) {
        return scale_by_power_of_two(value.hi, k);
    }

    return round_subnormal(value.hi * power_of_two(k + 1074), value.lo);
}

static double exp_scaled(double x, double shift) {
    if (!(fabs(x) < 0x1p10)) return x != x ? x : (x > 0.0 ? INF : 0.0);
    const double hi = x * inv_ln2.hi;
    const double lo = product_error(x, inv_ln2.hi, hi) + x * inv_ln2.lo;
    /* The hyperbolic callers shift by -1 only when x > 22, so hi + shift is exact. */
    return exp2_parts(hi + shift, lo);
}

double exp(double x) { return exp_scaled(x, 0.0); }

double pow(double x, double y) {
    if (y == 0.0 || x == 1.0) return 1.0;
    if (x != x || y != y) return NAN_VALUE;
    const double a = fabs(x), b = fabs(y);
    if (b > 0x1p64) {
        if (a == 1.0) return 1.0;
        return (a > 1.0) == (y > 0.0) ? INF : 0.0;
    }
    const int negative_base = (int)(as_bits(x) >> 63);
    const int integer = trunc(y) == y;
    const int odd = negative_base && integer && trunc(0.5 * b) != 0.5 * b;
    const double sign = odd ? -1.0 : 1.0;
    if (a == 0.0 || a == INF) return sign * ((a == INF) == (y > 0.0) ? INF : 0.0);
    if (negative_base && !integer) return NAN_VALUE;

    const double_parts exponent = multiply_parts(log2_parts(a), (double_parts){y, 0.0});
    return sign * exp2_parts(exponent.hi, exponent.lo);
}

double cbrt(double x) {
    const double a = fabs(x);
    if (!(a < INF) || a == 0.0) return x;
    const normalized_double n = normalize(a);
    const int exponent = n.exponent < 0 ? (n.exponent - 2) / 3 : n.exponent / 3;
    const double m = scale_by_power_of_two(n.mantissa, n.exponent - 3 * exponent);
    double root = 1.0 + (m - 1.0) * 0.14;
    for (int i = 0; i < 6; ++i) root = (2.0 * root + m / (root * root)) / 3.0;
    return copysign(scale_by_power_of_two(root, exponent), x);
}

double hypot(double x, double y) {
    double a = fabs(x), b = fabs(y);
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
    const double root = sqrt(sum.hi);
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
    const double a = fabs(x);
    if (a > 22.0) return copysign(exp_scaled(a, -1.0), x);
    const double t = a <= 0.5 ? exp_minus_one_small(a) : exp(a) - 1.0;
    return copysign(0.5 * (t + t / (1.0 + t)), x);
}

double cosh(double x) {
    const double a = fabs(x);
    if (a > 22.0) return exp_scaled(a, -1.0);
    const double t = exp(a);
    return 0.5 * (t + 1.0 / t);
}

double tanh(double x) {
    const double a = fabs(x);
    if (a > 20.0) return copysign(1.0, x);
    const double t = a <= 0.25 ? exp_minus_one_small(2.0 * a) : exp(2.0 * a) - 1.0;
    return copysign(t / (t + 2.0), x);
}
