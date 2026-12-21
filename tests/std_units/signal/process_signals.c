#if !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#include <stdbool.h>
#include <stdint.h>
#include <pthread.h>
#include <signal.h>

static struct sigaction previous_term;

int signal_test_save_term_handler(void) {
    return sigaction(SIGTERM, NULL, &previous_term);
}

int signal_test_check_term_handler(int watching) {
    struct sigaction current;
    if (sigaction(SIGTERM, NULL, &current) != 0) return -1;
    return (current.sa_handler != previous_term.sa_handler) == watching ? 0 : -1;
}

int signal_test_raise_interrupt(void) {
    return raise(SIGINT);
}

int signal_test_raise_coalesced_term(void) {
    sigset_t blocked, previous;
    if (sigemptyset(&blocked) != 0 || sigaddset(&blocked, SIGTERM) != 0) return -1;
    if (pthread_sigmask(SIG_BLOCK, &blocked, &previous) != 0) return -1;

    // raise() targets this thread. Both raises happen while SIGTERM is pending.
    int raised = sigismember(&previous, SIGTERM) == 0 &&
        raise(SIGTERM) == 0 && raise(SIGTERM) == 0;
    int restored = pthread_sigmask(SIG_SETMASK, &previous, NULL);
    return raised && restored == 0 ? 0 : -1;
}
#else
// The Windows test uses the public synthetic hook instead of POSIX handlers.
int signal_test_save_term_handler(void) { return -1; }
int signal_test_check_term_handler(int watching) {
    (void)watching;
    return -1;
}
int signal_test_raise_interrupt(void) { return -1; }
int signal_test_raise_coalesced_term(void) { return -1; }
#endif

// The immutable seed compiler predates the runtime test seam. Its linked
// fixture supplies a weak fallback so the updated test remains linkable.
#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
void keel_signal_test_arm_wait_and_trap(void);

#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
void keel_signal_test_arm_wait_and_trap(void) {
    extern bool keel_sched_obs_begin_resource_wait(uint16_t kind, uintptr_t resource);
    extern void keel_trap(const char *message);
    (void)keel_sched_obs_begin_resource_wait(5, (uintptr_t)1);
    keel_trap("signal await trap");
}
