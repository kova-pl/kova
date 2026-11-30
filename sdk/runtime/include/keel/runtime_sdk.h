#ifndef KEEL_RUNTIME_SDK_H
#define KEEL_RUNTIME_SDK_H

#include <stdint.h>
#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_types.h"

/* Native C SDK revision, independent of the compiler/KIR format versions. */
#define KEEL_RUNTIME_SDK_ABI_VERSION 1u

#ifdef __cplusplus
extern "C" {
#endif

/* All sizes and offsets are bytes. This fixed-width descriptor is compiled
 * into the archive, so consumers can compare it with their own headers.
 * Additions or incompatible changes require a new SDK ABI version. */
typedef struct {
    uint32_t abi_version;
    uint32_t descriptor_size;
    uint32_t pointer_size;
    uint32_t str_size;
    uint32_t str_align;
    uint32_t str_owner_offset;
    uint32_t str_len_offset;
    uint32_t str_meta_offset;
    uint32_t layout_size;
    uint32_t layout_align;
    uint32_t allocator_size;
    uint32_t allocator_align;
    uint32_t managed_ref_size;
    uint32_t managed_ref_generation_offset;
    uint32_t vec_i64_size;
    uint32_t vec_i64_len_offset;
    uint32_t map_i64_size;
    uint32_t map_i64_seed_offset;
} keel_runtime_sdk_abi_t;

/* Borrowed immutable process-lifetime storage. Never free this pointer.
 * Check abi_version and descriptor_size before reading the other fields. */
const keel_runtime_sdk_abi_t* keel_runtime_sdk_abi(void);

#ifdef __cplusplus
}
#endif
#endif
