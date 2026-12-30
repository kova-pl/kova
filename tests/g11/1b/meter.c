#include "rt_execution_facts.h"
#include <stdlib.h>
#define CHECK(x) do { if (!(x)) abort(); } while (0)

int main(void) {
    KovaExecutionMeter m;
    kova_meter_init(&m, 42, 10, 75);
    kova_meter_transition(&m, KOVA_READY, 100, 0);
    kova_meter_transition(&m, KOVA_RUNNING, 105, 800);
    CHECK(!kova_meter_checkpoint(&m, 3, 60, KOVA_CAP_YIELD) && m.view.fuel == 7);
    CHECK(!kova_meter_checkpoint(&m, UINT64_MAX, 60, KOVA_CAP_POLL) && !m.view.fuel);
    CHECK(kova_meter_checkpoint(&m, 0, 60, KOVA_CAP_YIELD));
    kova_meter_transition(&m, KOVA_PARKED, 120, 810);
    kova_meter_transition(&m, KOVA_READY, 160, 9000);
    /* Another worker's thread clock starts lower. */
    kova_meter_transition(&m, KOVA_RUNNING, 170, 2);
    CHECK(kova_meter_checkpoint(&m, 1, 75, KOVA_CAP_YIELD) && m.view.fuel == 9);
    kova_meter_transition(&m, KOVA_CLEANUP, 180, 10);
    CHECK(!kova_meter_checkpoint(&m, 100, 100, KOVA_CAP_YIELD));
    kova_meter_transition(&m, KOVA_DROP, 185, 13);
    kova_meter_transition(&m, KOVA_FINISHED, 192, 20);
    CHECK(m.view.task_id == 42 && !m.view.unknown_flags && m.view.cpu_ns == 28);
    CHECK(m.view.ready_ns == 15 && m.view.parked_ns == 40);
    CHECK(m.view.cleanup_ns == 10 && m.view.cascade_drop_ns == 7);

    kova_meter_init(&m, 43, 0, 0);
    kova_meter_transition(&m, KOVA_READY, UINT64_MAX, 0);
    kova_meter_transition(&m, KOVA_RUNNING, 3, 10);
    CHECK(!kova_meter_checkpoint(&m, 1, 100, KOVA_CAP_YIELD));
    kova_meter_transition(&m, KOVA_PARKED, 4, 11);
    kova_meter_transition(&m, KOVA_DROP, 2, UINT64_MAX);
    CHECK(m.view.unknown_flags == (KOVA_FACT_READY | KOVA_FACT_PARKED));
    kova_meter_transition(&m, KOVA_FINISHED, 5, 12);
    CHECK(m.view.unknown_flags == KOVA_FACT_ALL);
}
