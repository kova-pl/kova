/* Binary64 libm subset for freestanding WebAssembly. */
#include <float.h>
#include <stdint.h>

_Static_assert(FLT_RADIX == 2 && DBL_MANT_DIG == 53 && DBL_MAX_EXP == 1024 &&
               sizeof(double) == sizeof(uint64_t), "binary64 required");

#define PI 0x1.921fb54442d18p+1
#define LN2_HI 0x1.62e42fefa0000p-1
#define LN2_LO 0x1.cf79abc9e3b3ap-40
#define INV_LN2 0x1.71547652b82fep+0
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

static double exp_parts(double hi, double lo) {
    const double x = hi + lo;
    if (x > 710.0) return INF;
    if (x < -746.0) return 0.0;
    if (x != x) return x;
    const int k = (int)round(x * INV_LN2);
    const double reduced = (hi - k * LN2_HI) + (lo - k * LN2_LO);
    return scale_by_power_of_two(1.0 + exp_minus_one_small(reduced), k);
}

double exp(double x) { return exp_parts(x, 0.0); }

typedef struct {
    double hi;
    double lo;
} double_parts;

/* Dekker product residual, with significands split into 26- and 27-bit parts. */
static double product_error(double x, double y, double product) {
    const uint64_t mask = ~((UINT64_C(1) << 27) - 1);
    const double xh = from_bits(as_bits(x) & mask), xl = x - xh;
    const double yh = from_bits(as_bits(y) & mask), yl = y - yh;
    return ((xh * yh - product) + xh * yl + xl * yh) + xl * yl;
}

/* Evaluate log using 2*atanh((m-1)/(m+1)). Keeping the correction separate
 * lets pow multiply the logarithm without magnifying its rounding error. */
static double_parts log_parts(double x) {
    normalized_double n = normalize(x);
    if (n.mantissa > 0x1.6a09e667f3bcdp+0) {
        n.mantissa *= 0.5;
        ++n.exponent;
    }
    const double numerator = n.mantissa - 1.0;
    const double denominator = n.mantissa + 1.0;
    const double denominator_lo = (1.0 - denominator) + n.mantissa;
    const double t = numerator / denominator;
    const double product = t * denominator;
    const double correction =
        ((numerator - product) - product_error(t, denominator, product) - t * denominator_lo)
        / denominator;
    const double z = t * t;
    double p = 0.0;
    for (int k = 23; k >= 3; k -= 2) p = 1.0 / k + z * p;

    const double scale = n.exponent * LN2_HI;
    const double hi = scale + 2.0 * t;
    return (double_parts){
        hi, ((scale - hi) + 2.0 * t) + n.exponent * LN2_LO + 2.0 * (correction + t * z * p),
    };
}

double log(double x) {
    if (x == 0.0) return -INF;
    if (x < 0.0 || x != x) return NAN_VALUE;
    if (x == INF) return x;
    const double_parts value = log_parts(x);
    return value.hi + value.lo;
}

double log2(double x) {
    if (x > 0.0 && x < INF) {
        const normalized_double n = normalize(x);
        if (n.mantissa == 1.0) return n.exponent;
    }
    return log(x) * INV_LN2;
}

double log10(double x) { return log(x) * 0x1.bcb7b1526e50ep-2; }

double pow(double x, double y) {
    if (y == 0.0 || x == 1.0) return 1.0;
    if (x != x || y != y) return NAN_VALUE;
    const double a = fabs(x), b = fabs(y);
    if (b == INF) {
        if (a == 1.0) return 1.0;
        return (a > 1.0) == (y > 0.0) ? INF : 0.0;
    }
    const int negative_base = (int)(as_bits(x) >> 63);
    const int integer = trunc(y) == y;
    const int odd = negative_base && integer && b < 0x1p53 && ((uint64_t)b & 1);
    const double sign = odd ? -1.0 : 1.0;
    if (a == 0.0 || a == INF) return sign * ((a == INF) == (y > 0.0) ? INF : 0.0);
    if (negative_base && !integer) return NAN_VALUE;
    if (a == 1.0 || y == 1.0) return sign * a;
    if (b > 0x1p64) return (a > 1.0) == (y > 0.0) ? INF : 0.0;
    const double_parts value = log_parts(a);
    const double hi = value.hi * y;
    return sign * exp_parts(hi, product_error(value.hi, y, hi) + value.lo * y);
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
    if (a == 0.0 || a != a || b != b) return a + b;
    const double ratio = b / a;
    return a * sqrt(1.0 + ratio * ratio);
}

double sinh(double x) {
    const double a = fabs(x);
    if (a > 22.0) return copysign(exp_parts(a, -LN2_HI - LN2_LO), x);
    const double t = a <= 0.5 ? exp_minus_one_small(a) : exp(a) - 1.0;
    return copysign(0.5 * (t + t / (1.0 + t)), x);
}

double cosh(double x) {
    const double a = fabs(x);
    if (a > 22.0) return exp_parts(a, -LN2_HI - LN2_LO);
    const double t = exp(a);
    return 0.5 * (t + 1.0 / t);
}

double tanh(double x) {
    const double a = fabs(x);
    if (a > 20.0) return copysign(1.0, x);
    const double t = a <= 0.25 ? exp_minus_one_small(2.0 * a) : exp(2.0 * a) - 1.0;
    return copysign(t / (t + 2.0), x);
}
