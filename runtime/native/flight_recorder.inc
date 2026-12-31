// Linux flight recorder PAL. The native runtime owns the recorder in ordinary
// applications. The transport archive builds a weak copy for standalone users.
#include "flight_recorder.h"
#include "log_export.h"
#include "kova/runtime/rt_wait_core.h"

#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/resource.h>
#include <time.h>

static uint64_t flight_monotonic_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return UINT64_MAX;
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

#include "obs_runtime_hooks.h"
enum { FLIGHT_WAITS = 4096 };
typedef struct {
    _Atomic unsigned head, tail;
    _Atomic uint64_t lease;
    uint64_t sequence;
    _Atomic uint64_t loss_seq;
    obs_lock_lifecycle_t events[256];
} flight_queue_t;
typedef struct {
    uint64_t generation, salt;
    unsigned version, capacity;
    _Atomic uint64_t lock_tracking_overflow;
    obs_lock_cell_t cells[65536];
    _Atomic uint64_t waits[FLIGHT_WAITS], parked[FLIGHT_WAITS], waiter[FLIGHT_WAITS];
    obs_lock_lifecycle_t graph[FLIGHT_WAITS];
    flight_queue_t queues[];
} flight_registry_t;

static void flight_collect_edges(void);
static void flight_unregister(void* binding);
static _Thread_local struct flight_binding {
    uint64_t generation, lease;
    unsigned index;
} flight_binding;
static pthread_key_t flight_key;
static pthread_once_t flight_key_once = PTHREAD_ONCE_INIT;
static bool flight_key_ready;

static void flight_create_key(void) {
    flight_key_ready = pthread_key_create(&flight_key, flight_unregister) == 0;
}
static uint64_t flight_next_id(void);
typedef struct flight_writer {
    keel_obs_shm_oob_handle_t* handle;
    uint64_t cursor;
    _Atomic(struct flight_writer*) next;
    _Atomic unsigned pins;
    flight_registry_t* registry;
} flight_writer_t;

/* A lookup epoch protects the list until a publisher pins its chosen writer.
 * Serialize epoch advances so closes can drain the old lookup slot before
 * reusing it. Publication holds only the chosen writer's pin. */
/* Pad static mutex storage to 64 bytes so a musl-compiled libkova_rt.a
 * (40-byte pthread_mutex_t on aarch64) linked against glibc (48 bytes) never
 * overflows adjacent static storage. */
typedef union {
    pthread_mutex_t native;
    uint64_t _abi_pad[8];
} flight_os_mutex_t;
_Static_assert(sizeof(flight_os_mutex_t) >= 48,
               "flight_os_mutex_t must fit both musl and glibc pthread_mutex_t on Linux");
static flight_os_mutex_t flight_lock_storage = { .native = PTHREAD_MUTEX_INITIALIZER };
static flight_os_mutex_t flight_retire_lock_storage = { .native = PTHREAD_MUTEX_INITIALIZER };
#define flight_lock (flight_lock_storage.native)
#define flight_retire_lock (flight_retire_lock_storage.native)
static atomic_flag flight_fatal_busy = ATOMIC_FLAG_INIT;
static atomic_flag flight_process_fatal_busy = ATOMIC_FLAG_INIT;
static _Atomic(keel_obs_shm_header_t*) flight_process_fatal_mapping;
_Static_assert(ATOMIC_POINTER_LOCK_FREE == 2 && ATOMIC_LLONG_LOCK_FREE == 2 &&
               ATOMIC_LONG_LOCK_FREE == 2 && ATOMIC_INT_LOCK_FREE == 2,
               "flight fatal publication requires lock-free atomics");
static _Atomic(flight_writer_t*) flight_writers;
static _Atomic(flight_writer_t*) flight_active;
static _Atomic unsigned flight_lookup_epoch;
static _Atomic unsigned flight_lookup_pins[2];
static _Atomic(flight_writer_t*) process_flight_writer;
static keel_obs_shm_oob_handle_t process_flight;
static pid_t process_flight_pid;

static bool flight_try_fatal(void) {
    return !atomic_flag_test_and_set_explicit(&flight_fatal_busy, memory_order_acquire);
}

static void flight_release_fatal(void) {
    atomic_flag_clear_explicit(&flight_fatal_busy, memory_order_release);
}

static flight_writer_t* flight_find_writer(const keel_obs_shm_oob_handle_t* handle) {
    for (flight_writer_t* writer = atomic_load(&flight_writers); writer;
         writer = atomic_load(&writer->next))
        if (writer->handle == handle) return writer;
    return NULL;
}

static void flight_unpin(flight_writer_t* writer) {
    atomic_fetch_sub(&writer->pins, 1u);
}

static flight_writer_t* flight_pin(const keel_obs_shm_oob_handle_t* handle) {
    if (!atomic_load_explicit(handle ? &flight_writers : &flight_active, memory_order_relaxed))
        return NULL;
    unsigned epoch;
    _Atomic unsigned* lookups;
    for (;;) {
        epoch = atomic_load(&flight_lookup_epoch);
        lookups = &flight_lookup_pins[epoch % 2u];
        atomic_fetch_add(lookups, 1u);
        if (epoch == atomic_load(&flight_lookup_epoch)) break;
        atomic_fetch_sub(lookups, 1u);
    }
    flight_writer_t* writer = handle ? flight_find_writer(handle) : atomic_load(&flight_active);
    if (writer) atomic_fetch_add(&writer->pins, 1u);
    atomic_fetch_sub(lookups, 1u);
    return writer;
}

static void flight_drop(keel_obs_shm_header_t* hdr) {
    atomic_fetch_add_explicit(&hdr->dropped_events, 1u, memory_order_relaxed);
}

static int keel_obs_open_private_dir(const char* path) {
    if (!path) return -1;
    int fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) == 0 && st.st_uid == geteuid() && (st.st_mode & 07777) == 0700)
        return fd;
    close(fd);
    return -1;
}

