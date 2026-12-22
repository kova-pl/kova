#include <stdint.h>

#if !defined(_WIN32)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void keel_bytes_commit(int64_t handle, int64_t length) {
    (void)handle; (void)length;
}
