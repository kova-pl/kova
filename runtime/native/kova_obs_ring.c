#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#endif
#include <kova/runtime/kova_obs.h>
#include <stdatomic.h>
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
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KOBS requires little-endian stores"
#endif

#define KOVA_OBS_FROZEN (1u << 31)
#define KOVA_OBS_MAX_WORKERS (KOVA_OBS_RING_MAX_TOTAL_BYTES / (128u * 1024u))
typedef struct {
    atomic_bool writing;
    uint64_t epoch_ticks;
    char path[4096];
    kova_obs_ring_header_t *hdr;
} kova_obs_mapping_t;

static kova_obs_mapping_t kova_obs_workers[KOVA_OBS_MAX_WORKERS];
// The high bit seals registration. The low bits publish initialized mappings.
static _Atomic(uint32_t) kova_obs_state;
static atomic_flag kova_obs_registering = ATOMIC_FLAG_INIT;
static uint32_t kova_obs_capacity, kova_obs_epoch = 1;
static uint64_t kova_obs_incarnation;
static kova_obs_ring_header_t kova_obs_template;
static _Thread_local kova_obs_mapping_t *kova_obs_local;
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
    return sizeof(kova_obs_ring_header_t) + capacity * sizeof(kova_obs_record_t);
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
    int n = snprintf(m->path, sizeof(m->path), "%s/kova_obs_%lu_%llu_%u_%u.kobs", dir, pid,
                     (unsigned long long)kova_obs_incarnation, kova_obs_epoch, id);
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
    munmap(m->hdr, kova_obs_bytes(m->hdr->slot_count));
    if (discard)
        unlink(m->path);
#endif
    m->hdr = NULL;
}

