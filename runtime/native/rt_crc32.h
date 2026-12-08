#pragma once

#include <stddef.h>
#include <stdint.h>

/* IEEE CRC-32 remainder, before the final complement. The small read-only
 * table is also safe on the crash capture path. */
static inline uint32_t keel_crc32_update(uint32_t crc, const void* data, size_t size) {
    static const uint32_t nibble[] = {
        0x00000000, 0x1db71064, 0x3b6e20c8, 0x26d930ac,
        0x76dc4190, 0x6b6b51f4, 0x4db26158, 0x5005713c,
        0xedb88320, 0xf00f9344, 0xd6d6a3e8, 0xcb61b38c,
        0x9b64c2b0, 0x86d3d2d4, 0xa00ae278, 0xbdbdf21c,
    };
    const unsigned char* bytes = data;
    for (size_t i = 0; i < size; ++i) {
        crc ^= bytes[i];
        crc = nibble[crc & 15] ^ (crc >> 4);
        crc = nibble[crc & 15] ^ (crc >> 4);
    }
    return crc;
}

static inline uint32_t keel_crc32(const void* data, size_t size) {
    return ~keel_crc32_update(UINT32_MAX, data, size);
}
