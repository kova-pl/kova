#include <stdint.h>

#if !defined(_WIN32)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void keel_tcp_close(int64_t fd) {
    (void)fd;
}
