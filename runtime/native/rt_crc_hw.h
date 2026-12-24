#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KOVA_CRC_OK = 0,
    KOVA_CRC_INVALID = -1,
    KOVA_CRC_UNAVAILABLE = -3,
};

/* Update pre-final-XOR CRC-32C (Castagnoli, reflected 0x82f63b78) or
 * CRC-32/IEEE (ISO-HDLC, reflected 0xedb88320) remainder over [data, data+len).
 * Returns KOVA_CRC_OK on native targets (writing updated remainder to *out)
 * and KOVA_CRC_UNAVAILABLE on Wasm/freestanding (triggering pure-Kova fallback). */
int32_t kova_rt_crc32c_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out);
int32_t kova_rt_crc32_ieee_update(uint32_t remainder, const uint8_t* data, size_t len, uint32_t* out);

#ifdef __cplusplus
}
#endif