bool kova_obs_ring_init(uint64_t incarnation, const uint8_t run_id[16]) {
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
    kova_obs_ring_header_t *h = &kova_obs_template;
    *h = (kova_obs_ring_header_t){
        .magic = KOVA_OBS_RING_MAGIC, .abi_major = KOVA_OBS_ABI_MAJOR, .abi_minor = KOVA_OBS_ABI_MINOR,
        .header_bytes = sizeof(*h), .registry_version = KOVA_OBS_REGISTRY_VERSION,
        .ticks_per_second = 1000000000, .origin_ticks = kova_obs_now(),
        .slot_count = (uint32_t)count, .slot_bytes = sizeof(kova_obs_record_t),
        .clock_kind = KOVA_OBS_CLOCK_MONOTONIC_NS,
    };
#ifdef _WIN32
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    h->origin_unix_ns = ((((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime) - 116444736000000000ull) * 100;
#else
    struct timespec ts;
    if (!clock_gettime(CLOCK_REALTIME, &ts))
        h->origin_unix_ns = (uint64_t)ts.tv_sec * 1000000000u + ts.tv_nsec;
#endif
    if (run_id)
        memcpy(h->run_id, run_id, sizeof(h->run_id));
    else {
        memcpy(h->run_id, &incarnation, 8);
        memcpy(h->run_id + 8, &h->origin_unix_ns, 8);
    }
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

static kova_obs_mapping_t *kova_obs_register(uint32_t id) {
    uint32_t count = atomic_load(&kova_obs_state);
    if (count & KOVA_OBS_FROZEN)
        return NULL;
    if (!kova_obs_capacity && !kova_obs_ring_init(kova_obs_now(), NULL))
        return NULL;
    kova_obs_mapping_t *m = kova_obs_find(id);
    if (m)
        return m;
    size_t bytes = kova_obs_bytes(kova_obs_capacity);
    if (count >= KOVA_OBS_RING_MAX_TOTAL_BYTES / bytes)
        return NULL;
    m = &kova_obs_workers[count];
    if (!kova_obs_map(m, id, bytes))
        return NULL;
    kova_obs_ring_header_t *h = m->hdr;
    *h = kova_obs_template;
    h->worker_id = id;
    m->epoch_ticks = h->origin_ticks;
    atomic_init(&m->writing, false);
    if (!atomic_compare_exchange_strong(&kova_obs_state, &count, count + 1)) {
        kova_obs_unmap(m, true);
        return NULL;
    }
    return m;
}

// Keep the producer dependency in this optional archive member. The
// producer itself never references the ring or pulls its TLS into off builds.
extern void kova_obs_install(uintptr_t, uint32_t);

static void kova_obs_forward(uintptr_t address) {
    kova_obs_record_t slot;
    memcpy(&slot, (const void *)address, sizeof(slot));
    // The C writer stamps publication time. Poll end carries elapsed ns.
    kova_obs_emit(slot.event_kind, slot.flags, slot.task_id, slot.loc_id, slot.arg0, slot.arg1);
}

static void (*const kova_obs_sink)(uintptr_t) = kova_obs_forward;

const kova_obs_ring_header_t *kova_obs_ring_acquire_worker(uint32_t id) {
    while (atomic_flag_test_and_set(&kova_obs_registering)) {
    }
    kova_obs_local = kova_obs_register(id);
    kova_obs_local_epoch = kova_obs_epoch;
    atomic_flag_clear(&kova_obs_registering);
    kova_obs_install(kova_obs_local ? (uintptr_t)&kova_obs_sink : 0, 0);
    return kova_obs_local ? kova_obs_local->hdr : NULL;
}

bool kova_obs_ring_is_frozen(void) {
    return (atomic_load(&kova_obs_state) & KOVA_OBS_FROZEN) != 0;
}

// Use native atomic accesses without placing atomic types in the file ABI.
static uint64_t kova_obs_published(const kova_obs_ring_header_t *h) {
#ifdef _MSC_VER
    return (uint64_t)InterlockedCompareExchange64((volatile LONG64 *)&h->next_seq, 0, 0);
#else
    return __atomic_load_n(&h->next_seq, __ATOMIC_ACQUIRE);
#endif
}

static void kova_obs_append(kova_obs_ring_header_t *h, kova_obs_record_t record) {
    uint64_t seq = kova_obs_published(h);
    kova_obs_record_t *slots = (void *)(h + 1);
    slots[seq % h->slot_count] = record;
    if (seq >= h->slot_count - 1)
        h->dropped_events = seq - h->slot_count + 2;
#ifdef _MSC_VER
    InterlockedExchange64((volatile LONG64 *)&h->next_seq, (LONG64)(seq + 1));
#else
    __atomic_store_n(&h->next_seq, seq + 1, __ATOMIC_RELEASE);
#endif
}

static void kova_obs_write(kova_obs_mapping_t *m, kova_obs_record_t record) {
    uint64_t now = kova_obs_now();
    if (now - m->epoch_ticks >= 0xf0000000u) {
        kova_obs_append(m->hdr, (kova_obs_record_t){.event_kind = KOVA_OBS_EV_TIME_EPOCH, .arg0 = now});
        m->epoch_ticks = now;
        // Never write a second slot across a concurrent freeze.
        if (record.event_kind != KOVA_OBS_EV_RING_FREEZE && kova_obs_ring_is_frozen())
            return;
    }
    record.delta_ticks = (uint32_t)(now - m->epoch_ticks);
    kova_obs_append(m->hdr, record);
}

void kova_obs_emit(uint16_t kind, uint16_t flags, uint32_t task, uint32_t loc, uint64_t arg0, uint64_t arg1) {
    kova_obs_mapping_t *m = kova_obs_local;
    if (!m || kova_obs_local_epoch != kova_obs_epoch || kova_obs_ring_is_frozen())
        return;
    atomic_store(&m->writing, true);
    if (!kova_obs_ring_is_frozen())
        kova_obs_write(m, (kova_obs_record_t){0, kind, flags, task, loc, arg0, arg1});
    atomic_store(&m->writing, false);
}

static uint64_t kova_obs_retained(uint64_t seq, uint32_t capacity) {
    return seq < capacity ? seq : capacity - 1;
}

bool kova_obs_ring_freeze(uint32_t kind, uint64_t task, kova_obs_freeze_summary_t *out) {
    uint32_t count = atomic_fetch_or(&kova_obs_state, KOVA_OBS_FROZEN);
    if (count & KOVA_OBS_FROZEN)
        return false;
    kova_obs_freeze_summary_t summary = {.epoch = kova_obs_epoch, .workers = count};
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_ring_header_t *h = kova_obs_workers[i].hdr;
        // Never wait for an interrupted worker or overwrite its spare slot.
        // Idle rings can include the trigger as a final lifecycle record.
        kova_obs_mapping_t *m = &kova_obs_workers[i];
        if (!atomic_load(&m->writing))
            kova_obs_write(m, (kova_obs_record_t){.event_kind = KOVA_OBS_EV_RING_FREEZE,
                                                 .task_id = (uint32_t)task, .arg0 = kind, .arg1 = task});
        uint64_t seq = kova_obs_published(h);
        uint64_t kept = kova_obs_retained(seq, h->slot_count);
        summary.retained += kept;
        summary.dropped += seq - kept;
        h->flags = KOVA_OBS_FLAG_FROZEN;
    }
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_ring_header_t *h = kova_obs_workers[i].hdr;
#ifdef _WIN32
        if (!FlushViewOfFile(h, 0))
            ++summary.flush_errors;
#else
        if (msync(h, kova_obs_bytes(h->slot_count), MS_SYNC))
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
        kova_obs_unmap(m, reset || !(m->hdr->flags & KOVA_OBS_FLAG_FROZEN));
    }
    kova_obs_install(0, 0);
    kova_obs_local = NULL;
    kova_obs_capacity = 0;
    ++kova_obs_epoch;
    atomic_store(&kova_obs_state, 0);
}

void kova_obs_ring_shutdown(void) { kova_obs_close(false); }
void kova_obs_ring_test_reset(void) { kova_obs_close(true); }

static bool kova_obs_snapshot(const kova_obs_ring_header_t *h, FILE *file,
                              kova_obs_decoded_snapshot_t *out) {
    if (!out || (out->capacity && !out->slots))
        return false;
    uint64_t seq = file ? h->next_seq : kova_obs_published(h);
    uint32_t cap = h->slot_count;
    uint64_t kept = kova_obs_retained(seq, cap);
    size_t count = kept < out->capacity ? (size_t)kept : out->capacity;
    out->count = 0;
    // An interrupted writer can finish one spare slot. Derive both counters
    // from one publication and avoid reading a concurrently updated counter.
    memcpy(&out->header, h, offsetof(kova_obs_ring_header_t, next_seq));
    memcpy(&out->header.origin_ticks, &h->origin_ticks,
           offsetof(kova_obs_ring_header_t, dropped_events) - offsetof(kova_obs_ring_header_t, origin_ticks));
    out->header.next_seq = seq;
    out->header.dropped_events = seq - kept;
    out->header.slot_bytes = h->slot_bytes;
    out->header.clock_kind = h->clock_kind;
    out->header.flags = h->flags;
    size_t start = (seq - count) % cap;
    while (out->count < count) {
        size_t n = count - out->count;
        if (n > cap - start)
            n = cap - start;
        kova_obs_record_t *dst = out->slots + out->count;
        if (file) {
            if (fseek(file, (long)(sizeof(*h) + start * sizeof(*dst)), SEEK_SET) ||
                fread(dst, sizeof(*dst), n, file) != n)
                return false;
        } else {
            const kova_obs_record_t *slots = (const void *)(h + 1);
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
    kova_obs_ring_header_t h;
    bool ok = fread(&h, sizeof(h), 1, file) == 1 && !memcmp(h.magic, KOVA_OBS_RING_MAGIC, 4) &&
              h.abi_major == KOVA_OBS_ABI_MAJOR && h.abi_minor == KOVA_OBS_ABI_MINOR &&
              h.header_bytes == sizeof(h) && h.slot_bytes == sizeof(kova_obs_record_t) &&
              h.registry_version == KOVA_OBS_REGISTRY_VERSION && h.build_id_len <= sizeof(h.build_id) &&
              h.slot_count >= KOVA_OBS_RING_DEFAULT_SLOTS && h.slot_count <= KOVA_OBS_RING_MAX_SLOTS &&
              (h.flags & KOVA_OBS_FLAG_FROZEN) && !fseek(file, 0, SEEK_END) &&
              ftell(file) == (long)kova_obs_bytes(h.slot_count) && kova_obs_snapshot(&h, file, out);
    fclose(file);
    return ok;
}
