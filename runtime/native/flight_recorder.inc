// POSIX flight recorder PAL. The native runtime owns the recorder in ordinary
// applications. The transport archive builds a weak copy for standalone users.
#include "flight_recorder.h"
#include "log_export.h"
#include "keel/runtime/rt_wait_core.h"

#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(__linux__)
#include <sys/eventfd.h>
#elif defined(__APPLE__)
// The Linux watchdog ABI is absent from the portable recorder build.
typedef struct {
    keel_obs_shm_header_t* hdr;
    size_t mapped_bytes;
    int fd;
    uint32_t recovery_class;
    uint32_t is_shared_file;
} keel_obs_shm_oob_handle_t;
void keel_obs_shm_oob_close(keel_obs_shm_oob_handle_t* h);
#endif
#include <sys/resource.h>
#include <time.h>

static uint64_t flight_monotonic_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return UINT64_MAX;
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

typedef struct flight_mutex_owner {
    const void* lock;
    uint64_t task;
    struct flight_mutex_owner* next;
} flight_mutex_owner_t;

typedef struct flight_writer {
    keel_obs_shm_oob_handle_t* handle;
    uint64_t cursor;
    _Atomic(struct flight_writer*) next;
    _Atomic unsigned pins;
    const void* edge_locks[KEEL_OBS_MAX_LOCK_EDGES];
    flight_mutex_owner_t* mutex_owners[64];
} flight_writer_t;

/* A lookup epoch protects the list until a publisher pins its chosen writer.
 * Serialize epoch advances so closes can drain the old lookup slot before
 * reusing it. Publication holds only the chosen writer's pin. */
static pthread_mutex_t flight_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t flight_retire_lock = PTHREAD_MUTEX_INITIALIZER;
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

    uint32_t flags = 0u;
    if (opt_level == 0u) flags |= KEEL_BOOT_FLAG_DEGRADED_OPT_O0;
    if (!is_shared_file) flags |= KEEL_BOOT_FLAG_FALLBACK_MAP_PRIVATE;
    if (boot->cgroup_mem_max_bytes > 0 && configured_mem_cap_bytes > boot->cgroup_mem_max_bytes) {
        flags |= KEEL_BOOT_FLAG_MEM_QUOTA_INVERSION;
    }
    if (boot->rlimit_nofile_soft > 0u && required_min_fds > boot->rlimit_nofile_soft) {
        flags |= KEEL_BOOT_FLAG_FD_RLIMIT_INVERSION;
    }
    if (boot->cgroup_cpu_quota_us > 0 && boot->cgroup_cpu_period_us > 0) {
        int64_t cores = (boot->cgroup_cpu_quota_us + boot->cgroup_cpu_period_us - 1) / boot->cgroup_cpu_period_us;
        if ((int64_t)configured_carriers > cores * 2) {
            flags |= KEEL_BOOT_FLAG_CPU_QUOTA_SUBCORE;
        }
    }
    boot->boot_flags = flags;
}

