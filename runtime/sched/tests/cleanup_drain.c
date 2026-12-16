// Link against keel_rt and kova_rt_core. Do not use NDEBUG.
#include "keel/runtime/rt_keel_abi.h"
#include <assert.h>
#include <stdint.h>

static void fail_at_exit(void *arg) {
    int64_t manager = *(int64_t *)arg;
    assert(keel_vthread_destroy_checked(manager) == -1);
    assert(!keel_vthread_report_cleanup_failure(manager, 0));
    assert(keel_vthread_report_cleanup_failure(manager, 42));
    assert(!keel_vthread_report_cleanup_failure(manager, 43));
}

static void checked_retirement(int workers) {
    int64_t manager = workers ? keel_vthread_isolated_create(workers, 1)
                              : keel_vthread_local_create(1);
    assert(manager > 0);
    assert(!keel_vthread_spawn_native(manager, fail_at_exit, &manager));
    // Local execution starts inside destruction, after ordinary lookup stops.
    assert(keel_vthread_destroy_checked(manager) == 42);
    assert(keel_vthread_destroy_checked(manager) == -1);
    assert(!keel_vthread_report_cleanup_failure(manager, 44));
}

int main(void) {
    for (int i = 0; i < 20; ++i) {
        checked_retirement(0);
        checked_retirement(2);
    }
}
