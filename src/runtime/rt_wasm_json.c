#include "keel/runtime/rt_wasm.h"

/* The longest expansion here is a 54-bit integer times 5^1075.
 * Limbs are little-endian in base 10^9. Output digits are big-endian. */
enum { DECIMAL_DIGITS = 800, DECIMAL_LIMB_BASE = 1000000000 };
typedef struct {
    char digits[DECIMAL_DIGITS];
    int count;
    int exponent; /* Decimal exponent of the first digit. */
} exact_decimal_t;

typedef union {
    double value;
    uint64_t bits;
} binary64_t;

static void binary_to_decimal(uint64_t mantissa, int power, exact_decimal_t* out) {
    uint32_t limbs[DECIMAL_DIGITS / 9 + 1];
    int count = 0;
    do {
        limbs[count++] = (uint32_t)(mantissa % DECIMAL_LIMB_BASE);
        mantissa /= DECIMAL_LIMB_BASE;
    } while (mantissa);
    int remaining = power < 0 ? -power : power;
    while (remaining) {
        /* 5^12 and 2^29 fit in one limb. */
        const int step = power < 0 ? 12 : 29;
        const int bits = remaining < step ? remaining : step;
        uint32_t factor = 1;
        if (power < 0) {
            for (int i = 0; i < bits; ++i) factor *= 5;
        } else {
            factor <<= bits;
        }
        uint64_t carry = 0;
        for (int i = 0; i < count; ++i) {
            const uint64_t product = (uint64_t)limbs[i] * factor + carry;
            limbs[i] = (uint32_t)(product % DECIMAL_LIMB_BASE);
            carry = product / DECIMAL_LIMB_BASE;
        }
        if (carry) limbs[count++] = (uint32_t)carry;
        remaining -= bits;
    }
    out->count = 0;
    for (int i = count - 1; i >= 0; --i) {
        uint32_t divisor = 100000000;
        if (i == count - 1) while (divisor > limbs[i] && divisor > 1) divisor /= 10;
        for (; divisor; divisor /= 10) {
            out->digits[out->count++] = (char)('0' + limbs[i] / divisor % 10);
        }
    }
    out->exponent = out->count - 1 + (power < 0 ? power : 0);
}

static void decode(uint64_t bits, uint64_t* mantissa, int* power) {
    const uint64_t implicit_bit = UINT64_C(1) << 52;
    const int exponent = (int)(bits >> 52);
    *mantissa = (bits & (implicit_bit - 1)) | (exponent ? implicit_bit : 0);
    *power = exponent ? exponent - 1075 : -1074;
}

static char digit_at(const exact_decimal_t* decimal, int index) {
    return index < decimal->count ? decimal->digits[index] : '0';
}

KEEL_WASM_ABI const char* keel_json_decimal_point(void) { return "."; }

