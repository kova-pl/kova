#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    int64_t generation;
    intptr_t reader;
    bool active;
    bool waiting;
} kova_pal_signal_watch;

#if defined(_WIN32)
bool kova_pal_bcrypt_random(uint8_t* out, size_t len);
bool kova_pal_signal_endpoints(SOCKET ends[2]);
#else
bool kova_pal_signal_endpoints(int ends[2]);
#endif
