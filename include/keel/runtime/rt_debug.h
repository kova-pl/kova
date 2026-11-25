#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CRASH_PACKET_MAGIC UINT32_C(0x4c45454b) /* KEEL on the wire */
#define KEEL_CRASH_PACKET_VERSION 1
#define KEEL_CRASH_MAX_FRAMES 32
#define KEEL_CRASH_PACKET_WIRE_SIZE 636

typedef enum {
    KEEL_CRASH_CARRIER_OS = 0,
    KEEL_CRASH_CARRIER_VTHREAD = 1,
} keel_crash_carrier_kind_t;

typedef struct {
    uint32_t magic;
    uint32_t version;
    uint64_t domain_id;   /* Zero when no runtime domain is available. */
    uint64_t task_id;     /* Process-local execution record identity, zero outside a task. */
    uint64_t thread_id;   /* Native thread at the point of capture. */
    uint32_t carrier_kind;
    uint32_t frame_count;
    uint64_t timestamp_ns; /* Monotonic clock. */
    char kind[64];
    char message[256];
    uint64_t frames[KEEL_CRASH_MAX_FRAMES];
    uint64_t module_base; /* Load address of the main executable. */
} keel_crash_packet_t;

typedef keel_crash_packet_t keel_fatal_crash_packet_t;

/* Optional, potentially allocating setup on an unmanaged native thread before
 * it enters Keel. This enables live context lookup on that thread. A cold
 * native thread can capture a packet directly with native identity and PCs. */
bool keel_debug_prepare_thread(void);

/* Captures the calling execution on its live stack. Frame-pointer walking is
 * best effort. The caller supplies storage and any non-null text must be
 * readable. Capture performs no heap allocation or symbol lookup. */
void keel_debug_capture_packet(keel_crash_packet_t* out, const char* kind, const char* message);

/* Wire v1 uses little-endian fields in declaration order, then CRC-32 (IEEE).
 * Text tails and unused frames are zeroed. Decode requires the exact wire
 * length and leaves out untouched on failure. Use distinct packet/wire buffers. */
bool keel_debug_packet_encode(const keel_crash_packet_t* packet, uint8_t* wire, size_t size);
bool keel_debug_packet_decode(keel_crash_packet_t* out, const uint8_t* wire, size_t size);

/* For offline formatting, supply the matching executable (or its DWARF
 * object) and the captured main image's mapped extent from module_base.
 * Frames outside that extent have only raw addresses in v1. With a null
 * image, resolve against the current process's loaded images. */
typedef struct {
    const char* path;
    uint64_t mapped_size;
} keel_debug_image_t;

/* Diagnostic-side only. These functions may consult the loader or run a
 * symbolizer. Return the number of characters needed excluding the terminator,
 * like snprintf. A zero-sized output may be null. */
size_t keel_debug_symbolize_frame(const keel_crash_packet_t* packet, size_t frame_index,
                                  const keel_debug_image_t* image, char* out, size_t size);
size_t keel_debug_format_packet(const keel_crash_packet_t* packet, const keel_debug_image_t* image,
                                char* out, size_t size);

#ifdef __cplusplus
}
#endif
