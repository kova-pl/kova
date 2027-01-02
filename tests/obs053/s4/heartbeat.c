/* White-box coverage without exporting a collector-only ABI symbol. */
#include <assert.h>
#include "../../../runtime/native/rt_heartbeat.c"

int main(void) {
    keel_carrier_heartbeat_128b_t slot = {0};
    assert(keel_carrier_hb128_record_poll(&slot, 4, 63, 1, 1, 2) == KEEL_WD_STATE_HIGH_EMPTY_SPIN);
    assert(classify_poll(4, 63, 1, 1, 2) == KEEL_WD_STATE_HIGH_EMPTY_SPIN);
    assert(classify_poll(256, 0, 0, 64, 2) == KEEL_WD_STATE_CARRIER_LOAD_SKEW);
    assert(classify_poll(256, 0, 0, UINT64_MAX, 2) == KEEL_WD_STATE_RUNNING);
    assert(classify_poll(UINT64_MAX, 64, 0, 0, 1) == KEEL_WD_STATE_RUNNING);
    assert(classify_poll(1, UINT64_MAX, 1, 0, 1) == KEEL_WD_STATE_HIGH_EMPTY_SPIN);
    assert(atomic_load(&slot.tasks_polled_total) == 4);
    assert(atomic_load(&slot.io_poll_zero_timeout_total) == 63);
    assert(atomic_load(&slot.io_poll_empty_wake_total) == 1);
    return 0;
}
