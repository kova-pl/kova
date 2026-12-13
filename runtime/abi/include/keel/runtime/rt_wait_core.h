#ifndef KEEL_RT_WAIT_CORE_H
#define KEEL_RT_WAIT_CORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint64_t resource_gen;
    uint64_t wait_token;
    uint64_t in_flight_op_id;
} keel_wait_identity_t;

/* The gate is accessed only by rt.sync.wait_core. Initialize storage to zero
 * before publishing it. Retain the storage until all callbacks are drained. */
typedef struct {
    uint32_t gate;
    uint32_t padding;
    keel_wait_identity_t identity;
    int32_t state;
    uint32_t backend_pending;
} keel_wait_slot_core_t;

enum {
    KEEL_WAIT_CORE_EMPTY,
    KEEL_WAIT_CORE_IDLE,
    KEEL_WAIT_CORE_PARKED,
    KEEL_WAIT_CORE_COMPLETED,
    KEEL_WAIT_CORE_TIMED_OUT,
    KEEL_WAIT_CORE_CANCELED,
};

enum {
    KEEL_WAIT_IO_DELIVER = 1,
    KEEL_WAIT_IO_QUIESCED,
};

bool keel_wait_core_init(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);
int32_t keel_wait_core_state(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);
int32_t keel_wait_core_park(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);
int32_t keel_wait_core_settle(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op,
                              int32_t terminal);
int32_t keel_wait_core_wake(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);
int32_t keel_wait_core_cancel(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);
int32_t keel_wait_core_complete_io(keel_wait_slot_core_t*, uint64_t gen, uint64_t token, uint64_t op);

enum {
    KEEL_ADMISSION_NORMAL,
    KEEL_CLEANUP_CANCEL_PROPAGATION,
    KEEL_CLEANUP_IO_DRAIN,
    KEEL_CLEANUP_RESOURCE_RELEASE,
    KEEL_ADMISSION_LANES,
};

enum {
    KEEL_ADMIT_OK,
    KEEL_ADMIT_OVERLOADED,
    KEEL_ADMIT_CLEANUP_RESERVE,
};

typedef struct {
    uint64_t limit; /* Immutable after the ledger is published. */
#ifdef __cplusplus
    uint64_t inflight;
#else
    _Atomic(uint64_t) inflight;
#endif
} keel_admission_lane_t;

typedef struct {
    keel_admission_lane_t lanes[KEEL_ADMISSION_LANES];
} keel_cleanup_reserve_t;

int32_t keel_wait_cleanup_reserve_acquire(keel_cleanup_reserve_t*, uint8_t lane);
bool keel_wait_cleanup_reserve_release(keel_cleanup_reserve_t*, uint8_t lane);

/* Semantic event kinds pack the family and operation codes from rt.obs.events. */
enum {
    KEEL_WAIT_OBS_PARK = 0x020b,      /* WaitProtocol / WaitCommit */
    KEEL_WAIT_OBS_IO_SUBMIT = 0x0314, /* ResourceOwnership / ResourceBindOwner */
};

/* Optional sink for the calling native thread. Install and clear it on the
 * owning thread. The sink must be bounded and must not enter the wait engine. */
typedef void (*keel_wait_obs_sink_t)(void* context, uint16_t kind, keel_wait_identity_t identity);
void keel_wait_obs_set_thread_sink(keel_wait_obs_sink_t sink, void* context);

#ifdef __cplusplus
}
#else
_Static_assert(sizeof(keel_admission_lane_t) == 16, "AdmissionLane ABI");
_Static_assert(offsetof(keel_admission_lane_t, inflight) == 8, "AdmissionLane counter ABI");
_Static_assert(sizeof(keel_cleanup_reserve_t) == 64, "CleanupReserveLedger ABI");
_Static_assert(sizeof(keel_wait_identity_t) == 24, "WaitIdentity ABI");
_Static_assert(offsetof(keel_wait_slot_core_t, identity) == 8, "WaitSlotCore data ABI");
_Static_assert(sizeof(keel_wait_slot_core_t) == 40, "WaitSlotCore ABI");
#endif

#endif
