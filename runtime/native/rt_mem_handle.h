#pragma once

#include <stdbool.h>
#include <stdint.h>

#define KOVA_CUSTOM_MEM_TAG ((uintptr_t)1)

static inline bool kova_mem_handle_is_custom(const void* handle) {
    return ((uintptr_t)handle & KOVA_CUSTOM_MEM_TAG) != 0;
}
