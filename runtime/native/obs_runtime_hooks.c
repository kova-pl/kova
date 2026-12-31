#include "obs_runtime_hooks.h"

uint64_t obs_next_incarnation(void) {
    static _Atomic uint64_t next = 1;
    return atomic_fetch_add_explicit(&next, 1, memory_order_relaxed);
}
