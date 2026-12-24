#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Private backend-agnostic C99 ABI seam for std.compress native accelerators.
 *
 * Native targets (Linux, macOS, Windows) dispatch to statically compiled C99
 * codecs for Zstandard, LZ4 (frame and block), and DEFLATE/Gzip/Zlib.
 * Freestanding / WebAssembly targets return KOVA_COMPRESS_UNAVAILABLE (-3) so
 * std.compress seamlessly runs its pure-Kova fallback with zero native bloat.
 */

enum {
    KOVA_COMPRESS_OK                =  0,
    KOVA_COMPRESS_CORRUPT_DATA      = -1,
    KOVA_COMPRESS_SYSTEM            = -2,
    KOVA_COMPRESS_UNAVAILABLE       = -3,
    KOVA_COMPRESS_OUTPUT_TOO_LARGE  = -4,
    KOVA_COMPRESS_INVALID_LEVEL     = -5,
    KOVA_COMPRESS_CHECKSUM_MISMATCH = -6,
};

enum {
    KOVA_COMPRESS_CAP_ZSTD    = 1u << 0,
    KOVA_COMPRESS_CAP_DEFLATE = 1u << 1,
    KOVA_COMPRESS_CAP_LZ4     = 1u << 2,
};

enum {
    KOVA_DEFLATE_FMT_RAW  = 0,
    KOVA_DEFLATE_FMT_GZIP = 1,
    KOVA_DEFLATE_FMT_ZLIB = 2,
};

uint32_t kova_compress_caps(void);

/* Test/diagnostic toggle: non-zero forces pure-Kova fallback without mutating process env. */
void kova_compress_set_native_disabled(int32_t disabled);

void kova_compress_free(uint8_t* ptr);

void kova_compress_copy_to_offset(
    uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len);

/* Upper-bound helpers for caller-allocated destination slices. */
size_t kova_compress_zstd_bound(size_t in_len);
size_t kova_compress_lz4_bound(size_t in_len);
size_t kova_compress_lz4_block_bound(size_t in_len);
size_t kova_compress_deflate_bound(size_t in_len);
size_t kova_compress_gzip_bound(size_t in_len);
size_t kova_compress_zlib_bound(size_t in_len);

/* Zero-copy caller-buffer one-shot APIs (`compress_into` / `decompress_into`). */
int32_t kova_compress_zstd_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_decompress_zstd_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);

int32_t kova_compress_lz4_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_decompress_lz4_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);

int32_t kova_compress_lz4_block_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_decompress_lz4_block_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);

int32_t kova_compress_deflate_into(
    int32_t format, const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_decompress_deflate_into(
    int32_t format, const uint8_t* in, size_t in_len, size_t max_members,
    uint8_t* out, size_t out_cap, size_t* out_len);

/* One-shot allocating bounded APIs (strict max_output_bytes bomb guard). */
int32_t kova_compress_zstd_alloc(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);
int32_t kova_decompress_zstd_alloc(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

int32_t kova_compress_lz4_alloc(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);
int32_t kova_decompress_lz4_alloc(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

int32_t kova_compress_deflate_alloc(
    int32_t format, const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len);
int32_t kova_decompress_deflate_alloc(
    int32_t format, const uint8_t* in, size_t in_len,
    size_t max_output_bytes, size_t max_members,
    uint8_t** out_ptr, size_t* out_len);

/* Reusable context handles for RAII @unique structs in std.compress. */
void* kova_zstd_encoder_new(int32_t level, int32_t* err_out);
void kova_zstd_encoder_free(void* handle);
int32_t kova_zstd_encoder_set_level(void* handle, int32_t level);
void kova_zstd_encoder_reset(void* handle);
int32_t kova_zstd_encoder_compress_into(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_zstd_encoder_compress_alloc(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len);

void* kova_zstd_decoder_new(int32_t* err_out);
void kova_zstd_decoder_free(void* handle);
void kova_zstd_decoder_reset(void* handle);
int32_t kova_zstd_decoder_decompress_into(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_zstd_decoder_decompress_alloc(
    void* handle, const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len);

void* kova_deflate_codec_new(int32_t level, int32_t* err_out);
void kova_deflate_codec_free(void* handle);
int32_t kova_deflate_codec_compress_into(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_deflate_codec_compress_alloc(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len);
int32_t kova_deflate_codec_decompress_into(
    void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_members,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t kova_deflate_codec_decompress_alloc(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    size_t max_output_bytes, size_t max_members,
    uint8_t** out_ptr, size_t* out_len);

#ifdef __cplusplus
}
#endif