KEEL_WASM_ABI const char* keel_json_format_f64(double value, int64_t address) {
    char* out = (char*)(uintptr_t)address;
    char* cursor = out;
    binary64_t input = {.value = value};
    if (((input.bits >> 52) & 0x7ff) == 0x7ff) {
        const bool nan = (input.bits & ((UINT64_C(1) << 52) - 1)) != 0;
        if (!nan && (input.bits >> 63)) *cursor++ = '-';
        const char* text = nan ? "nan" : "inf";
        for (int i = 0; i < 4; ++i) cursor[i] = text[i];
        return out;
    }
    if (input.bits >> 63) *cursor++ = '-';
    input.bits &= UINT64_MAX >> 1;
    if (!input.bits) {
        *cursor++ = '0';
        *cursor = '\0';
        return out;
    }

    uint64_t mantissa;
    int power;
    decode(input.bits, &mantissa, &power);
    exact_decimal_t decimal;
    binary_to_decimal(mantissa, power, &decimal);
    if (decimal.count > 17) {
        const char next = decimal.digits[17];
        bool round_up = next > '5';
        if (next == '5') {
            round_up = (decimal.digits[16] - '0') % 2 != 0;
            for (int i = 18; !round_up && i < decimal.count; ++i) round_up = decimal.digits[i] != '0';
        }
        decimal.count = 17;
        if (round_up) {
            int i = 16;
            while (i >= 0 && decimal.digits[i] == '9') decimal.digits[i--] = '0';
            if (i >= 0) {
                ++decimal.digits[i];
            } else {
                decimal.digits[0] = '1';
                ++decimal.exponent;
            }
        }
    }
    while (decimal.count > 1 && decimal.digits[decimal.count - 1] == '0') --decimal.count;

    const int exponent = decimal.exponent;
    if (exponent < -4 || exponent >= 17) {
        *cursor++ = decimal.digits[0];
        if (decimal.count > 1) *cursor++ = '.';
        for (int i = 1; i < decimal.count; ++i) *cursor++ = decimal.digits[i];
        *cursor++ = 'e';
        *cursor++ = exponent < 0 ? '-' : '+';
        const int magnitude = exponent < 0 ? -exponent : exponent;
        if (magnitude >= 100) *cursor++ = (char)('0' + magnitude / 100);
        *cursor++ = (char)('0' + magnitude / 10 % 10);
        *cursor++ = (char)('0' + magnitude % 10);
    } else if (exponent < 0) {
        *cursor++ = '0';
        *cursor++ = '.';
        for (int i = -1; i > exponent; --i) *cursor++ = '0';
        for (int i = 0; i < decimal.count; ++i) *cursor++ = decimal.digits[i];
    } else {
        for (int i = 0; i <= exponent; ++i) *cursor++ = digit_at(&decimal, i);
        if (decimal.count > exponent + 1) *cursor++ = '.';
        for (int i = exponent + 1; i < decimal.count; ++i) *cursor++ = decimal.digits[i];
    }
    *cursor = '\0';
    return out;
}

/* The Keel scanner already validated the JSON number grammar. Retain enough
 * digits to compare against every exact halfway point. */
KEEL_WASM_ABI double keel_json_parse_f64(const char* text) {
    const bool negative = *text == '-';
    if (negative) ++text;
    exact_decimal_t input = {.count = 0};
    bool fraction = false, seen = false, trailing = false;
    int64_t offset = 0;
    while (*text && *text != 'e' && *text != 'E') {
        const char digit = *text++;
        if (digit == '.') {
            fraction = true;
            continue;
        }
        if (fraction && !seen) --offset;
        if (!seen && digit == '0') continue;
        if (!fraction && seen) ++offset;
        seen = true;
        if (input.count < DECIMAL_DIGITS) input.digits[input.count++] = digit;
        else if (digit != '0') trailing = true;
    }
    int64_t exponent = 0;
    if (*text) {
        ++text;
        const bool minus = *text == '-';
        if (minus || *text == '+') ++text;
        /* A larger exponent cannot cancel the number of digits in WASM
         * memory. Saturation also keeps arbitrarily long exponents safe. */
        while (*text && exponent < INT64_MAX / 16) exponent = exponent * 10 + (*text++ - '0');
        if (minus) exponent = -exponent;
    }

    uint64_t bits = 0;
    const uint64_t infinity = UINT64_C(0x7ff0000000000000);
    if (seen && offset + exponent > 308) {
        bits = infinity;
    } else if (seen && offset + exponent >= -324) {
        input.exponent = (int)(offset + exponent);
        uint64_t hi = infinity;
        /* Find the first value whose upper midpoint rounds the input down.
         * Adjacent ties round to the even significand. */
        while (bits < hi) {
            const uint64_t mid = bits + (hi - bits) / 2;
            uint64_t mantissa;
            int power;
            decode(mid, &mantissa, &power);
            exact_decimal_t boundary;
            binary_to_decimal(2 * mantissa + 1, power - 1, &boundary);
            int order = input.exponent - boundary.exponent;
            for (int i = 0; !order && (i < input.count || i < boundary.count); ++i)
                order = digit_at(&input, i) - digit_at(&boundary, i);
            if (!order && trailing) order = 1;
            if (order > 0 || (!order && (mid & 1))) bits = mid + 1;
            else hi = mid;
        }
    }
    if (negative) bits |= UINT64_C(1) << 63;
    return ((binary64_t){.bits = bits}).value;
}
