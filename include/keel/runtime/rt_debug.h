#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CRASH_PACKET_MAGIC UINT32_C(0x4c45454b) /* KEEL on the wire */
#define KEEL_CRASH_PACKET_VERSION 1
#define KEEL_CRASH_PACKET_V2_VERSION 2
#define KEEL_CRASH_MAX_FRAMES 32
#define KEEL_CRASH_PACKET_WIRE_SIZE 636
#define KEEL_CRASH_MAX_IMAGES 16
#define KEEL_DEBUG_IMAGE_NAME_SIZE 128
#define KEEL_DEBUG_IMAGE_BUILD_ID_SIZE 64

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

/* Pre-registered loaded-image records. Addresses are runtime addresses; the
 * slide is the difference between the mapped image and its link-time base.
 * The table is written without a lock and only copied by the crash path. */
typedef struct {
    uint32_t image_id; /* Non-zero. Stable for the process lifetime. */
    uint32_t flags;    /* KEEL_DEBUG_IMAGE_MAIN for the main executable. */
    uint64_t base_addr;
    uint64_t size; /* Zero when the mapped extent is unknown. */
    uint64_t slide;
    char name[KEEL_DEBUG_IMAGE_NAME_SIZE];
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE];
} keel_debug_image_record_t;

#define KEEL_DEBUG_IMAGE_MAIN UINT32_C(1)

typedef struct {
    uint64_t pc;
    uint64_t rel_addr; /* pc - image base, or 0 when no image matched. */
    uint32_t image_id;
    uint32_t reserved;
} keel_crash_frame_v2_t;

/* Crash packet v2 carries the pre-registered image table alongside raw PCs.
 * It is a separate type so the v1 in-memory and wire formats stay frozen. */
typedef struct {
    uint32_t magic;
    uint32_t version;
    uint64_t domain_id;
    uint64_t task_id;
    uint64_t thread_id;
    uint32_t carrier_kind;
    uint32_t frame_count;
    uint64_t timestamp_ns;
    char kind[64];
    char message[256];
    uint32_t image_count;
    uint32_t reserved;
    keel_debug_image_record_t images[KEEL_CRASH_MAX_IMAGES];
    keel_crash_frame_v2_t frames[KEEL_CRASH_MAX_FRAMES];
    uint64_t module_base;
} keel_crash_packet_v2_t;

#define KEEL_CRASH_PACKET_V2_WIRE_SIZE (sizeof(keel_crash_packet_v2_t) + 4)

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

/* Registers (or returns the identity of) a loaded image. Safe to call from
 * normal runtime setup at any time; never from a signal handler. */
bool keel_debug_register_image(const char* name, uint64_t base_addr, uint64_t size,
                               const char* build_id);

/* Copies the pre-registered image table. Returns the number of images in the
 * table (which may exceed capacity). Lazily performs loader discovery once. */
size_t keel_debug_snapshot_images(keel_debug_image_record_t* out, size_t capacity);

/* Captures a v2 packet with the calling execution's frames and the currently
 * pre-registered images. Performs no allocation, locking, symbol lookup, or
 * loader discovery; only loader state prepared earlier is copied. */
void keel_debug_capture_packet_v2(keel_crash_packet_v2_t* out, const char* kind,
                                  const char* message);

/* Fixed-size little-endian wire encoding with CRC-32 (IEEE), mirroring v1. */
bool keel_debug_packet_v2_encode(const keel_crash_packet_v2_t* packet, uint8_t* wire, size_t size);
bool keel_debug_packet_v2_decode(keel_crash_packet_v2_t* out, const uint8_t* wire, size_t size);

#if !defined(KEEL_WASM_MINIMAL)
/* Configures one process-wide output file and prepares the calling thread's
 * alternate signal stack on POSIX. A null path uses KEEL_CRASH_OUT. The
 * first configured path wins. Runtime workers prepare their own alternate
 * stacks on entry. Windows supports controlled traps through the same file. */
bool keel_debug_install_crash_handlers(const char* out_path);
/* Prepare the calling thread's alternate stack when capture is configured.
 * Safe to repeat. Leaves carrier bindings alone and has no effect on Windows. */
void keel_debug_prepare_thread_stack(void);
#if !defined(_WIN32)
/* Captures up to capacity PCs on the calling stack without allocating. */
size_t keel_debug_capture_pcs(uint64_t* pcs, size_t capacity);
#endif
#endif

#define KEEL_FATAL_TRAP_MAGIC UINT32_C(0x50415254) /* TRAP on the wire */
#define KEEL_FATAL_TRAP_VERSION 1
#define KEEL_FATAL_TRAP_NO_CLEANUP UINT32_MAX
#define KEEL_FATAL_TRAP_MAX_CLEANUP_DEPTH 1024

typedef struct {
    uint32_t trap_kind;
    uint32_t holding_shared_lock;
    uint32_t cleanup_depth; /* Saturates at KEEL_FATAL_TRAP_MAX_CLEANUP_DEPTH. */
    uint32_t cleanup_top_kind;
    uint64_t async_site_id; /* Current suspend point, zero when unavailable. */
    uint64_t flight_seq;    /* Zero when no flight recorder is available. */
} keel_fatal_trap_summary_t;

#if !defined(KEEL_WASM_MINIMAL)
typedef struct {
    keel_crash_packet_v2_t crash; /* Common capture fields, including kind and message. */
    keel_fatal_trap_summary_t summary;
} keel_fatal_trap_packet_v1_t;

/* Same field order as v2 up to module_base, with TRAP/version 1 in the
 * header, then the summary in declaration order, then one IEEE CRC-32.
 * The decoded crash member uses the regular v2 in-memory tag. */
#define KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE (KEEL_CRASH_PACKET_V2_WIRE_SIZE + 32)
bool keel_debug_fatal_trap_packet_encode(const keel_fatal_trap_packet_v1_t* packet,
                                       uint8_t* wire, size_t size);
bool keel_debug_fatal_trap_packet_decode(keel_fatal_trap_packet_v1_t* out,
                                       const uint8_t* wire, size_t size);
#endif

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

/* Offline, async-signal-safe formatting for v2. Frames are written as
 * `module+0xOFFSET` with the raw PC and image id alongside, which is directly
 * usable with `atos -l <base> <pc>` or `llvm-symbolizer --relative-address`. */
size_t keel_debug_format_packet_v2(const keel_crash_packet_v2_t* packet, char* out, size_t size);

#ifdef __cplusplus
}
#endif
