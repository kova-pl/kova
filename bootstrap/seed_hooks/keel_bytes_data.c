#include <stdint.h>

#if !defined(_WIN32)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void* keel_bytes_data(int64_t handle) {
    (void)handle;
    return 0;
}