/* R-Boot: Provision `$XDG_RUNTIME_DIR/kova/<uid>` with strict 0700 + euid ownership check. */
int keel_obs_resolve_xdg_runtime_dir(char *out_dir, size_t cap) {
    if (!out_dir || cap < 64u) return -1;
    uid_t uid = geteuid();
    const char *xdg = getenv("XDG_RUNTIME_DIR");
    char parent_dir[256];
    if (xdg && xdg[0] == '/') {
        int n0 = snprintf(parent_dir, sizeof(parent_dir), "%s/kova", xdg);
        if (n0 <= 0 || (size_t)n0 >= sizeof(parent_dir)) return -1;
        int base = keel_obs_open_private_dir(xdg);
        if (base < 0) return -1;
        (void)mkdirat(base, "kova", 0700);
        close(base);
        int parent = keel_obs_open_private_dir(parent_dir);
        if (parent < 0) return -1;
        close(parent);
        int n1 = snprintf(out_dir, cap, "%s/%u", parent_dir, (unsigned)uid);
        if (n1 <= 0 || (size_t)n1 >= cap) return -1;
    } else {
        int n1 = snprintf(out_dir, cap, "/tmp/kova-xdg-%u", (unsigned)uid);
        if (n1 <= 0 || (size_t)n1 >= cap) return -1;
    }
    (void)mkdir(out_dir, 0700);
    int dir = keel_obs_open_private_dir(out_dir);
    if (dir < 0) return -1;
    close(dir);
    return 0;
}

static int64_t keel_obs_read_int64_file(const char *path) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf) - 1u);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = '\0';
    if (strncmp(buf, "max", 3) == 0) return -1;
    char *end = NULL;
    long long v = strtoll(buf, &end, 10);
    return (end != buf && v > 0) ? (int64_t)v : -1;
}

static void keel_obs_read_cgroup_cpu_max(int64_t *out_quota_us, int64_t *out_period_us) {
    *out_quota_us = -1;
    *out_period_us = 100000;
    int fd = open("/sys/fs/cgroup/cpu.max", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return;
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf) - 1u);
    close(fd);
    if (n <= 0) return;
    buf[n] = '\0';
    if (strncmp(buf, "max", 3) == 0) return;
    long long q = -1, p = 100000;
    if (sscanf(buf, "%lld %lld", &q, &p) >= 1 && q > 0) {
        *out_quota_us = (int64_t)q;
        if (p > 0) *out_period_us = (int64_t)p;
    }
}

uint32_t keel_obs_flight_boot_flags(uint8_t opt_level, bool shared, int64_t mem_max, int64_t mem_cap,
                                   int64_t cpu_quota, int64_t cpu_period, uint32_t carriers,
                                   uint64_t fd_limit, uint64_t min_fds);

void keel_obs_populate_boot_contract_v1(keel_boot_contract_header_v1_t *boot,
                                        uint8_t opt_level,
                                        uint8_t recovery_class,
                                        int is_shared_file,
                                        size_t shm_mapped_bytes,
                                        int64_t configured_mem_cap_bytes,
                                        uint32_t configured_carriers,
                                        uint64_t required_min_fds,
                                        uint32_t build_id_fold32,
                                        uint64_t site_table_hash,
                                        int64_t override_cgroup_mem_max) {
    if (!boot) return;
    memset(boot, 0, sizeof(*boot));
    boot->magic = KEEL_BOOT_CONTRACT_MAGIC_V1;
    boot->header_bytes = (uint32_t)sizeof(*boot);
    boot->pid = (uint32_t)getpid();
    boot->euid = (uint32_t)geteuid();
    boot->boot_mono_ns = flight_monotonic_now();
    boot->opt_level = opt_level;
    boot->recovery_class = recovery_class;
    boot->build_id_fold32 = build_id_fold32;
    boot->site_table_hash = site_table_hash;
    boot->shm_mapped_bytes = (uint64_t)shm_mapped_bytes;
    boot->configured_mem_cap_bytes = configured_mem_cap_bytes;
    boot->configured_carrier_threads = configured_carriers;
    boot->required_min_fds = required_min_fds;

    boot->cgroup_mem_max_bytes = override_cgroup_mem_max > 0
        ? override_cgroup_mem_max
        : keel_obs_read_int64_file("/sys/fs/cgroup/memory.max");
    keel_obs_read_cgroup_cpu_max(&boot->cgroup_cpu_quota_us, &boot->cgroup_cpu_period_us);

    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0) {
        boot->rlimit_nofile_soft = (uint64_t)rl.rlim_cur;
    }

    boot->boot_flags = keel_obs_flight_boot_flags(opt_level, is_shared_file != 0,
        boot->cgroup_mem_max_bytes, configured_mem_cap_bytes, boot->cgroup_cpu_quota_us,
        boot->cgroup_cpu_period_us, configured_carriers, boot->rlimit_nofile_soft, required_min_fds);
}

