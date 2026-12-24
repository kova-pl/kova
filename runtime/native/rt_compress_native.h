#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Frozen Backend-Agnostic Sans-IO Compression C ABI (Route C).
 *
 * Phase 1 (Lean Pure-C Core):
 *   - libzstd  (RFC 8878 Zstandard)
 *   - zlib     (RFC 1952 Gzip, RFC 1950 Zlib, RFC 1951 raw Deflate)
 *   - liblz4   (LZ4 Frame Format v1.6+, magic 0x184D2204)
 *   - Brotli is intentionally NOT linked into core libkova_rt (~800 KiB static
 *     dictionary); it stays pure-Kova in std.compress (optional x/compress-brotli).
 *
 * Phase 2 (Drop-In Upgrades):
 *   - Swap implementations to zlib-ng / zlib-rs behind this exact header with
 *     zero Kova stdlib API or C ABI changes.
 */

enum {
    KEEL_COMPRESS_OK             =  0,
    KEEL_COMPRESS_INVALID        = -1, /* Malformed, truncated, or corrupt input */
    KEEL_COMPRESS_SYSTEM         = -2, /* Allocation or internal codec failure */
    KEEL_COMPRESS_UNAVAILABLE    = -3, /* Backend not present; fallback to pure Kova */
    KEEL_COMPRESS_LIMIT_EXCEEDED = -4, /* Output exceeded max_output_bytes (zip-bomb guard) */
};

enum {
    KEEL_COMPRESS_CAP_ZSTD   = 1u << 0, /* 1: libzstd active */
    KEEL_COMPRESS_CAP_ZLIB   = 1u << 1, /* 2: zlib/gzip/deflate active */
    KEEL_COMPRESS_CAP_LZ4    = 1u << 2, /* 4: liblz4 frame active */
    KEEL_COMPRESS_CAP_BROTLI = 1u << 3, /* 8: reserved (always 0 in lean core) */
};

/* Returns a bitmask of KEEL_COMPRESS_CAP_* codecs available at runtime. */
uint32_t keel_rt_compress_caps(void);

/* Releases a buffer allocated by any keel_rt_*_{compress,decompress} function.
 * Safe to call with NULL. */
void keel_rt_compress_free(uint8_t* ptr);

/* Copies `len` bytes from `src` to `dst + dst_offset`. Safe no-op when `len == 0`.
 * Allows Kova FFI callers to copy runtime-allocated output into caller-owned
 * `Bytes` using strictly `unsafe(ffi)` without raw pointer arithmetic. */
void keel_rt_compress_copy_to_offset(
    uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len);

/* One-shot Sans-IO compression and bounded decompression contracts:
 *
 * Ownership:
 *   - On KEEL_COMPRESS_OK: `*out_ptr` receives a runtime-allocated buffer of
 *     `*out_len` bytes (or NULL when `*out_len == 0`). Caller MUST release
 *     non-NULL `*out_ptr` with `keel_rt_compress_free(*out_ptr)`.
 *   - On any error (< 0): `*out_ptr` is set to NULL and `*out_len` to 0.
 *   - Empty input (`in_len == 0`) may pass `in == NULL`.
 *
 * Zip-Bomb Defense:
 *   - Every decompress function executes a bounded streaming loop and aborts
 *     immediately with KEEL_COMPRESS_LIMIT_EXCEEDED (-4) if decoded output
 *     would exceed `max_output_bytes`.
 *   - Decoders NEVER trust frame content-size headers to preallocate unbounded
 *     memory and NEVER allocate output storage beyond `max_output_bytes`.
 */

int32_t keel_rt_zstd_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_zstd_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_gzip_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_gzip_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

/* Bounded multi-member gzip decompression with an explicit member-count quota.
 * `max_members == 0` disables the member-count cap (matching the 5-argument ABI).
 * Exceeding `max_output_bytes` or `max_members` returns KEEL_COMPRESS_LIMIT_EXCEEDED. */
int32_t keel_rt_gzip_decompress_limited(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    size_t max_members,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_zlib_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_zlib_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_deflate_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_deflate_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

/* LZ4 Frame Format (magic 0x184D2204, XXH32 header & content checksums). */
int32_t keel_rt_lz4_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);

int32_t keel_rt_lz4_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

#ifdef __cplusplus
}
#endif
