#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#endif
#include <kova/runtime/kova_obs_ring.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#include <sddl.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#endif

_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2 && ATOMIC_INT_LOCK_FREE == 2, "lock-free ring counters required");
_Static_assert(sizeof(keel_obs_event_rec_t) == 64, "expanded event ABI");

#define KOVA_OBS_FROZEN (1u << 31)
#define KOVA_OBS_MAX_WORKERS (KOVA_OBS_RING_MAX_TOTAL_BYTES / (KOVA_OBS_RING_DEFAULT_SLOTS * 32u))
typedef struct {
    char path[4096];
    kova_obs_worker_ring_hdr_t *hdr;
} kova_obs_mapping_t;

static kova_obs_mapping_t kova_obs_workers[KOVA_OBS_MAX_WORKERS];
// The high bit seals registration. The low bits publish initialized mappings.
static _Atomic(uint32_t) kova_obs_state;
static atomic_flag kova_obs_registering = ATOMIC_FLAG_INIT;
static uint32_t kova_obs_capacity;
static _Atomic(uint32_t) kova_obs_epoch = 1;
static uint64_t kova_obs_incarnation;
static uint8_t kova_obs_build[32];
static _Thread_local kova_obs_worker_ring_hdr_t *kova_obs_local;
static _Thread_local uint32_t kova_obs_local_epoch;

static uint64_t kova_obs_now(void) {
#ifdef _WIN32
    LARGE_INTEGER ticks, freq;
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&ticks);
    return ticks.QuadPart / freq.QuadPart * 1000000000ull +
           ticks.QuadPart % freq.QuadPart * 1000000000ull / freq.QuadPart;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        return 0;
    return (uint64_t)ts.tv_sec * 1000000000u + ts.tv_nsec;
#endif
}

static size_t kova_obs_bytes(uint32_t capacity) {
    return sizeof(kova_obs_worker_ring_hdr_t) + capacity * sizeof(kova_obs_slot_v1_t);
}

static bool kova_obs_map(kova_obs_mapping_t *m, uint32_t id, size_t bytes) {
    const char *dir = getenv("KOVA_OBS_RING_DIR");
#ifdef _WIN32
    char tmp[MAX_PATH + 1];
    if (!dir || !*dir) {
        DWORD len = GetTempPathA(sizeof(tmp), tmp);
        if (!len || len >= sizeof(tmp))
            return false;
        dir = tmp;
    }
    unsigned long pid = GetCurrentProcessId();
#else
#ifdef __linux__
    if (!dir || !*dir)
        dir = "/dev/shm";
#else
    if (!dir || !*dir)
        dir = "/tmp";
#endif
    unsigned long pid = (unsigned long)getpid();
#endif
    uint32_t epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_relaxed);
    int n = snprintf(m->path, sizeof(m->path), "%s/kova_obs_%lu_%llu_%u_%u.ring", dir, pid,
                     (unsigned long long)kova_obs_incarnation, epoch, id);
    if (n < 0 || (size_t)n >= sizeof(m->path))
        return false;
#ifdef _WIN32
    PSECURITY_DESCRIPTOR sd;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorA("D:P(A;;GA;;;OW)", SDDL_REVISION_1, &sd, NULL))
        return false;
    SECURITY_ATTRIBUTES sa = {sizeof(sa), sd, FALSE};
    HANDLE file = CreateFileA(m->path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ, &sa, CREATE_NEW,
                              FILE_ATTRIBUTE_NORMAL, NULL);
    LocalFree(sd);
    if (file == INVALID_HANDLE_VALUE)
        return false;
    HANDLE map = CreateFileMappingA(file, NULL, PAGE_READWRITE, 0, (DWORD)bytes, NULL);
    CloseHandle(file);
    if (map) {
        m->hdr = MapViewOfFile(map, FILE_MAP_WRITE, 0, 0, bytes);
        CloseHandle(map);
    }
    if (!m->hdr)
        DeleteFileA(m->path);
#else
    int fd = open(m->path, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0)
        return false;
    if (ftruncate(fd, (off_t)bytes) == 0) {
        void *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (p != MAP_FAILED)
            m->hdr = p;
    }
    close(fd);
    if (!m->hdr)
        unlink(m->path);
