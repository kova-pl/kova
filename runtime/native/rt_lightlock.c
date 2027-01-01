#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "rt_lightlock.h"

#if defined(__linux__)

#include <linux/futex.h>
#include <sys/syscall.h>
#include <unistd.h>

enum { KEEL_LIGHTLOCK_SPIN_ITERS = 40u };

static inline void keel_lightlock_pause(void) {
#if defined(__x86_64__) || defined(__i386__)
    __builtin_ia32_pause();
#elif defined(__aarch64__) || defined(__arm64__)
    __asm__ __volatile__("yield" ::: "memory");
#endif
}

__attribute__((noinline))
void keel_lightlock_lock_slow(keel_lightlock_t* l) {
    /* Short bounded spin avoids kernel entry for uncontended-soon releases. */
    for (unsigned spins = 0; spins < KEEL_LIGHTLOCK_SPIN_ITERS; ++spins) {
        uint32_t s = atomic_load_explicit(&l->state, memory_order_relaxed);
        if (s == 0u) {
            uint32_t expected = 0u;
            if (atomic_compare_exchange_strong_explicit(&l->state, &expected, 1u,
                                                        memory_order_acquire,
                                                        memory_order_relaxed)) {
                return;
            }
            continue;
        }
        if (s == 2u) break;
        keel_lightlock_pause();
    }

    /* Acquire while transitioning to contended (2) so unlock knows to wake
     * any remaining parked waiter (zero lost wakeups). */
    for (;;) {
        uint32_t prev = atomic_exchange_explicit(&l->state, 2u, memory_order_acquire);
        if (prev == 0u) return;
        (void)syscall(SYS_futex, &l->state, FUTEX_WAIT_PRIVATE, 2u, NULL, NULL, 0);
    }
}

__attribute__((noinline))
void keel_lightlock_unlock_slow(keel_lightlock_t* l) {
    atomic_store_explicit(&l->state, 0u, memory_order_release);
    (void)syscall(SYS_futex, &l->state, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
}

#else

typedef int keel_lightlock_tu_anchor;

#endif
