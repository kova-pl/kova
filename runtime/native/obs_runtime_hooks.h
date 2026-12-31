#ifndef KOVA_OBS_RUNTIME_HOOKS_H
#define KOVA_OBS_RUNTIME_HOOKS_H
#include <stdint.h>
#include <stdbool.h>
#include <stdatomic.h>

enum { OBS_LOCK_EMPTY, OBS_LOCK_FREE, OBS_LOCK_HELD, OBS_LOCK_UNKNOWN };
typedef struct {
    _Atomic uintptr_t key;
    _Atomic uint64_t version, resource_gen, hold_gen, owner_task, owner_incarnation, acquired_mono_ns;
    _Atomic uint32_t hold_site, state;
} obs_lock_cell_t;
typedef struct {
    uint64_t seq, mono_ns, resource_id, resource_gen, hold_gen, task_id, task_incarnation, wait_gen;
    uint32_t site_id;
    uint16_t action, flags;
    uint64_t observed_owner;
} obs_lock_lifecycle_t;
_Static_assert(sizeof(obs_lock_cell_t) == 64, "ownership cell");
_Static_assert(sizeof(obs_lock_lifecycle_t) == 80, "lock lifecycle");
uint64_t obs_next_incarnation(void);
void obs_meter_missing(uint64_t id, uint64_t gen);

#include "task_envelope.h"
#include <kova/runtime/kova_obs_v3.h>

typedef struct {
    _Atomic uint64_t version, task_id64, incarnation, poll_seq, poll_started_ns, last_progress_ns;
    _Atomic uint64_t cpu_started_ns, dispatch_seq, yield_seq;
    _Atomic uint32_t state, site_id;
    uint8_t padding[48];
} obs_live_poll_t;
_Static_assert(sizeof(obs_live_poll_t) == 128, "live poll stride");
enum { OBS_LIVE_CAPACITY = 4096 };
typedef struct {
    uint64_t task_id64, incarnation, poll_seq, poll_started_ns, lower_bound_ns, cpu_started_ns;
    uint32_t site_id;
} obs_live_sample_t;
typedef struct obs_poll_frame {
    struct obs_poll_frame* parent;
    obs_identity_v3_t identity;
    uint64_t started, cpu, nested, nested_cpu, sequence;
    uint32_t site;
} obs_poll_frame_t;
_Static_assert(sizeof(obs_poll_frame_t) <= 128, "stackless poll scratch");
bool obs_live_read(unsigned index, uint64_t now, obs_live_sample_t* out);
void obs_live_publish(const obs_poll_frame_t* frame, uint64_t now);
void obs_poll_enter(obs_poll_frame_t* frame, uint64_t started, uint32_t site);
uint64_t obs_poll_leave(uint64_t end, uint16_t reason);
void obs_poll_elevated(bool enabled);
uint64_t obs_poll_omitted(void);
obs_identity_v3_t obs_task_identity(uint64_t task, const keel_task_envelope_64b_t* envelope);
void obs_runtime_event(uint16_t kind, uint64_t task, uint32_t site, uint64_t a, uint64_t b, uint16_t reason);
void obs_wait_event(uint16_t kind, const keel_task_envelope_64b_t* target, uint64_t object,
                    uint64_t wait_gen, uint16_t reason);

enum {
    OBS_SPAWN = 0x1100, OBS_ENQUEUE = 0x1102, OBS_STEAL = 0x1104, OBS_TPC = 0x1106,
    OBS_IO = 0x1108, OBS_RUNNABLE = 0x110a, OBS_LOCK = 0x110c, OBS_CHANNEL = 0x110e,
    OBS_ARENA = 0x1110, OBS_CANCEL = 0x1112, OBS_RELEASE = 0x1114, OBS_RETIRE = 0x1115,
    OBS_LOSER = 0x1116, OBS_CLEANUP = 0x1117, OBS_JOIN = 0x111a, OBS_COMPLETE = 0x111e
};
enum {
    OBS_PARENT = 1, OBS_TICKET = 2, OBS_RESOURCE = 4, OBS_PEER = 8, OBS_WAIT = 16,
    OBS_TERMINAL = 32, OBS_WIN = 64, OBS_CANCELLED = 128, OBS_OWNER = 256,
    OBS_NO_PROVENANCE = 0x800
};
bool kova_obs_active(void);
void obs_edge(uint16_t kind, const obs_identity_v3_t* id, uint64_t a, uint64_t b,
              obs_extension_v3_t ext);
uint16_t obs_enqueue(obs_identity_v3_t id, uint64_t queue, uint64_t depth, uint16_t lane,
                     uint64_t admission, uint64_t wait, uint16_t reason);
void obs_dequeue(uint16_t index);
void obs_transfer(uint16_t index, uint32_t victim, uint32_t thief, uint32_t ordinal, uint16_t method);
void obs_sl_enqueue(void* task, uint64_t admission, uint16_t reason);
void obs_sl_dequeue(void* task);

enum { OBS_OK, OBS_CANCELED, OBS_FAILED };
void obs_operation(uint16_t kind, uint64_t resource, uint64_t ticket, uint64_t task,
                   uint64_t a, uint64_t b, uint64_t aux, uint16_t detail, uint16_t outcome);
void obs_episode(uint16_t kind, uint64_t resource, uint64_t task,
                 uint64_t bytes, uint64_t budget, uint16_t detail);
void obs_mutex(uintptr_t key, uint64_t task, uint64_t generation, uint32_t site,
               int action, uint64_t wait);
#endif
