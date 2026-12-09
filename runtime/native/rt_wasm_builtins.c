#include <stdint.h>

#if defined(__SIZEOF_INT128__)
/* LLVM lowers checked i64 multiplication to a wide multiply on Wasm.
 * Compute the low 128 bits with four 32x32 products and two cross terms. */
__uint128_t __multi3(__uint128_t lhs, __uint128_t rhs) {
    const uint64_t a = (uint64_t)lhs, b = (uint64_t)rhs;
    const uint64_t low = (uint64_t)(uint32_t)a * (uint32_t)b;
    const uint64_t middle = (a >> 32) * (uint32_t)b + (low >> 32);
    const uint64_t carry = (uint64_t)(uint32_t)a * (b >> 32) + (uint32_t)middle;
    const uint64_t high = (a >> 32) * (b >> 32) + (middle >> 32) + (carry >> 32) +
        (uint64_t)(lhs >> 64) * b + a * (uint64_t)(rhs >> 64);
    return ((__uint128_t)high << 64) | (carry << 32) | (uint32_t)low;
}

/* Variable i128 shifts and unsigned division also need freestanding Wasm
 * support. Use limb shifts so LLVM does not generate a call to the same shim. */
__uint128_t __ashlti3(__uint128_t value, int count) {
    if (count == 0) return value;
    const uint64_t lo = (uint64_t)value;
    const uint64_t hi = (uint64_t)(value >> 64);
    if (count >= 64) return (__uint128_t)(lo << (count - 64)) << 64;
    return ((__uint128_t)((hi << count) | (lo >> (64 - count))) << 64) | (lo << count);
}

__uint128_t __lshrti3(__uint128_t value, int count) {
    if (count == 0) return value;
    const uint64_t lo = (uint64_t)value;
    const uint64_t hi = (uint64_t)(value >> 64);
    if (count >= 64) return hi >> (count - 64);
    return ((__uint128_t)(hi >> count) << 64) | (lo >> count) | (hi << (64 - count));
}

static int wasm_u128_clz(__uint128_t value) {
    const uint64_t hi = (uint64_t)(value >> 64);
    return hi ? __builtin_clzll(hi) : 64 + __builtin_clzll((uint64_t)value);
}

static __uint128_t wasm_u128_divmod(__uint128_t value, __uint128_t divisor, __uint128_t* remainder) {
    if (!divisor) __builtin_trap();
    __uint128_t quotient = 0;
    if (value >= divisor) {
        int shift = wasm_u128_clz(divisor) - wasm_u128_clz(value);
        divisor = __ashlti3(divisor, shift);
        for (; shift >= 0; --shift, divisor >>= 1) {
            quotient <<= 1;
            if (value >= divisor) {
                value -= divisor;
                quotient |= 1;
            }
        }
    }
    *remainder = value;
    return quotient;
}

__uint128_t __udivti3(__uint128_t value, __uint128_t divisor) {
    __uint128_t remainder;
    return wasm_u128_divmod(value, divisor, &remainder);
}

__uint128_t __umodti3(__uint128_t value, __uint128_t divisor) {
    __uint128_t remainder;
    (void)wasm_u128_divmod(value, divisor, &remainder);
    return remainder;
}
#endif
