#pragma once

#include <stddef.h>

#if defined(_MSC_VER) && !defined(__clang__)
#include <windows.h>
/* MSVC's C headers do not declare max_align_t. Use the CRT's heap alignment. */
#define KEEL_MALLOC_ALIGNMENT MEMORY_ALLOCATION_ALIGNMENT
#else
#define KEEL_MALLOC_ALIGNMENT _Alignof(max_align_t)
#endif