#endif
    return m->hdr != NULL;
}

static void kova_obs_unmap(kova_obs_mapping_t *m, bool discard) {
#ifdef _WIN32
    UnmapViewOfFile(m->hdr);
    if (discard)
        DeleteFileA(m->path);
#else
    munmap(m->hdr, kova_obs_bytes(m->hdr->slot_capacity));
    if (discard)
        unlink(m->path);
#endif
    m->hdr = NULL;
}

bool kova_obs_ring_init(uint64_t incarnation, const uint8_t build[32]) {
    if (atomic_load(&kova_obs_state) || kova_obs_capacity)
        return false;
    const char *s = getenv("KOVA_OBS_RING_SLOTS");
    unsigned long count = KOVA_OBS_RING_DEFAULT_SLOTS;
    if (s && *s) {
        char *end;
        count = strtoul(s, &end, 10);
        if (*end || count < KOVA_OBS_RING_DEFAULT_SLOTS || count > KOVA_OBS_RING_MAX_SLOTS)
            return false;
    }
    kova_obs_incarnation = incarnation;
    if (build)
        memcpy(kova_obs_build, build, 32);
    else
        memset(kova_obs_build, 0, 32);
    kova_obs_capacity = (uint32_t)count;
    return true;
}

size_t kova_obs_ring_mapped_bytes(void) {
    return (atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN) * kova_obs_bytes(kova_obs_capacity);
}

static kova_obs_mapping_t *kova_obs_find(uint32_t id) {
    uint32_t count = atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN;
    for (uint32_t i = 0; i < count; ++i)
        if (kova_obs_workers[i].hdr->worker_id == id)
            return &kova_obs_workers[i];
    return NULL;
}

const char *kova_obs_ring_worker_path(uint32_t id) {
    kova_obs_mapping_t *m = kova_obs_find(id);
    return m ? m->path : NULL;
}

static kova_obs_worker_ring_hdr_t *kova_obs_register(uint32_t id) {
    uint32_t count = atomic_load(&kova_obs_state);
    if (count & KOVA_OBS_FROZEN)
        return NULL;
    if (!kova_obs_capacity && !kova_obs_ring_init(kova_obs_now(), NULL))
        return NULL;
    kova_obs_mapping_t *m = kova_obs_find(id);
    if (m)
        return m->hdr;
    size_t bytes = kova_obs_bytes(kova_obs_capacity);
    if (count >= KOVA_OBS_RING_MAX_TOTAL_BYTES / bytes)
        return NULL;
    m = &kova_obs_workers[count];
    if (!kova_obs_map(m, id, bytes))
        return NULL;
    kova_obs_worker_ring_hdr_t *h = m->hdr;
    memcpy(h->magic, KOVA_OBS_RING_MAGIC, 8);
    h->version = KOVA_OBS_RING_VERSION;
    h->worker_id = id;
    h->process_incarnation = kova_obs_incarnation;
    memcpy(h->build_id, kova_obs_build, 32);
    h->slot_capacity = kova_obs_capacity;
    atomic_init(&h->publish_seq, 0);
    atomic_init(&h->dropped, 0);
    atomic_init(&h->frozen_epoch, 0);
    if (!atomic_compare_exchange_strong(&kova_obs_state, &count, count + 1)) {
        kova_obs_unmap(m, true);
        return NULL;
    }
    return h;
}

// Keep the producer dependency in this optional archive member. The
// producer itself never references the ring or pulls its TLS into off builds.
extern void kova_obs_install(uintptr_t, uint32_t);

static void kova_obs_forward(uintptr_t address) {
    kova_obs_slot_v1_t slot;
    memcpy(&slot, (const void *)address, sizeof(slot));
    // The C writer stamps publication time. Poll end carries elapsed ns.
    kova_obs_emit_slot(slot.site_id, slot.kind, slot.aux, slot.task_id, slot.arg0, slot.arg1);
}

static void (*const kova_obs_sink)(uintptr_t) = kova_obs_forward;

