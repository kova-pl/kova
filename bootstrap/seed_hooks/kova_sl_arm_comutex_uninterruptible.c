#include <stdint.h>

#if !defined(_WIN32)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK int32_t kova_sl_arm_comutex_uninterruptible(void* mutex, void* op, void* ctx,
                                                       void* state, uint64_t* out_deadline) {
    (void)mutex; (void)op; (void)ctx; (void)state; (void)out_deadline;
    return 0;
}
