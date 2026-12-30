#ifndef KOVA_RT_TPC_AFFINITY_H
#define KOVA_RT_TPC_AFFINITY_H

#include <stdint.h>

typedef enum {
    KOVA_TPC_UNAVAILABLE = 0,
    KOVA_TPC_ADVISORY = 1,
    KOVA_TPC_PINNED = 2
} kova_tpc_affinity_t;

/* Bind the calling carrier to the ordinal in the allowed processor set.
 * cpu is a logical processor number only for a hard binding. */
kova_tpc_affinity_t kova_tpc_bind(uint32_t ordinal, int32_t* cpu);

#endif
