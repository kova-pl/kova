#include "rt_sched_sysmon.h"

#include <stdlib.h>

bool kova_sched_sysmon_register(ready_sched_t* sched, uint32_t limit) {
    if (!limit) return true;
    if (sched->local_obs || sched->tpc || sched->sysmon || !sched->num_workers) return false;
    if (limit > KOVA_SPARE_CAP) limit = KOVA_SPARE_CAP;
    if (limit > sched->num_workers) limit = (uint32_t)sched->num_workers;
    keel_sched_sysmon_t* monitor = calloc(1, sizeof(*monitor) +
                                         sched->num_workers * sizeof(*monitor->carriers));
    if (!monitor) return false;
    monitor->sched = sched;
    monitor->limit = limit;
    sched->sysmon = monitor;
    return true;
}

void kova_sched_sysmon_stop(ready_sched_t* sched) {
    free(sched->sysmon);
    sched->sysmon = NULL;
}
