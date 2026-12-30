#include "kova/runtime/rt_coro.h"

_Static_assert(sizeof(RuntimePressureVector) == 64 && _Alignof(KovaRuntimePressureRawV1) == 64, "raw ABI");
_Static_assert(sizeof(KovaPressureMetaV1) == 24 && _Alignof(KovaPressureMetaV1) == 8, "meta ABI");
#define OFFSET(T, field, n) _Static_assert(offsetof(T, field) == n, #field)
OFFSET(KovaRuntimePressureRawV1, active_tasks, 0);
OFFSET(KovaRuntimePressureRawV1, runqueue_depth, 8);
OFFSET(KovaRuntimePressureRawV1, steals, 16);
OFFSET(KovaRuntimePressureRawV1, parks, 24);
OFFSET(KovaRuntimePressureRawV1, io_waiters, 32);
OFFSET(KovaRuntimePressureRawV1, channel_waiters, 40);
OFFSET(KovaRuntimePressureRawV1, overload_rejections, 48);
OFFSET(KovaRuntimePressureRawV1, cleanup_in_use, 56);
OFFSET(KovaRuntimePressureRawV1, runnable_ppm, 60);
OFFSET(KovaPressureMetaV1, generation, 0);
OFFSET(KovaPressureMetaV1, timestamp_ns, 8);
OFFSET(KovaPressureMetaV1, coverage_flags, 16);
OFFSET(KovaPressureMetaV1, unknown_flags, 20);

#include <assert.h>
int main(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 1);
    KovaRuntimePressureRawV1 raw;
    KovaPressureMetaV1 first, second;
    assert(ws && !keel_ws_sched_pressure_v1(ws, &raw, NULL));
    assert(keel_ws_sched_pressure_v1(ws, &raw, &first));
    assert(!raw.active_tasks && first.unknown_flags == KOVA_PRESSURE_RUNNABLE);
    assert(first.coverage_flags == (KOVA_PRESSURE_ALL ^ KOVA_PRESSURE_RUNNABLE));
    assert(keel_ws_sched_pressure_v1(ws, &raw, &second));
    assert(second.generation > first.generation && second.timestamp_ns >= first.timestamp_ns);
    keel_ws_sched_destroy(ws);
}
