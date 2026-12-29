#include "rt_sched_tpc.h"

typedef struct {
    keel_reactor_t* reactor;
    keel_os_thread_id_t owner;
    int callbacks;
    bool rejected, signaled;
} probe_t;

static void expired(void* arg, keel_io_err_t status) {
    probe_t* p = arg;
    if (status == KEEL_IO_OK && keel_os_thread_is_current(p->owner) &&
        !kova_reactor_local_turn(p->reactor, 0)) ++p->callbacks;
}

static void foreign(void* arg) {
    probe_t* p = arg;
    p->rejected = !kova_reactor_local_turn(p->reactor, 0);
    p->signaled = kova_reactor_local_signal(p->reactor);
}

int main(void) {
    probe_t p = {.reactor = kova_reactor_local_create(), .owner = keel_os_thread_id()};
    if (!p.reactor) return 1;
    keel_os_thread_t other;
    if (!keel_os_thread_start(&other, foreign, &p)) return 2;
    uint64_t start = keel_monotonic_now_ns();
    if (!kova_reactor_local_turn(p.reactor, 5000000000ULL)) return 3;
    keel_os_thread_join(other);
    if (!p.rejected || !p.signaled || keel_monotonic_now_ns() - start > 2000000000ULL) return 4;
    keel_reactor_timer_t* timer = NULL;
    if (keel_reactor_sleep_async(p.reactor, 1000000, NULL, expired, &p, &timer) || !timer) return 5;
    while (!p.callbacks && keel_monotonic_now_ns() - start < 3000000000ULL)
        if (!kova_reactor_local_turn(p.reactor, 100000000)) return 6;
    keel_io_err_t status;
    if (p.callbacks != 1 || !keel_reactor_timer_poll(timer, &status) || status) return 7;
    keel_reactor_timer_release(timer);
    start = keel_monotonic_now_ns();
    if (keel_reactor_sleep_ns(p.reactor, 1000000, NULL) != KEEL_IO_OK ||
        keel_monotonic_now_ns() - start < 1000000) return 8;
    keel_reactor_destroy(p.reactor);
    return 0;
}
