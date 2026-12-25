#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KOVA_MEMCHR_NOT_FOUND = -1,
    KOVA_MEMCHR_UNAVAILABLE = -2,
};

/* Native SIMD-accelerated byte search primitives for std.text.memchr.
 * Find functions return [0, len) on match, KOVA_MEMCHR_NOT_FOUND (-1) if absent,
 * or KOVA_MEMCHR_UNAVAILABLE (-2) on unsupported/Wasm targets to trigger pure-Kova SWAR.
 * kova_rt_memchr_count returns >= 0 on supported targets or -1 to trigger fallback. */
int64_t kova_rt_memchr(uint8_t needle, const uint8_t* data, size_t len);
int64_t kova_rt_memchr2(uint8_t n1, uint8_t n2, const uint8_t* data, size_t len);
int64_t kova_rt_memchr3(uint8_t n1, uint8_t n2, uint8_t n3, const uint8_t* data, size_t len);
int64_t kova_rt_memrchr(uint8_t needle, const uint8_t* data, size_t len);
int64_t kova_rt_memchr_count(uint8_t needle, const uint8_t* data, size_t len);

#ifdef __cplusplus
}
#endif