const kova_obs_worker_ring_hdr_t *kova_obs_ring_acquire_worker(uint32_t id) {
    while (atomic_flag_test_and_set(&kova_obs_registering)) {
    }
    kova_obs_local = kova_obs_register(id);
    kova_obs_local_epoch = kova_obs_local ? atomic_load_explicit(&kova_obs_epoch, memory_order_acquire) : 0;
    atomic_flag_clear(&kova_obs_registering);
    kova_obs_install(kova_obs_local ? (uintptr_t)&kova_obs_sink : 0, 0);
    return kova_obs_local;
}

bool kova_obs_ring_binding_live(const kova_obs_worker_ring_hdr_t *hdr) {
    if (!hdr)
        return false;
    uint32_t epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_acquire);
    return kova_obs_local == hdr && kova_obs_local_epoch == epoch;
}

void kova_obs_emit_slot(uint16_t site, uint8_t kind, uint8_t aux, uint64_t task, uint64_t arg0,
                        uint32_t arg1) {
    kova_obs_worker_ring_hdr_t *h = kova_obs_local;
    if (kova_obs_local_epoch != atomic_load_explicit(&kova_obs_epoch, memory_order_acquire) || !h ||
        atomic_load(&kova_obs_state) & KOVA_OBS_FROZEN)
        return;
    uint64_t seq = atomic_load_explicit(&h->publish_seq, memory_order_relaxed);
    kova_obs_slot_v1_t *slots = (void *)(h + 1);
    slots[seq % h->slot_capacity] = (kova_obs_slot_v1_t){kova_obs_now(), task, arg0, arg1, site, kind, aux};
    if (seq >= h->slot_capacity - 1)
        atomic_store_explicit(&h->dropped, seq - h->slot_capacity + 2, memory_order_relaxed);
    atomic_store_explicit(&h->publish_seq, seq + 1, memory_order_release);
}

static uint64_t kova_obs_retained(uint64_t seq, uint32_t capacity) {
    return seq < capacity ? seq : capacity - 1;
}

bool kova_obs_ring_freeze(uint32_t kind, uint64_t task, kova_obs_freeze_summary_t *out) {
    uint32_t count = atomic_fetch_or(&kova_obs_state, KOVA_OBS_FROZEN);
    if (count & KOVA_OBS_FROZEN)
        return false;
    uint32_t epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_acquire);
    kova_obs_freeze_summary_t summary = {.epoch = epoch, .workers = count};
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_worker_ring_hdr_t *h = kova_obs_workers[i].hdr;
        // An interrupted writer can finish at most one more slot. It lies
        // outside this capacity-1 window. Never wait for that writer.
        uint64_t seq = atomic_load_explicit(&h->publish_seq, memory_order_acquire);
        uint64_t kept = kova_obs_retained(seq, h->slot_capacity);
        h->frozen_seq = seq;
        h->trigger_kind = kind;
        h->trigger_task_id = task;
        summary.retained += kept;
        summary.dropped += seq - kept;
        atomic_store_explicit(&h->frozen_epoch, epoch, memory_order_release);
    }
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_worker_ring_hdr_t *h = kova_obs_workers[i].hdr;
#ifdef _WIN32
        if (!FlushViewOfFile(h, 0))
            ++summary.flush_errors;
#else
        if (msync(h, kova_obs_bytes(h->slot_capacity), MS_SYNC))
            ++summary.flush_errors;
#endif
    }
    if (out)
        *out = summary;
    return !summary.flush_errors;
}

static void kova_obs_close(bool reset) {
    uint32_t count = atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN;
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_mapping_t *m = &kova_obs_workers[i];
        kova_obs_unmap(m, reset || !atomic_load(&m->hdr->frozen_epoch));
    }
    kova_obs_install(0, 0);
    kova_obs_local = NULL;
    kova_obs_local_epoch = 0;
    kova_obs_capacity = 0;
    uint32_t next_epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_relaxed) + 1;
    if (!next_epoch)
        next_epoch = 1;
    atomic_store_explicit(&kova_obs_epoch, next_epoch, memory_order_release);
    atomic_store(&kova_obs_state, 0);
}

