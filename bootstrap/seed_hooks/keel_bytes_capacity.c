#include <stdint.h>

#if !defined(_WIN32)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK int64_t keel_bytes_capacity(int64_t handle) {
    (void)handle;
    return 0;
}
