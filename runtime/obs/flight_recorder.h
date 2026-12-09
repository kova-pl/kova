#ifndef KEEL_OBS_FLIGHT_RECORDER_H
#define KEEL_OBS_FLIGHT_RECORDER_H

#include "keel/runtime/rt_obs_stub.h"

#if defined(__linux__)
#include <fcntl.h>
#include <stdatomic.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define KEEL_OBS_SHM_MIN_BYTES (4u * 1024u * 1024u)
#define KEEL_OBS_SHM_MAX_BYTES (8u * 1024u * 1024u)

enum { KEEL_FLIGHT_ERR_BREADCRUMB = 0x100 };

void keel_obs_flight_start(void);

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
        hdr->version == 1u && hdr->capacity_slots == KEEL_OBS_SHM_EVENT_SLOTS &&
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