static int flight_open(keel_obs_shm_oob_handle_t* out, const char* dir_path,
                          const char* file_path, size_t requested_bytes,
                          uint32_t restart_gen, int force_fallocate_fail) {
    if (!out) return -1;
    memset(out, 0, sizeof(*out));
    out->fd = -1;
    flight_writer_t* writer = calloc(1, sizeof(*writer));
    if (!writer) return -1;

    size_t map_bytes = requested_bytes;
    if (map_bytes < KEEL_OBS_SHM_MIN_BYTES) map_bytes = KEEL_OBS_SHM_MIN_BYTES;
    if (map_bytes > KEEL_OBS_SHM_MAX_BYTES) map_bytes = KEEL_OBS_SHM_MAX_BYTES;
    if (map_bytes < sizeof(keel_obs_shm_header_t)) map_bytes = sizeof(keel_obs_shm_header_t);

    int shared_ok = 0;
    int dir = keel_obs_open_private_dir(dir_path);
    if (dir >= 0) {
        size_t prefix = strlen(dir_path);
        const char* name = NULL;
        if (file_path && strncmp(file_path, dir_path, prefix) == 0 && file_path[prefix] == '/')
            name = file_path + prefix + 1;
        if (name && *name && !strchr(name, '/')) {
            int fd = openat(dir, name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
            if (fd >= 0) {
                int rc;
                do {
                    rc = force_fallocate_fail ? ENOSPC : posix_fallocate(fd, 0, (off_t)map_bytes);
                } while (rc == EINTR);
                void* p = (rc == 0 && fchmod(fd, 0600) == 0)
                    ? mmap(NULL, map_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0) : MAP_FAILED;
                if (p != MAP_FAILED) {
                    out->hdr = p;
                    out->mapped_bytes = map_bytes;
                    out->fd = fd;
                    out->recovery_class = KEEL_OBS_RECOVERY_POSTMORTEM_SHM;
                    out->is_shared_file = 1u;
                    shared_ok = 1;
                } else {
                    unlinkat(dir, name, 0);
                    close(fd);
                }
            }
        }
        close(dir);
    }

    if (!shared_ok) {
        /* Honest fallback to MAP_PRIVATE | MAP_ANON so K8s /dev/shm exhaustion never causes SIGBUS. */
        void* p = mmap(NULL, map_bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
        if (p == MAP_FAILED) {
            free(writer);
            return -1;
        }
        out->hdr = (keel_obs_shm_header_t*)p;
        out->mapped_bytes = map_bytes;
        out->fd = -1;
        out->recovery_class = KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT;
        out->is_shared_file = 0u;
    }

    uint8_t compiled_opt =
#if defined(__OPTIMIZE__)
        2u;
#else
        0u;
#endif
    keel_obs_populate_boot_contract_v1(&out->hdr->boot, compiled_opt, (uint8_t)out->recovery_class,
                                       shared_ok, map_bytes, 0, 1u, 64u, 0u, 0u, -1);
    out->hdr->version = KEEL_OBS_SHM_VERSION_V2;
    out->hdr->restart_gen = restart_gen;
    out->hdr->recovery_class = out->recovery_class;
    out->hdr->capacity_slots = KEEL_OBS_SHM_EVENT_SLOTS;
    atomic_init(&out->hdr->edge_sequence, 0);
    atomic_store_explicit(&out->hdr->seqlock, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->write_cursor, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->dropped_events, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->allocator_active_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->allocator_resident_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->allocator_fragmentation_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->unattributed_offheap_gap_bytes, 0u, memory_order_relaxed);
    memset(&out->hdr->fatal_packet, 0, sizeof(out->hdr->fatal_packet));
    keel_flight_watchdog_t* watchdog = (void*)((char*)out->hdr + sizeof(*out->hdr));
    watchdog->magic = KEEL_FLIGHT_WATCHDOG_MAGIC;
    out->hdr->carrier_count = KEEL_OBS_MAX_CARRIERS;
    for (uint32_t i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i)
        out->hdr->carriers[i].carrier_id = i;
    __atomic_store_n(&out->hdr->magic, KEEL_OBS_SHM_MAGIC, __ATOMIC_RELEASE);
    if (out == &process_flight) {
        pthread_once(&flight_key_once, flight_create_key);
        long cpus = sysconf(_SC_NPROCESSORS_ONLN);
        unsigned cap = cpus > 128 && cpus <= 2048 ? (unsigned)cpus * 2 : 256;
        flight_registry_t* r = calloc(1, sizeof(*r) + cap * sizeof(flight_queue_t));
        if (r) {
            r->capacity = cap;
            r->generation = flight_next_id();
            r->version = 2;
            r->salt = (uintptr_t)r ^ flight_monotonic_now();
            writer->registry = r;
        }
    }
    writer->handle = out;
    atomic_init(&writer->pins, 0u);
    pthread_mutex_lock(&flight_lock);
    while (!flight_try_fatal()) sched_yield();
    atomic_init(&writer->next, atomic_load(&flight_writers));
    atomic_store(&flight_writers, writer);
    atomic_store(&flight_active, writer);
    if (out == &process_flight) {
        process_flight_writer = writer;
        atomic_store_explicit(&flight_process_fatal_mapping, out->hdr, memory_order_release);
    }
    flight_release_fatal();
    pthread_mutex_unlock(&flight_lock);
    return 0;
}

int keel_obs_shm_oob_open(keel_obs_shm_oob_handle_t* out, const char* dir_path,
                          const char* file_path, size_t requested_bytes,
                          uint32_t restart_gen, int force_fallocate_fail) {
    return flight_open(out, dir_path, file_path, requested_bytes, restart_gen, force_fallocate_fail);
}

#include "flight_watchdog.inc"

static void flight_close_process(void) {
    if (getpid() == process_flight_pid) keel_obs_shm_oob_close(&process_flight);
}

extern void kova_heartbeat_set_flight_active(bool active);
static void flight_open_process(void) {
    const char* enabled = getenv("KEEL_OBS_FLIGHT_RECORDER");
    if (!enabled || strcmp(enabled, "1") != 0) return;
    char dir[512];
    char path[640];
    const uint64_t now = flight_monotonic_now();
    const char* shared_path = NULL;
    if (keel_obs_resolve_xdg_runtime_dir(dir, sizeof(dir)) == 0) {
        int n = snprintf(path, sizeof(path), "%s/flight-%u-%llu.shm", dir,
                         (unsigned)getpid(), (unsigned long long)now);
        if (n > 0 && (size_t)n < sizeof(path)) shared_path = path;
    }
    if (keel_obs_shm_oob_open(&process_flight, shared_path ? dir : NULL, shared_path,
                               KEEL_OBS_SHM_MIN_BYTES, (uint32_t)(now ^ (now >> 32)), 0) != 0)
        return;
    process_flight_pid = getpid();
    if (atexit(flight_close_process) != 0) {
        flight_close_process();
        return;
    }
    pthread_mutex_lock(&flight_lock);
    if (process_flight_writer) {
        flight_start_watchdog(process_flight.hdr);
        kova_heartbeat_set_flight_active(true);
    }
    pthread_mutex_unlock(&flight_lock);
}

void keel_obs_flight_start(void) {
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, flight_open_process);
}

static void flight_publish_event(flight_writer_t* writer, const keel_obs_shm_event64_t* ev) {
    keel_obs_shm_header_t* hdr = writer->handle->hdr;
    uint64_t idx = writer->cursor;
    if (idx >= hdr->capacity_slots) flight_drop(hdr);
    writer->cursor = idx + 1u;
    keel_obs_shm_event64_t* slot = &hdr->ring[idx % KEEL_OBS_SHM_EVENT_SLOTS];
    __atomic_store_n(&slot->seq, 0u, __ATOMIC_RELAXED);
    atomic_thread_fence(memory_order_release);
#define STORE_EVENT(field) __atomic_store_n(&slot->field, ev->field, __ATOMIC_RELAXED)
    KEEL_FLIGHT_EVENT_FIELDS(STORE_EVENT);
#undef STORE_EVENT
    __atomic_store_n(&slot->seq, idx + 1u, __ATOMIC_RELEASE);
    atomic_store_explicit(&hdr->write_cursor, idx + 1u, memory_order_release);
}

static inline flight_writer_t* flight_try_event(const keel_obs_shm_oob_handle_t* handle) {
    flight_writer_t* writer = flight_pin(handle);
    if (!writer) return NULL;
    if (pthread_mutex_trylock(&flight_lock) == 0) return writer;
    flight_drop(writer->handle->hdr);
    flight_unpin(writer);
    return NULL;
}

static inline void flight_finish_event(flight_writer_t* writer, const keel_obs_shm_event64_t* event) {
    flight_publish_event(writer, event);
    pthread_mutex_unlock(&flight_lock);
    flight_unpin(writer);
}

static void flight_submit_event(const keel_obs_shm_oob_handle_t* h, const keel_obs_shm_event64_t* ev) {
    flight_writer_t* writer = flight_try_event(h);
    if (writer) flight_finish_event(writer, ev);
}

void keel_obs_shm_oob_publish_event(keel_obs_shm_oob_handle_t* h, const keel_obs_shm_event64_t* ev) {
    if (h && ev) flight_submit_event(h, ev);
}

static inline void flight_publish_wait(uint16_t kind, keel_wait_identity_t id) {
    flight_writer_t* writer = flight_try_event(NULL);
    if (!writer) return;
    const keel_obs_shm_event64_t event = {
        .mono_ns = flight_monotonic_now(), .kind = kind,
        .arg0 = id.resource_gen, .arg1 = id.wait_token, .arg2 = id.in_flight_op_id,
    };
    flight_finish_event(writer, &event);
}

#if defined(KEEL_FLIGHT_TASK_CAUSAL)
// Companion to KEEL_FLIGHT_ERR_BREADCRUMB. The first two payload words carry
// the occurrence and root IDs. The third carries the related occurrence ID.
enum { KEEL_FLIGHT_ERR_CAUSAL_LINK = 0x103 };
#endif

void keel_obs_flight_allocator_totals(const uint64_t* active, const uint64_t* resident, size_t count,
                                      _Atomic uint64_t* published);

_Static_assert(sizeof(keel_obs_shm_lock_edge_t) == 32, "flight lock edge layout");
_Static_assert(offsetof(keel_obs_shm_header_t, allocator_resident_bytes) ==
               offsetof(keel_obs_shm_header_t, allocator_active_bytes) + 8 &&
               offsetof(keel_obs_shm_header_t, allocator_fragmentation_bytes) ==
               offsetof(keel_obs_shm_header_t, allocator_active_bytes) + 16,
               "flight allocator totals layout");

/* Only the watchdog projects to SHM. Producers never need a writer mutex or
 * a fatal-publisher guard, even for a terminal record. */
static _Atomic uint64_t flight_lifetime;
static uint64_t flight_next_id(void) {
    return atomic_fetch_add_explicit(&flight_lifetime, 1, memory_order_relaxed) + 1;
}

static flight_writer_t* flight_lock_pin(void) {
    unsigned epoch = atomic_load(&flight_lookup_epoch);
    _Atomic unsigned* pins = &flight_lookup_pins[epoch % 2];
    atomic_fetch_add(pins, 1);
    flight_writer_t* w = epoch == atomic_load(&flight_lookup_epoch) ? atomic_load(&process_flight_writer) : NULL;
    if (w) atomic_fetch_add(&w->pins, 1);
    atomic_fetch_sub(pins, 1);
    return w;
}

static void flight_loss(flight_registry_t* r) {
    atomic_fetch_add(&r->lock_tracking_overflow, 1);
}

// A retired queue cannot be claimed until the sole consumer has drained
// the final release-published head. The consumer is serialized by flight_lock.
#define FLIGHT_RETIRED UINT64_MAX
static void flight_drain(flight_registry_t* r, flight_queue_t* q) {
    bool retired = atomic_load_explicit(&q->lease, memory_order_acquire) == FLIGHT_RETIRED;
    unsigned tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
    unsigned head = atomic_load_explicit(&q->head, memory_order_acquire);
    while (tail != head) {
        obs_lock_lifecycle_t e = q->events[tail++ % 256];
        unsigned index = e.task_id % FLIGHT_WAITS;
        if (e.action == KEEL_FLIGHT_MUTEX_WAIT && r->waits[index] == e.wait_gen)
            r->graph[index] = e;
    }
    atomic_store_explicit(&q->tail, tail, memory_order_release);
    if (retired) atomic_store_explicit(&q->lease, 0, memory_order_release);
}

static void flight_unregister(void* binding) {
    struct flight_binding* b = binding;
    if (!b->lease) return;
    // TLS never retains a registry pointer across close/reopen.
    flight_writer_t* w = flight_pin(&process_flight);
    flight_registry_t* r = w ? w->registry : NULL;
    if (r && b->generation == r->generation && b->index < r->capacity) {
        flight_queue_t* q = &r->queues[b->index];
        uint64_t expected = b->lease;
        if (atomic_compare_exchange_strong(&q->lease, &expected, FLIGHT_RETIRED) &&
            pthread_mutex_trylock(&flight_lock) == 0) {
            flight_drain(r, q);
            pthread_mutex_unlock(&flight_lock);
        }
    }
    if (w) flight_unpin(w);
    b->lease = 0;
}

static flight_queue_t* flight_producer(flight_registry_t* r) {
    struct flight_binding* b = &flight_binding;
    if (b->lease && b->generation == r->generation && b->index < r->capacity &&
        atomic_load(&r->queues[b->index].lease) == b->lease)
        return &r->queues[b->index];
    if (!flight_key_ready || pthread_setspecific(flight_key, b)) return NULL;
    uint64_t lease = flight_next_id();
    for (unsigned i = 0; i < r->capacity; ++i) {
        unsigned index = (lease + i) % r->capacity;
        flight_queue_t* q = &r->queues[index];
        uint64_t empty = 0;
        if (!atomic_compare_exchange_strong(&q->lease, &empty, lease)) continue;
        *b = (struct flight_binding){r->generation, lease, index};
        return q;
    }
    return NULL;
}

static void flight_enqueue(flight_registry_t* r, obs_lock_lifecycle_t ev) {
    flight_queue_t* q = flight_producer(r);
    if (!q) goto lost;
    ev.seq = ++q->sequence;
    unsigned head = atomic_load_explicit(&q->head, memory_order_relaxed);
    if (head - atomic_load_explicit(&q->tail, memory_order_acquire) >= 256) {
        atomic_store(&q->loss_seq, ev.seq);
        goto lost;
    }
    q->events[head % 256] = ev;
    atomic_store_explicit(&q->head, head + 1, memory_order_release);
    return;
lost:
    // Ownership changes and retirements already update the canonical cells.
    // Only a lost wait/park can leave a live wait without usable evidence.
    if (ev.wait_gen)
        atomic_compare_exchange_strong(&r->waits[ev.task_id % FLIGHT_WAITS], &ev.wait_gen, 0);
    flight_loss(r);
}

static bool flight_held(obs_lock_cell_t* c, uintptr_t key, obs_lock_lifecycle_t* e) {
    uint64_t v = atomic_load(&c->version);
    if (v & 1) return false;
    if (c->key != key || c->state != OBS_LOCK_HELD || !c->owner_incarnation) return false;
    e->observed_owner = c->owner_task;
    e->resource_gen = c->resource_gen;
    e->hold_gen = c->hold_gen;
    e->site_id = c->hold_site;
    return e->observed_owner && e->resource_gen && v == atomic_load(&c->version);
}

static void flight_track(flight_registry_t* r, uintptr_t key, uint64_t task,
                         unsigned action, uint32_t site, uint64_t generation, uint64_t expected) {
    uint64_t hash = ((key >> 3) ^ r->salt) * UINT64_C(11400714819323198485);
    unsigned base = (unsigned)(hash >> 50) * 4;
    obs_lock_cell_t *match = NULL, *available = NULL;
    for (unsigned i = base; i < base + 4; ++i) {
        obs_lock_cell_t* c = &r->cells[i];
        if (c->key == key) match = c;
        if (c->state == OBS_LOCK_EMPTY || (!available && c->state == OBS_LOCK_FREE)) available = c;
    }
    bool acquire = action == KEEL_FLIGHT_MUTEX_ACQUIRE;
    bool init = action == KEEL_FLIGHT_MUTEX_INIT;
    obs_lock_cell_t* c = match ? match : (init || acquire ? available : NULL);
    if (!c) {
        if (task && r->waiter[task % FLIGHT_WAITS] == task &&
            (action == KEEL_FLIGHT_MUTEX_WAIT || action == KEEL_FLIGHT_MUTEX_RETIRE))
            r->waits[task % FLIGHT_WAITS] = 0;
        flight_loss(r);
        return;
    }
    obs_lock_lifecycle_t e = {.mono_ns=flight_monotonic_now(), .task_id=task, .task_incarnation=task,
        .resource_id=(uint64_t)(c - r->cells) + 1, .action=action, .site_id=site};
    if (action == KEEL_FLIGHT_MUTEX_WAIT || action == KEEL_FLIGHT_MUTEX_RETIRE ||
        action == KEEL_FLIGHT_MUTEX_PARK) {
        if (!task) return;
        _Atomic uint64_t* wait = &r->waits[task % FLIGHT_WAITS];
        unsigned index = task % FLIGHT_WAITS;
        if (action != KEEL_FLIGHT_MUTEX_WAIT && r->waiter[index] != task) return;
        if (action == KEEL_FLIGHT_MUTEX_RETIRE) {
            e.wait_gen = atomic_exchange(wait, 0);
            if (e.wait_gen) flight_enqueue(r, e);
            return;
        }
        if (action == KEEL_FLIGHT_MUTEX_PARK) {
            e.wait_gen = *wait;
            if (!e.wait_gen) return;
            r->parked[index] = e.wait_gen;
            flight_enqueue(r, e);
            return;
        }
        if (r->waiter[index] == task) atomic_store(wait, 0);
        if (!flight_held(c, key, &e) || (generation && e.resource_gen != generation) ||
            (expected && expected != e.observed_owner)) return;
        e.site_id = site; // Wait events carry the waiting site, not the hold site.
        e.wait_gen = flight_next_id();
        r->waiter[index] = task;
        atomic_store(wait, e.wait_gen);
        flight_enqueue(r, e);
        return;
    }
    uint64_t v = c->version;
    if ((v & 1) || !atomic_compare_exchange_strong(&c->version, &v, v + 1)) {
        flight_loss(r);
        return;
    }
    // Recheck under the reservation. A different address may have claimed
    // this way between the set scan and our CAS.
    if ((match && c->key != key) || (!match && c->state == OBS_LOCK_HELD) ||
        (!init && !acquire && c->state != OBS_LOCK_HELD)) {
        c->version = v + 2;
        flight_loss(r);
        return;
    }
    if (init || !match || (acquire && (c->state != OBS_LOCK_FREE || (generation && generation != c->resource_gen)))) {
        c->state = OBS_LOCK_UNKNOWN;
        c->key = key;
        c->resource_gen = generation ? generation : flight_next_id();
        c->hold_gen = 0;
    }
    if (acquire) {
        ++c->hold_gen;
        c->acquired_mono_ns = e.mono_ns;
        c->hold_site = site;
    }
    e.resource_gen = c->resource_gen;
    e.hold_gen = c->hold_gen;
    e.observed_owner = acquire ? task : c->owner_task;
    c->owner_task = acquire ? task : 0;
    c->owner_incarnation = acquire ? task : 0;
    c->state = acquire ? OBS_LOCK_HELD : OBS_LOCK_FREE;
    c->version = v + 2;
    if (!init) flight_enqueue(r, e);
}

bool keel_obs_flight_lock_tracking(void) {
    return atomic_load_explicit(&process_flight_writer, memory_order_relaxed) != NULL;
}

bool keel_obs_flight_lock_wait(const keel_mutex_holder64_t* lock, uint64_t waiter, uint32_t site,
                               uint64_t* owner) {
    flight_writer_t* w = flight_lock_pin();
    if (!w) return false;
    unsigned action = waiter ? KEEL_FLIGHT_MUTEX_WAIT : KEEL_FLIGHT_MUTEX_RELEASE;
    if (waiter && atomic_load(&lock->state) == 1) *owner = atomic_load(&lock->owner_task_id_gen);
    if (w->registry && (!waiter || *owner))
        flight_track(w->registry, (uintptr_t)lock, waiter, action, site, lock->resource_gen, *owner);
    flight_unpin(w);
    return true;
}

void keel_obs_flight_comutex(const void* lock, uint64_t task, keel_flight_mutex_action_t action) {
    flight_writer_t* w = flight_lock_pin();
    if (!w) return;
    if (w->registry) {
        bool holder = action == KEEL_FLIGHT_HOLDER_ACQUIRE;
        const keel_mutex_holder64_t* h = lock;
        flight_track(w->registry, (uintptr_t)lock, task, holder ? KEEL_FLIGHT_MUTEX_ACQUIRE : action,
                     holder ? atomic_load(&h->hold_site_id) : 0, holder ? h->resource_gen : 0, 0);
    }
    flight_unpin(w);
}

static void flight_collect_edges(void) {
    if (pthread_mutex_trylock(&flight_lock)) return;
    flight_writer_t* w = process_flight_writer;
    flight_registry_t* r = w ? w->registry : NULL;
    if (!r) goto done;
    for (unsigned i = 0; i < r->capacity; ++i)
        if (atomic_load(&r->queues[i].lease)) flight_drain(r, &r->queues[i]);
    keel_obs_shm_header_t* hdr = w->handle->hdr;
    keel_obs_shm_lock_edge_t edges[KEEL_OBS_MAX_LOCK_EDGES];
    uint32_t n = 0;
    for (unsigned i = 0; i < FLIGHT_WAITS; ++i) {
        obs_lock_lifecycle_t* e = &r->graph[i];
        if (!e->wait_gen) continue;
        obs_lock_cell_t* c = &r->cells[e->resource_id - 1];
        obs_lock_lifecycle_t held;
        if (r->waits[i] != e->wait_gen || r->waiter[i] != e->task_id || !flight_held(c, c->key, &held) ||
            held.resource_gen != e->resource_gen || held.hold_gen != e->hold_gen ||
            held.observed_owner != e->observed_owner) {
            *e = (obs_lock_lifecycle_t){0};
            continue;
        }
        if (r->parked[i] != e->wait_gen) continue;
        if (n < KEEL_OBS_MAX_LOCK_EDGES)
            edges[n++] = (keel_obs_shm_lock_edge_t){
                .valid=1, .resource_id=(uint32_t)e->resource_id, .hold_site_id=held.site_id,
                .wait_site_id=e->site_id, .owner_task_id_gen=e->observed_owner, .waiter_task_id_gen=e->task_id};
    }
    // The watchdog is the only edge writer. Even a signal interrupting
    // this copy must be able to publish a readable fatal packet.
    atomic_fetch_add(&hdr->edge_sequence, 1);
#ifdef KEEL_FLIGHT_TEST_EDGE_COPY
    KEEL_FLIGHT_TEST_EDGE_COPY();
#endif
    __atomic_store_n(&hdr->lock_edge_count, n, __ATOMIC_RELAXED);
    for (uint32_t i = 0; i < n; ++i) {
#define STORE_EDGE(field) __atomic_store_n(&hdr->lock_edges[i].field, edges[i].field, __ATOMIC_RELAXED)
        STORE_EDGE(valid);
        STORE_EDGE(resource_id);
        STORE_EDGE(hold_site_id);
        STORE_EDGE(wait_site_id);
        STORE_EDGE(owner_task_id_gen);
        STORE_EDGE(waiter_task_id_gen);
#undef STORE_EDGE
    }
    atomic_fetch_add_explicit(&hdr->edge_sequence, 1, memory_order_release);
done:
    pthread_mutex_unlock(&flight_lock);
}

#if defined(KEEL_FLIGHT_TASK_CAUSAL)
void kova_obs_publish_causal_site(uint32_t site_id, const keel_task_causal_slot_t* causal) {
    if (!causal) return;
    const keel_failure_cause_t* failure = &causal->failure;
#else
void keel_obs_record_err_site(uint32_t site_id) {
#endif
    flight_writer_t* writer = flight_try_event(NULL);
    if (!writer) return;
    const keel_obs_shm_event64_t event = {
        .mono_ns = flight_monotonic_now(), .kind = KEEL_FLIGHT_ERR_BREADCRUMB, .site_id = site_id,
#if defined(KEEL_FLIGHT_TASK_CAUSAL)
        .task_id_gen = keel_carrier_current_owner_id(),
        .span_id = keel_obs_task_envelope_current()->span_id,
        /* KEEL_FLIGHT_ERR_BREADCRUMB payload in the fixed 64-byte event ABI. */
        .arg0 = failure->occurrence_id,
        .arg1 = failure->root_occurrence_id,
        .arg2 = failure->cause_tag,
#endif
    };
#if defined(KEEL_FLIGHT_TASK_CAUSAL)
    if (causal->related_occurrence_id && site_id == failure->site_id) {
        keel_obs_shm_event64_t link = event;
        link.kind = KEEL_FLIGHT_ERR_CAUSAL_LINK;
        link.arg2 = causal->related_occurrence_id;
        flight_publish_event(writer, &link);
    }
#endif
    flight_finish_event(writer, &event);
}

#if defined(KEEL_FLIGHT_TASK_CAUSAL)
void keel_obs_record_err_site(uint32_t site_id) {
    const keel_task_causal_slot_t* slot = keel_task_causal_note_site(site_id);
    if (slot) kova_obs_publish_causal_site(site_id, slot);
}
#endif

void keel_obs_flight_log_anchor(const keel_obs_log_anchor_t* anchor) {
    flight_writer_t* writer = flight_try_event(NULL);
    if (!writer) return;
    const keel_obs_shm_event64_t event = {
        .mono_ns = anchor->mono_ns, .task_id_gen = anchor->task_id_gen, .span_id = anchor->span_id,
        .kind = anchor->severity == 2u ? KEEL_FLIGHT_LOG_WARN : KEEL_FLIGHT_LOG_ERROR,
        .site_id = anchor->site_id, .arg0 = anchor->log_seq,
        .arg1 = anchor->trace_id_hi, .arg2 = anchor->trace_id_lo,
    };
    flight_finish_event(writer, &event);
}

static void flight_publish_fatal(keel_obs_shm_header_t* hdr, keel_obs_shm_fatal_v1_t fatal) {
    uint64_t seq = atomic_load_explicit(&hdr->seqlock, memory_order_relaxed);
    atomic_store_explicit(&hdr->seqlock, seq + 1u, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    fatal.valid = 1u;
    fatal.restart_gen = hdr->restart_gen;
#define STORE_FATAL(field) __atomic_store_n(&hdr->fatal_packet.field, fatal.field, __ATOMIC_RELAXED)
    KEEL_FLIGHT_FATAL_FIELDS(STORE_FATAL);
#undef STORE_FATAL
    atomic_store_explicit(&hdr->seqlock, seq + 2u, memory_order_release);
}

static inline void flight_record_process_fatal(uint32_t trap_kind, uint64_t task_id) {
    keel_obs_shm_header_t* hdr = atomic_load_explicit(&flight_process_fatal_mapping, memory_order_acquire);
    if (!hdr || (uint32_t)getpid() != hdr->boot.pid) return;
    if (atomic_flag_test_and_set_explicit(&flight_process_fatal_busy, memory_order_acquire)) {
        flight_drop(hdr);
        return;
    }
    if (!__atomic_load_n(&hdr->fatal_packet.valid, __ATOMIC_RELAXED)) {
        flight_publish_fatal(hdr, (keel_obs_shm_fatal_v1_t){
            .trap_kind = trap_kind, .task_id_gen = task_id, .mono_ns = flight_monotonic_now(),
        });
    } else {
        flight_drop(hdr);
    }
    atomic_flag_clear_explicit(&flight_process_fatal_busy, memory_order_release);
}

static void flight_publish_writer_fatal(flight_writer_t* writer, keel_obs_shm_fatal_v1_t fatal) {
    const bool process = writer->handle == &process_flight;
    if (process && atomic_flag_test_and_set_explicit(&flight_process_fatal_busy, memory_order_acquire)) {
        flight_drop(writer->handle->hdr);
        return;
    }
    flight_publish_fatal(writer->handle->hdr, fatal);
    if (process) atomic_flag_clear_explicit(&flight_process_fatal_busy, memory_order_release);
}

static flight_writer_t* flight_begin_fatal(flight_writer_t* writer) {
    if (!writer) return NULL;
    if (flight_try_fatal()) return writer;
    flight_drop(writer->handle->hdr);
    flight_unpin(writer);
    return NULL;
}

void keel_obs_shm_oob_record_fatal_trap(keel_obs_shm_oob_handle_t* h, uint32_t trap_kind,
                                        uint32_t site_id, uint64_t mono_ns,
                                        uint64_t task_id_gen, uint64_t lhs_val, uint64_t rhs_val) {
    if (!h) return;
    flight_writer_t* writer = flight_begin_fatal(flight_pin(h));
    if (!writer) return;
    flight_publish_writer_fatal(writer, (keel_obs_shm_fatal_v1_t){
        .trap_kind = trap_kind, .site_id = site_id, .active_site_id = site_id,
        .mono_ns = mono_ns, .task_id_gen = task_id_gen, .lhs_val = lhs_val, .rhs_val = rhs_val,
    });
    flight_release_fatal();
    flight_unpin(writer);
}

static void flight_publish_invariant(flight_writer_t* writer,
                                     uint32_t site_id, uint32_t build_id_fold32,
                                     uint64_t chaos_seed, uint64_t transcript_hash,
                                     uint64_t lhs_val, uint64_t rhs_val) {
    flight_publish_writer_fatal(writer, (keel_obs_shm_fatal_v1_t){
        .trap_kind = KEEL_OBS_TRAP_INVARIANT_VIOLATION, .site_id = site_id, .active_site_id = site_id,
        .mono_ns = flight_monotonic_now(), .build_id_fold32 = build_id_fold32,
        .chaos_seed = chaos_seed, .transcript_hash = transcript_hash, .lhs_val = lhs_val, .rhs_val = rhs_val,
    });
}

void keel_obs_shm_oob_record_invariant_fatal(keel_obs_shm_oob_handle_t* h,
                                             uint32_t active_site_id,
                                             uint32_t build_id_fold32,
                                             uint64_t chaos_seed,
                                             uint64_t transcript_hash,
                                             uint64_t lhs_val,
                                             uint64_t rhs_val) {
    if (!h) return;
    flight_writer_t* writer = flight_begin_fatal(flight_pin(h));
    if (!writer) return;
    flight_publish_invariant(writer, active_site_id, build_id_fold32, chaos_seed,
                                 transcript_hash, lhs_val, rhs_val);
    flight_release_fatal();
    flight_unpin(writer);
}

void keel_obs_record_global_invariant_fatal(uint32_t active_site_id, uint32_t build_id_fold32,
                                            uint64_t chaos_seed, uint64_t transcript_hash,
                                            uint64_t lhs_val, uint64_t rhs_val) {
    flight_writer_t* writer = flight_pin(&process_flight);
    if (!writer) writer = flight_pin(NULL);
    writer = flight_begin_fatal(writer);
    if (!writer) return;
    flight_publish_invariant(writer, active_site_id, build_id_fold32, chaos_seed,
                                 transcript_hash, lhs_val, rhs_val);
    flight_release_fatal();
    flight_unpin(writer);
}

/* R-Frag: Low-frequency (250ms-1s) background allocator fragmentation update (0 fast-path CAS). */
void keel_obs_shm_oob_sample_allocator_frag(keel_obs_shm_oob_handle_t* h,
                                            const uint64_t* thread_active_ledgers,
                                            const uint64_t* thread_resident_ledgers,
                                            size_t thread_count) {
    if (!h || !h->hdr) return;
    keel_obs_flight_allocator_totals(thread_active_ledgers, thread_resident_ledgers, thread_count,
                                     &h->hdr->allocator_active_bytes);
}

int keel_obs_shm_oob_read_ro(const char* file_path, keel_obs_shm_fatal_v1_t* out_fatal,
                             uint64_t* out_committed_count, uint32_t* out_restart_gen) {
    size_t bytes;
    const keel_obs_shm_header_t* hdr = keel_flight_map_readonly(file_path, &bytes);
    if (!hdr) return -1;
    keel_obs_shm_fatal_v1_t fatal;
    bool ok = keel_flight_read_fatal(hdr, &fatal);
    if (ok) {
        if (out_fatal) *out_fatal = fatal;
        if (out_committed_count)
            *out_committed_count = atomic_load_explicit(&hdr->write_cursor, memory_order_acquire);
        if (out_restart_gen) *out_restart_gen = hdr->restart_gen;
    }
    munmap((void*)hdr, bytes);
    return ok ? 0 : -1;
}

static void flight_close(keel_obs_shm_oob_handle_t* h) {
    if (!h) return;
    pthread_mutex_lock(&flight_retire_lock);
    pthread_mutex_lock(&flight_lock);
    while (!flight_try_fatal()) sched_yield();
    _Atomic(flight_writer_t*)* link = &flight_writers;
    flight_writer_t* writer = atomic_load(link);
    while (writer && writer->handle != h) {
        link = &writer->next;
        writer = atomic_load(link);
    }
    unsigned epoch = 0;
    if (writer) {
        atomic_store(link, atomic_load(&writer->next));
        if (process_flight_writer == writer) process_flight_writer = NULL;
        if (atomic_load(&flight_active) == writer)
            atomic_store(&flight_active, process_flight_writer);
        epoch = atomic_fetch_add(&flight_lookup_epoch, 1u);
    }
    flight_release_fatal();
    pthread_mutex_unlock(&flight_lock);
    if (writer) {
        while (atomic_load(&flight_lookup_pins[epoch % 2u]) != 0u) sched_yield();
    }
    pthread_mutex_unlock(&flight_retire_lock);
    if (!writer) return;

    while (atomic_load(&writer->pins) != 0u) sched_yield();
    if (h == &process_flight) {
        // Signal handlers and carriers can still use the mapping during exit.
        flight_stop_watchdog();
        pthread_mutex_lock(&flight_lock);
    } else {
        munmap(h->hdr, h->mapped_bytes);
    }
    if (h->fd >= 0) close(h->fd);
    memset(h, 0, sizeof(*h));
    h->fd = -1;
    if (h == &process_flight) pthread_mutex_unlock(&flight_lock);
    free(writer->registry);
    free(writer);
}

void keel_obs_shm_oob_close(keel_obs_shm_oob_handle_t* h) {
    flight_close(h);
}

#if defined(KEEL_FLIGHT_TASK_CAUSAL)
/* Conformance probe. The callback runs a task against a private recorder. */
bool keel_obs_flight_check_err_attribution(uint64_t (*emit_error)(void), uint32_t site_id,
                                           uint64_t span_id, uint64_t cause_tag,
                                           uint32_t root_site, uint32_t related_site) {
    keel_obs_shm_oob_handle_t handle;
    if (flight_open(&handle, NULL, NULL, 0, 1, 0) != 0) return false;
    uint64_t occurrence = emit_error();
    uint64_t cursor = atomic_load_explicit(&handle.hdr->write_cursor, memory_order_acquire);
    uint64_t root = 0, related = 0;
    keel_obs_shm_event64_t breadcrumb = {0}, link = {0};
    uint64_t count = cursor < handle.hdr->capacity_slots ? cursor : handle.hdr->capacity_slots;
    for (uint64_t age = count; age > 0; --age) {
        keel_obs_shm_event64_t event;
        if (!keel_flight_read_event(handle.hdr, cursor - age + 1u, &event) ||
            !event.task_id_gen || event.span_id != span_id) continue;
        if (event.kind == KEEL_FLIGHT_ERR_BREADCRUMB) {
            if (event.site_id == root_site) root = event.arg0;
            if (event.site_id == related_site) related = event.arg0;
            if (event.site_id == site_id && event.arg0 == occurrence) breadcrumb = event;
        }
        if (event.kind == KEEL_FLIGHT_ERR_CAUSAL_LINK && event.site_id == site_id &&
            event.arg0 == occurrence) link = event;
    }
    flight_close(&handle);
    return occurrence && root && breadcrumb.arg1 == root && breadcrumb.arg2 == cause_tag &&
        (!related_site || (related && link.task_id_gen == breadcrumb.task_id_gen &&
                          link.arg1 == root && link.arg2 == related));
}
#endif

/* Conformance probe with a private recorder and deterministic contention. */
__attribute__((weak))
bool keel_obs_flight_check_drop_accounting(void) {
    keel_obs_shm_oob_handle_t handle;
    if (flight_open(&handle, NULL, NULL, 0, 1, 0) != 0) return false;
    keel_obs_shm_event64_t event = {.site_id = 1};
    pthread_mutex_lock(&flight_lock);
    flight_submit_event(&handle, &event);
    flight_submit_event(NULL, &event);
    pthread_mutex_unlock(&flight_lock);
    bool ok = atomic_load(&handle.hdr->dropped_events) == 2u &&
              atomic_load(&handle.hdr->write_cursor) == 0u;

    for (uint32_t i = 0; i < handle.hdr->capacity_slots; ++i)
        flight_submit_event(&handle, &event);
    ok = ok && atomic_load(&handle.hdr->write_cursor) == handle.hdr->capacity_slots &&
         atomic_load(&handle.hdr->dropped_events) == 2u;

    event.site_id = 2;
    flight_submit_event(&handle, &event);
    flight_publish_wait(KEEL_WAIT_OBS_PARK, (keel_wait_identity_t){7, 8, 9});
    const uint64_t newest = handle.hdr->capacity_slots + 2u;
    keel_obs_shm_event64_t readback;
    ok = ok && atomic_load(&handle.hdr->dropped_events) == 4u &&
         atomic_load(&handle.hdr->write_cursor) == newest &&
         !keel_flight_read_event(handle.hdr, 1, &readback) &&
         keel_flight_read_event(handle.hdr, newest - 1u, &readback) && readback.site_id == 2u &&
         keel_flight_read_event(handle.hdr, newest, &readback) &&
         readback.kind == KEEL_WAIT_OBS_PARK && readback.arg0 == 7u;
    flight_close(&handle);
    return ok;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_err_breadcrumbs_record_cold(keel_err_breadcrumbs_16b_t *ring, uint32_t *cursor, uint32_t site_id) {
    if (!ring || !cursor) return;
    uint32_t idx = (*cursor) & 3u;
    ring->sites[idx] = site_id;
    *cursor = (*cursor) + 1u;
    keel_obs_record_err_site(site_id);
}
