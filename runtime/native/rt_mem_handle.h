#pragma once

#include <stdbool.h>
#include <stdint.h>

#define KEEL_CUSTOM_MEM_TAG ((uintptr_t)1)

static inline bool keel_mem_handle_is_custom(const void* handle) {
    return ((uintptr_t)handle & KEEL_CUSTOM_MEM_TAG) != 0;
}
