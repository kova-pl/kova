#ifndef KEEL_OBS_FLIGHT_RECORDER_H
#define KEEL_OBS_FLIGHT_RECORDER_H

#include "keel/runtime/rt_obs_stub.h"

#if defined(__linux__) || defined(__APPLE__)
#include <fcntl.h>
#include <stdatomic.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define KEEL_OBS_SHM_MIN_BYTES (4u * 1024u * 1024u)
#define KEEL_OBS_SHM_MAX_BYTES (8u * 1024u * 1024u)

enum {
    KEEL_FLIGHT_ERR_BREADCRUMB = 0x100,
    KEEL_FLIGHT_LOG_WARN,
    KEEL_FLIGHT_LOG_ERROR,
};

#if defined(__linux__)
#include "carrier_heartbeat.h"
#include "keel/runtime/rt_sync.h"

void keel_obs_flight_start(void);
bool keel_obs_flight_lock_wait(const keel_mutex_holder64_t* lock, uint64_t waiter, uint32_t site,
                               uint64_t* owner);
bool keel_obs_flight_lock_tracking(void);
typedef enum {
    KEEL_FLIGHT_MUTEX_ACQUIRE,
    KEEL_FLIGHT_MUTEX_WAIT,
    KEEL_FLIGHT_MUTEX_RETIRE,
    KEEL_FLIGHT_MUTEX_RELEASE,
} keel_flight_mutex_action_t;
typedef struct flight_mutex_owner {
    const void* lock;
    uint64_t task;
    struct flight_mutex_owner* next;
} flight_mutex_owner_t;
_Static_assert(offsetof(flight_mutex_owner_t, next) == sizeof(uintptr_t) + sizeof(uint64_t), "flight mutex owner layout");
bool keel_obs_flight_update_mutex_owner(flight_mutex_owner_t** owners, const void* lock,
                                        uint64_t task, keel_flight_mutex_action_t action,
                                        keel_obs_shm_lock_edge_t* edge);
void keel_obs_flight_comutex(const void* lock, uint64_t task, keel_flight_mutex_action_t action);
void keel_obs_record_err_site(uint32_t site_id);

typedef struct {
    _Atomic uint64_t sequence;
    _Atomic uint32_t registered;
    _Atomic uint64_t watchdog_sample;
} keel_flight_carrier_state_t;

typedef struct {
    _Atomic uint64_t sequence;
    _Atomic int64_t cpu_quota_us;
    _Atomic int64_t cpu_period_us;
    _Atomic int64_t mem_max_bytes;
    _Atomic uint64_t nivcsw_delta;
    _Atomic uint64_t majflt_delta;
    _Atomic uint64_t minflt_delta;
    _Atomic uint32_t cpu_some_bps;
    _Atomic uint32_t io_full_bps;
    _Atomic uint32_t available;
    _Atomic uint32_t cpu_full_bps;
} keel_flight_pressure_t;

typedef struct {
    uint64_t magic;
    keel_flight_pressure_t pressure;
    keel_flight_carrier_state_t carriers[KEEL_OBS_MAX_CARRIERS];
} keel_flight_watchdog_t;

#define KEEL_FLIGHT_WATCHDOG_MAGIC UINT64_C(0x4b4f565741544348)
_Static_assert(sizeof(keel_obs_shm_header_t) + sizeof(keel_flight_watchdog_t) <=
               KEEL_OBS_SHM_MIN_BYTES, "watchdog must fit the minimum flight mapping");

static inline const keel_flight_watchdog_t* keel_flight_watchdog(const keel_obs_shm_header_t* hdr) {
    return (const void*)((const char*)hdr + sizeof(*hdr));
}

keel_carrier_heartbeat_128b_t* keel_obs_flight_attach(keel_flight_carrier_state_t** state);
void keel_obs_flight_detach(keel_flight_carrier_state_t* state);

