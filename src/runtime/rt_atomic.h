#pragma once

#include <stdatomic.h>

#if defined(_MSC_VER) && !defined(__clang__) && (defined(_M_X64) || defined(_M_ARM64))
/* MSVC's experimental C11 atomics support naturally aligned objects with
 * power-of-two sizes through eight bytes, even when the header reports 1. */
#define KEEL_ATOMIC_ALWAYS_LOCK_FREE(type, lock_free) \
    ((lock_free) >= 1 && sizeof(_Atomic(type)) <= 8 && \
     (sizeof(_Atomic(type)) & (sizeof(_Atomic(type)) - 1)) == 0 && \
     _Alignof(_Atomic(type)) >= sizeof(_Atomic(type)))
#else
#define KEEL_ATOMIC_ALWAYS_LOCK_FREE(type, lock_free) ((lock_free) == 2)
#endif
