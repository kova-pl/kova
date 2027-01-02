#pragma once

// Generated from the same ABI spec as rt.abi.layout_consts. The task view
// ends at its logical size, before the C offset marker named "bytes".
#include "abi_layout_asserts.h"

#define KEEL_TASK_CTX_PAYLOAD_BYTES KOVA_ABI_KEEL_TASK_CTX_PAYLOAD_BYTES
#define KEEL_TASK_INLINE_FRAME_BYTES KOVA_ABI_KEEL_TASK_INLINE_FRAME_BYTES
#define KEEL_TASK_VIEW_BYTES KOVA_ABI_KEEL_SL_TASK_LAYOUT_T_LOGICAL_SIZE
#define KEEL_TASK_PLATFORM_BYTES KOVA_ABI_SL_TASK_PLATFORM_T_SIZE
#define KEEL_TASK_SLOT_OFFSET KOVA_ABI_TASK_PLATFORM_SLAB_NEXT
#define KEEL_TASK_ALLOC_BYTES KOVA_ABI_KEEL_TASK_ALLOC_BYTES

// Allocation and physical charging must use the same rounded prefix.
#define KEEL_TASK_PLATFORM_OFFSET(n) \
    (((n) + KOVA_ABI_KEEL_TASK_ENVELOPE_BYTES - 1) & ~(size_t)(KOVA_ABI_KEEL_TASK_ENVELOPE_BYTES - 1))
#define KEEL_TASK_ALLOCATION(n) (KEEL_TASK_PLATFORM_OFFSET(n) + KEEL_TASK_PLATFORM_BYTES)

_Static_assert(KEEL_TASK_CTX_PAYLOAD_BYTES == KOVA_ABI_TASK_PLATFORM_INLINE_FRAME,
               "inline frame starts immediately after context payload");
_Static_assert(KEEL_TASK_CTX_PAYLOAD_BYTES + KEEL_TASK_INLINE_FRAME_BYTES ==
               KOVA_ABI_TASK_PLATFORM_INHERITED_CANCEL, "inline frame extent");
_Static_assert(KEEL_TASK_ALLOCATION(KEEL_TASK_VIEW_BYTES) == KEEL_TASK_ALLOC_BYTES,
               "task platform and rounded prefix must match the allocation charge");