static int flight_reserve_file(int fd, size_t bytes) {
#if defined(__APPLE__)
    fstore_t space = {.fst_flags = F_ALLOCATEALL, .fst_posmode = F_PEOFPOSMODE,
                      .fst_length = (off_t)bytes};
    if (fcntl(fd, F_PREALLOCATE, &space) == -1 || ftruncate(fd, (off_t)bytes) == -1)
        return errno;
    return 0;
#else
    return posix_fallocate(fd, 0, (off_t)bytes);
#endif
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
                    rc = force_fallocate_fail ? ENOSPC : flight_reserve_file(fd, map_bytes);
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
    atomic_store_explicit(&out->hdr->seqlock, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->write_cursor, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->dropped_events, 0u, memory_order_release);
    atomic_store_explicit(&out->hdr->allocator_active_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->allocator_resident_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->allocator_fragmentation_bytes, 0u, memory_order_relaxed);
    atomic_store_explicit(&out->hdr->unattributed_offheap_gap_bytes, 0u, memory_order_relaxed);
    memset(&out->hdr->fatal_packet, 0, sizeof(out->hdr->fatal_packet));
#if defined(__linux__)
    keel_flight_watchdog_t* watchdog = (void*)((char*)out->hdr + sizeof(*out->hdr));
    watchdog->magic = KEEL_FLIGHT_WATCHDOG_MAGIC;
    out->hdr->carrier_count = KEEL_OBS_MAX_CARRIERS;
    for (uint32_t i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i)
        out->hdr->carriers[i].carrier_id = i;
#endif
    __atomic_store_n(&out->hdr->magic, KEEL_OBS_SHM_MAGIC, __ATOMIC_RELEASE);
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

#if defined(__linux__)
#include "flight_watchdog.inc"
#endif

static void flight_close_process(void) {
    if (getpid() == process_flight_pid) keel_obs_shm_oob_close(&process_flight);
}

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
#if defined(__linux__)
    pthread_mutex_lock(&flight_lock);
    if (process_flight_writer) flight_start_watchdog(process_flight.hdr);
    pthread_mutex_unlock(&flight_lock);
#endif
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

/* Called under flight_lock. A zero owner clears matching edges. A zero
 * waiter clears every edge for the resource on release. */
static void flight_update_lock_edges(flight_writer_t* writer, const void* lock,
                                     keel_obs_shm_lock_edge_t edge) {
    // Unlike ring events, edge updates cannot be dropped: retirement and
    // release finish after this call and cannot retry a stale dependency.
    // Fatal publishers only try these guards and never acquire flight_lock.
    while (!flight_try_fatal()) sched_yield();
    while (atomic_flag_test_and_set_explicit(&flight_process_fatal_busy, memory_order_acquire)) sched_yield();
    keel_obs_shm_header_t* hdr = writer->handle->hdr;
    uint64_t seq = atomic_load_explicit(&hdr->seqlock, memory_order_relaxed);
    atomic_store_explicit(&hdr->seqlock, seq + 1u, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    uint32_t i = 0;
    if (edge.owner_task_id_gen) {
        while (i < hdr->lock_edge_count && hdr->lock_edges[i].waiter_task_id_gen != edge.waiter_task_id_gen) ++i;
        if (i < KEEL_OBS_MAX_LOCK_EDGES) {
            hdr->lock_edges[i] = edge;
            writer->edge_locks[i] = lock;
            if (i == hdr->lock_edge_count) ++hdr->lock_edge_count;
        }
    } else {
        while (i < hdr->lock_edge_count) {
            if (writer->edge_locks[i] == lock && (!edge.waiter_task_id_gen ||
                hdr->lock_edges[i].waiter_task_id_gen == edge.waiter_task_id_gen)) {
                uint32_t last = --hdr->lock_edge_count;
                hdr->lock_edges[i] = hdr->lock_edges[last];
                writer->edge_locks[i] = writer->edge_locks[last];
            } else {
                ++i;
            }
        }
    }
    atomic_store_explicit(&hdr->seqlock, seq + 2u, memory_order_release);
    atomic_flag_clear_explicit(&flight_process_fatal_busy, memory_order_release);
    flight_release_fatal();
}

bool keel_obs_flight_lock_tracking(void) {
    return atomic_load_explicit(&process_flight_writer, memory_order_relaxed) != NULL;
}

bool keel_obs_flight_lock_wait(const keel_mutex_holder64_t* lock, uint64_t waiter, uint32_t site,
                               uint64_t* owner) {
    pthread_mutex_lock(&flight_lock);
    bool published = !waiter || atomic_load_explicit(&lock->state, memory_order_acquire) == 1u;
    if (published && waiter) *owner = atomic_load_explicit(&lock->owner_task_id_gen, memory_order_relaxed);
    flight_writer_t* writer = process_flight_writer;
    if (writer && published && (!waiter || *owner)) {
        flight_update_lock_edges(writer, lock, (keel_obs_shm_lock_edge_t){
            .valid = 1u, .resource_id = lock->resource_id,
            .hold_site_id = atomic_load_explicit(&lock->hold_site_id, memory_order_relaxed),
            .wait_site_id = site, .owner_task_id_gen = waiter ? *owner : 0, .waiter_task_id_gen = waiter,
        });
    }
    pthread_mutex_unlock(&flight_lock);
    return published;
}

void keel_obs_flight_comutex(const void* lock, uint64_t task, keel_flight_mutex_action_t action) {
    if (!keel_obs_flight_lock_tracking()) return;
    pthread_mutex_lock(&flight_lock);
    flight_writer_t* writer = process_flight_writer;
    if (writer) {
        // CoMutex keeps its one-byte C ABI. Track ownership out of band only
        // while the process recorder is active.
        uint64_t address = (uintptr_t)lock;
        size_t bucket = ((address >> 4) ^ (address >> 12)) % 64;
        flight_mutex_owner_t** entry = &writer->mutex_owners[bucket];
        while (*entry && (*entry)->lock != lock) entry = &(*entry)->next;
        if (action == KEEL_FLIGHT_MUTEX_ACQUIRE) {
            if (!*entry) {
                *entry = malloc(sizeof(**entry));
                if (*entry) **entry = (flight_mutex_owner_t){.lock = lock};
            }
            if (*entry) (*entry)->task = task;
        } else if (action == KEEL_FLIGHT_MUTEX_RELEASE) {
            if (*entry) {
                flight_mutex_owner_t* held = *entry;
                *entry = held->next;
                free(held);
                flight_update_lock_edges(writer, lock, (keel_obs_shm_lock_edge_t){0});
            }
        } else if (*entry) {
            const uint64_t owner = action == KEEL_FLIGHT_MUTEX_WAIT ? (*entry)->task : 0;
            flight_update_lock_edges(writer, lock, (keel_obs_shm_lock_edge_t){
                .valid = 1u, .resource_id = (uint32_t)(address ^ (address >> 32)),
                .owner_task_id_gen = owner, .waiter_task_id_gen = task,
            });
        }
    }
    pthread_mutex_unlock(&flight_lock);
}

#if defined(KEEL_FLIGHT_TASK_CAUSAL)
void kova_obs_publish_causal_site(uint32_t site_id, const keel_task_causal_slot_t* causal) {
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
    kova_obs_publish_causal_site(site_id, keel_task_causal_note_site(site_id));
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
    uint64_t active_sum = 0u;
    uint64_t resident_sum = 0u;
    for (size_t i = 0; i < thread_count; ++i) {
        if (thread_active_ledgers) active_sum += thread_active_ledgers[i];
        if (thread_resident_ledgers) resident_sum += thread_resident_ledgers[i];
    }
    uint64_t frag = resident_sum > active_sum ? (resident_sum - active_sum) : 0u;
    atomic_store_explicit(&h->hdr->allocator_active_bytes, active_sum, memory_order_relaxed);
    atomic_store_explicit(&h->hdr->allocator_resident_bytes, resident_sum, memory_order_relaxed);
    atomic_store_explicit(&h->hdr->allocator_fragmentation_bytes, frag, memory_order_release);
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
#if defined(__linux__)
        flight_stop_watchdog();
#endif
        pthread_mutex_lock(&flight_lock);
    } else {
        munmap(h->hdr, h->mapped_bytes);
    }
    if (h->fd >= 0) close(h->fd);
    memset(h, 0, sizeof(*h));
    h->fd = -1;
    if (h == &process_flight) pthread_mutex_unlock(&flight_lock);
    for (size_t i = 0; i < sizeof(writer->mutex_owners) / sizeof(writer->mutex_owners[0]); ++i) {
        flight_mutex_owner_t* entry = writer->mutex_owners[i];
        while (entry) {
            flight_mutex_owner_t* next = entry->next;
            free(entry);
            entry = next;
        }
    }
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
#if defined(__linux__)
__attribute__((weak))
#endif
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
