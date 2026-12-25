/* KOV-175: Verify KEEL_WASM_MINIMAL strips all native arena OBS metadata with zero bloat. */
#if !defined(KEEL_WASM_MINIMAL)
#error "This test target must be compiled with -DKEEL_WASM_MINIMAL=1"
#endif

#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_obs_stub.h"
#include "../../runtime/native/rt_mem_internal.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <stddef.h>
#include <stdio.h>

/* Under KEEL_WASM_MINIMAL (without wasm_atomics), keel_chunk_hdr_t contains ONLY:
 * mgr_id, generation, used_bytes, live_objects, island_flags, next, pages, origin.
 * Zero active_borrows, zero destroyed, zero arena_first_offset, zero keel_chunk_birth_t. */
typedef struct {
    uint64_t mgr_id;
    uint64_t generation;
    int64_t used_bytes;
    int64_t live_objects;
    const uint32_t* island_flags;
    void* next;
    size_t pages;
    void* origin;
} expected_wasm_minimal_chunk_hdr_t;

typedef char check_wasm_minimal_hdr_zero_bloat[
    sizeof(keel_chunk_hdr_t) == sizeof(expected_wasm_minimal_chunk_hdr_t) ? 1 : -1];

int main(void) {
    printf("[PASS] KEEL_WASM_MINIMAL zero OBS bloat verified (sizeof(keel_chunk_hdr_t)=%zu == expected=%zu)\n",
           sizeof(keel_chunk_hdr_t), sizeof(expected_wasm_minimal_chunk_hdr_t));
    return 0;
}
