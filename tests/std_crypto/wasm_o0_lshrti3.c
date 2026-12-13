/* Test-only compiler-rt fallback for the u128 shift in std.encoding at -O0. */
#include <stdint.h>

typedef __uint128_t uint128_t;

uint128_t __lshrti3(uint128_t value, unsigned shift) {
    if (shift == 0) return value;
    const uint64_t high = (uint64_t)(value >> 64);
    if (shift >= 64) return high >> (shift - 64);
    const uint64_t low = (uint64_t)value;
    return ((uint128_t)(high >> shift) << 64) |
           (low >> shift) | (high << (64 - shift));
}