void kova_obs_ring_shutdown(void) { kova_obs_close(false); }
void kova_obs_ring_test_reset(void) { kova_obs_close(true); }

void kova_obs_slot_expand_v1(const kova_obs_slot_v1_t *s, const kova_obs_worker_ring_hdr_t *h,
                             keel_obs_event_rec_t *out, uint32_t *mask) {
    *out = (keel_obs_event_rec_t){.mono_ns = s->mono_ns,
                                  .entity_id = s->task_id,
                                  .site_id = s->site_id,
                                  .worker_id = h->worker_id,
                                  .event_kind = s->kind,
                                  .flags = s->aux};
    memcpy(&out->fields[0], &s->arg0, sizeof(s->arg0));
    out->fields[1] = s->arg1;
    if (mask)
        *mask =
            KOVA_OBS_UNAVAILABLE_REQUEST_TAG | KOVA_OBS_UNAVAILABLE_GENERATION | KOVA_OBS_UNAVAILABLE_FIELD2;
}

static bool kova_obs_snapshot(const kova_obs_worker_ring_hdr_t *h, FILE *file,
                              kova_obs_decoded_snapshot_t *out) {
    if (!out || (out->capacity && !out->slots))
        return false;
    uint32_t frozen = atomic_load_explicit(&h->frozen_epoch, memory_order_acquire);
    uint64_t seq = frozen ? h->frozen_seq : atomic_load_explicit(&h->publish_seq, memory_order_acquire);
    uint32_t cap = h->slot_capacity;
    uint64_t kept = kova_obs_retained(seq, cap);
    size_t count = kept < out->capacity ? (size_t)kept : out->capacity;
    out->count = 0;
    // Copy immutable metadata only. Live counters may still advance once.
    memcpy(&out->header, h, offsetof(kova_obs_worker_ring_hdr_t, publish_seq));
    atomic_init(&out->header.publish_seq, seq);
    atomic_init(&out->header.dropped, seq - kept);
    atomic_init(&out->header.frozen_epoch, frozen);
    out->header.trigger_kind = frozen ? h->trigger_kind : 0;
    out->header.trigger_task_id = frozen ? h->trigger_task_id : 0;
    out->header.frozen_seq = frozen ? seq : 0;
    size_t start = (seq - count) % cap;
    while (out->count < count) {
        size_t n = count - out->count;
        if (n > cap - start)
            n = cap - start;
        kova_obs_slot_v1_t *dst = out->slots + out->count;
        if (file) {
            if (fseek(file, (long)(sizeof(*h) + start * sizeof(*dst)), SEEK_SET) ||
                fread(dst, sizeof(*dst), n, file) != n)
                return false;
        } else {
            const kova_obs_slot_v1_t *slots = (const void *)(h + 1);
            memcpy(dst, slots + start, n * sizeof(*dst));
        }
        out->count += n;
        start = 0;
    }
    return true;
}

bool kova_obs_ring_read_worker_snapshot(uint32_t id, kova_obs_decoded_snapshot_t *out) {
    kova_obs_mapping_t *m = kova_obs_find(id);
    return m && kova_obs_snapshot(m->hdr, NULL, out);
}

bool kova_obs_ring_decode_file(const char *path, kova_obs_decoded_snapshot_t *out) {
    FILE *file = path ? fopen(path, "rb") : NULL;
    if (!file)
        return false;
    kova_obs_worker_ring_hdr_t h;
    bool ok = fread(&h, sizeof(h), 1, file) == 1 && !memcmp(h.magic, KOVA_OBS_RING_MAGIC, 8) &&
              h.version == KOVA_OBS_RING_VERSION && h.slot_capacity >= KOVA_OBS_RING_DEFAULT_SLOTS &&
              h.slot_capacity <= KOVA_OBS_RING_MAX_SLOTS && atomic_load(&h.frozen_epoch) &&
              h.frozen_seq <= atomic_load(&h.publish_seq) && !fseek(file, 0, SEEK_END) &&
              ftell(file) == (long)kova_obs_bytes(h.slot_capacity) && kova_obs_snapshot(&h, file, out);
    fclose(file);
    return ok;
}
