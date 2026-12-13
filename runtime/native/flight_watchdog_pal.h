#ifndef KEEL_FLIGHT_WATCHDOG_PAL_H
#define KEEL_FLIGHT_WATCHDOG_PAL_H

#include "keel/runtime/rt_obs_stub.h"

typedef struct {
    int64_t cpu_quota, cpu_period, mem_max;
    int64_t nivcsw, majflt, minflt;
    uint32_t cpu_some, io_full, available, cpu_full;
} keel_flight_pressure_sample_t;

typedef struct {
    uint64_t since, sequence;
    uint32_t active;
} keel_flight_heartbeat_sample_t;

typedef struct {
    uint64_t (*clock)(void);
    bool (*wait_next)(void);
    bool (*sample_pressure)(keel_flight_pressure_sample_t *);
    uintptr_t (*read_heartbeat)(const keel_obs_shm_header_t *, uint32_t, keel_flight_heartbeat_sample_t *);
} keel_flight_watchdog_ops_t;

int32_t keel_obs_flight_classify(uint64_t since, uint32_t active, uint64_t now, uint64_t last_tick, uintptr_t pressure);
void keel_obs_flight_watchdog_run(const keel_obs_shm_header_t *header, uintptr_t pressure, uint32_t carriers,
                                  const keel_flight_watchdog_ops_t *ops, keel_flight_pressure_sample_t *sample,
                                  keel_flight_heartbeat_sample_t *heartbeat);

#endif
