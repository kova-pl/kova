#ifndef KEEL_RT_SCHED_PARK_H
#define KEEL_RT_SCHED_PARK_H

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>

typedef struct { _Atomic uint32_t epoch, sleepers; } kova_sched_park_t;
_Static_assert(offsetof(kova_sched_park_t, sleepers) == 4, "scheduler park ABI");

uint32_t kova_sched_park_begin(kova_sched_park_t* park);
void kova_sched_park_end(kova_sched_park_t* park);
void kova_sched_park_wait(kova_sched_park_t* park, uint32_t epoch, uint64_t deadline_ns);
void kova_sched_park_publish(kova_sched_park_t* park, size_t count);
void kova_sched_os_wait(const void* word, uint32_t current, uint64_t deadline_ns);
void kova_sched_os_wake(void* word, uint32_t count);

#endif