static inline bool keel_flight_read_heartbeat(const keel_obs_shm_header_t* hdr, unsigned i,
                                            keel_heartbeat_snapshot_t* out, uint64_t* sequence) {
    const keel_flight_carrier_state_t* state = &keel_flight_watchdog(hdr)->carriers[i];
    uint64_t before = atomic_load_explicit(&state->sequence, memory_order_acquire);
    if ((before & 1u) || atomic_load_explicit(&state->registered, memory_order_acquire) != 1u)
        return false;
    *out = keel_heartbeat_load(&hdr->carriers[i]);
    atomic_thread_fence(memory_order_acquire);
    *sequence = before;
    return before == atomic_load_explicit(&state->sequence, memory_order_relaxed) &&
           atomic_load_explicit(&state->registered, memory_order_relaxed) == 1u;
}
#endif

#define KEEL_FLIGHT_EVENT_FIELDS(field) \
    field(mono_ns); field(task_id_gen); field(span_id); field(kind); \
    field(site_id); field(arg0); field(arg1); field(arg2)

#define KEEL_FLIGHT_FATAL_FIELDS(field) \
    field(valid); field(trap_kind); field(site_id); field(restart_gen); field(mono_ns); \
    field(task_id_gen); field(lhs_val); field(rhs_val); field(build_id_fold32); \
    field(active_site_id); field(chaos_seed); field(transcript_hash)

static inline const keel_obs_shm_header_t* keel_flight_map_readonly(const char* path, size_t* bytes) {
    if (!path) return NULL;
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) return NULL;
    struct stat st;
    const keel_obs_shm_header_t* hdr = MAP_FAILED;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        (st.st_mode & 07777) == 0600 && st.st_size >= KEEL_OBS_SHM_MIN_BYTES &&
        st.st_size <= KEEL_OBS_SHM_MAX_BYTES) {
        *bytes = (size_t)st.st_size;
        hdr = mmap(NULL, *bytes, PROT_READ, MAP_SHARED, fd, 0);
    }
    close(fd);
    if (hdr == MAP_FAILED) return NULL;
    if (__atomic_load_n(&hdr->magic, __ATOMIC_ACQUIRE) == KEEL_OBS_SHM_MAGIC &&
        (hdr->version == KEEL_OBS_SHM_VERSION_V1 || hdr->version == KEEL_OBS_SHM_VERSION_V2) &&
        hdr->boot.magic == KEEL_BOOT_CONTRACT_MAGIC_V1 &&
        hdr->boot.header_bytes == sizeof(hdr->boot) &&
        hdr->capacity_slots == KEEL_OBS_SHM_EVENT_SLOTS &&
        hdr->recovery_class == KEEL_OBS_RECOVERY_POSTMORTEM_SHM &&
        hdr->boot.shm_mapped_bytes == *bytes)
        return hdr;
    munmap((void*)hdr, *bytes);
    return NULL;
}

static inline bool keel_flight_read_fatal(const keel_obs_shm_header_t* hdr,
                                         keel_obs_shm_fatal_v1_t* out) {
    for (unsigned attempt = 0; attempt < 8; ++attempt) {
        uint64_t before = atomic_load_explicit(&hdr->seqlock, memory_order_acquire);
        if (before & 1u) continue;
#define LOAD_FATAL(field) out->field = __atomic_load_n(&hdr->fatal_packet.field, __ATOMIC_RELAXED)
        KEEL_FLIGHT_FATAL_FIELDS(LOAD_FATAL);
#undef LOAD_FATAL
        atomic_thread_fence(memory_order_acquire);
        if (before == atomic_load_explicit(&hdr->seqlock, memory_order_relaxed))
            return !out->valid || out->restart_gen == hdr->restart_gen;
    }
    return false;
}

static inline bool keel_flight_read_event(const keel_obs_shm_header_t* hdr, uint64_t seq,
                                         keel_obs_shm_event64_t* out) {
    if (!seq) return false;
    const keel_obs_shm_event64_t* slot = &hdr->ring[(seq - 1u) % KEEL_OBS_SHM_EVENT_SLOTS];
    if (__atomic_load_n(&slot->seq, __ATOMIC_ACQUIRE) != seq) return false;
#define LOAD_EVENT(field) out->field = __atomic_load_n(&slot->field, __ATOMIC_RELAXED)
    KEEL_FLIGHT_EVENT_FIELDS(LOAD_EVENT);
#undef LOAD_EVENT
    atomic_thread_fence(memory_order_acquire);
    out->seq = seq;
    return __atomic_load_n(&slot->seq, __ATOMIC_RELAXED) == seq;
}

#endif
#endif
