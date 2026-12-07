#if defined(__linux__)
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#elif defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#endif

#include "keel/runtime/rt_obs_stub.h"
#include "rt_atomic.h"

#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
struct obs_windows_transport;
static int obs_windows_serve(keel_obs_stub_t *stub);
void keel_obs_windows_stop(keel_obs_stub_t *stub);
#endif

#if !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#if !defined(__linux__)
#include <sys/wait.h>
#endif
#if defined(__linux__)
#include <stdio.h>
#endif
#include <unistd.h>
#endif

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KeelObsWire requires a little-endian target"
#endif

#if !defined(_WIN32)
#if defined(__APPLE__)
#define OBS_MAP_ANON MAP_ANON
#define OBS_RING_RELEASE MADV_FREE_REUSABLE
#define OBS_RING_REUSE MADV_FREE_REUSE
#else
#define OBS_MAP_ANON MAP_ANONYMOUS
#define OBS_RING_RELEASE MADV_DONTNEED
#endif
#endif

_Static_assert(sizeof(keel_obs_wire_hdr_t) == 32, "wire header layout");
_Static_assert(offsetof(keel_obs_wire_hdr_t, crc32) == 28, "wire CRC offset");
_Static_assert(sizeof(keel_obs_pred_insn_t) == 16, "predicate layout");
_Static_assert(sizeof(keel_obs_event_rec_t) == 64, "event record layout");
_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) == 52,
               "entity snapshot field offsets");
_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) + sizeof(((keel_obs_entity_snap_t*)0)->async_sites)
               == KEEL_OBS_ENTITY_WIRE_BYTES, "entity snapshot wire size");

/* Slot 2 is reserved for sensitive data. Isolate sites also mask slot 1.
 * All other allowed inputs are numeric runtime metadata. */
#define SITE(id, sensitive) {id, id, 7, sensitive}
const keel_obs_tier0_site_t keel_obs_tier0_sites[KEEL_OBS_TIER0_COUNT] = {
    SITE(KEEL_OBS_ISLAND_CREATE, 4), SITE(KEEL_OBS_ISLAND_FREEZE, 4),
    SITE(KEEL_OBS_ISLAND_ADOPT, 4), SITE(KEEL_OBS_ISLAND_EVACUATE, 4),
    SITE(KEEL_OBS_ISLAND_CHUNK_SLOW, 4), SITE(KEEL_OBS_ISLAND_RELEASE, 4),
    SITE(KEEL_OBS_GC_SWEEP_BEGIN, 4), SITE(KEEL_OBS_GC_SWEEP_END, 4),
    SITE(KEEL_OBS_GC_PIN_DELAY, 4), SITE(KEEL_OBS_TASK_SPAWN, 4),
    SITE(KEEL_OBS_TASK_PARK, 4), SITE(KEEL_OBS_TASK_YIELD, 4),
    SITE(KEEL_OBS_TASK_SUSPEND, 4), SITE(KEEL_OBS_TASK_RESUME, 4),
    SITE(KEEL_OBS_TASK_STACKFUL_FALLBACK, 4), SITE(KEEL_OBS_TASK_COMPLETE, 4),
    SITE(KEEL_OBS_ISOLATE_FAULT, 6), SITE(KEEL_OBS_ISOLATE_DECISION, 6),
    SITE(KEEL_OBS_SCOPE_CANCEL, 4), SITE(KEEL_OBS_SCOPE_CANCEL_DELIVER, 4),
    SITE(KEEL_OBS_LOCK_CONTENDED, 4), SITE(KEEL_OBS_LOCK_ACQUIRE, 4),
    SITE(KEEL_OBS_LOCK_RELEASE, 4), SITE(KEEL_OBS_IO_SUBMIT, 4),
    SITE(KEEL_OBS_IO_CANCEL, 4), SITE(KEEL_OBS_IO_CANCEL_COMPLETE, 4),
    SITE(KEEL_OBS_IO_COMPLETE, 4), SITE(KEEL_OBS_IO_ORPHAN_CQE, 4),
};
#undef SITE

_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(unsigned int, ATOMIC_INT_LOCK_FREE) &&
               KEEL_ATOMIC_ALWAYS_LOCK_FREE(uint64_t, ATOMIC_LLONG_LOCK_FREE),
               "worker publication and ring indexes must be lock-free");
_Static_assert(sizeof(keel_obs_tier0_site_t) == 8, "manifest site layout");
_Static_assert(offsetof(keel_obs_open_req_t, plan) == 96, "open lease prefix layout");
_Static_assert(offsetof(keel_obs_page_t, records) == 8, "ring page prefix layout");
_Static_assert(sizeof(keel_obs_read_state_t) == sizeof(uint32_t), "read window state layout");
_Static_assert(offsetof(keel_obs_read_page_t, count) + sizeof(uint32_t) ==
               KEEL_OBS_READ_PAGE_WIRE_PREFIX, "read window wire prefix layout");

typedef struct {
    _Alignas(64) _Atomic uint32_t reading_plan;
    _Atomic uint32_t exhausted;
    /* One publication for the drop count (upper half) and head (lower half).
     * Both counters are bounded by the uint32_t attempt budget per lease. */
    _Atomic uint64_t published;
    _Atomic uint32_t tail;
    uint32_t attempts;
    uint32_t page_units;
} obs_worker_t;

typedef struct {
    uint8_t key[16];
    uint64_t expires;
} obs_key_t;

struct keel_obs_stub {
    keel_obs_config_t config;
    uint64_t next_snapshot;
    _Atomic uint32_t active_site;
    _Atomic uint64_t disabled_gen;
    uint64_t expires;
    uint64_t next_admit;
    uint64_t cooldown_until;
    uint64_t probe_until;
    keel_obs_breaker_state_t state;
    uint32_t used_keys;
    uint32_t count;
    uint32_t projection;
    keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX];
    obs_key_t keys[KEEL_OBS_MAX_LEASE_KEYS];
    size_t ring_bytes;
    uint32_t rings_live;
    keel_obs_event_rec_t *rings;
    obs_worker_t *workers;
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    struct obs_windows_transport *windows_transport;
#endif
#if !defined(_WIN32)
    int listener;
    uid_t peer_uid;
    char socket_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
#endif
};

/* Kova borrows these native layouts. In particular, worker gates are
 * 32-bit lock-free cells and each worker remains on its own cache line. */
#define OBS_OFFSET(type, member, bytes) _Static_assert(offsetof(type, member) == bytes, #member)
OBS_OFFSET(keel_obs_config_t, worker_count, 72);
OBS_OFFSET(keel_obs_config_t, ring_capacity, 76);
OBS_OFFSET(keel_obs_config_t, attempts_per_worker, 80);
OBS_OFFSET(keel_obs_config_t, page_units_per_worker, 84);
OBS_OFFSET(keel_obs_config_t, probe_units, 88);
OBS_OFFSET(keel_obs_config_t, soft_pressure, 92);
OBS_OFFSET(keel_obs_config_t, hard_pressure, 96);
OBS_OFFSET(keel_obs_config_t, max_ttl_ns, 104);
OBS_OFFSET(keel_obs_config_t, budget_window_ns, 112);
OBS_OFFSET(keel_obs_config_t, cooldown_ns, 120);
OBS_OFFSET(keel_obs_config_t, probe_window_ns, 128);
OBS_OFFSET(keel_obs_config_t, snapshot, 160);
OBS_OFFSET(keel_obs_stub_t, next_snapshot, 176);
OBS_OFFSET(keel_obs_stub_t, active_site, 184);
OBS_OFFSET(keel_obs_stub_t, disabled_gen, 192);
OBS_OFFSET(keel_obs_stub_t, expires, 200);
OBS_OFFSET(keel_obs_stub_t, next_admit, 208);
OBS_OFFSET(keel_obs_stub_t, cooldown_until, 216);
OBS_OFFSET(keel_obs_stub_t, probe_until, 224);
OBS_OFFSET(keel_obs_stub_t, state, 232);
OBS_OFFSET(keel_obs_stub_t, used_keys, 236);
OBS_OFFSET(keel_obs_stub_t, count, 240);
OBS_OFFSET(keel_obs_stub_t, projection, 244);
OBS_OFFSET(keel_obs_stub_t, plan, 248);
OBS_OFFSET(keel_obs_stub_t, keys, 760);
OBS_OFFSET(keel_obs_stub_t, rings_live, 25344);
OBS_OFFSET(keel_obs_stub_t, rings, 25352);
OBS_OFFSET(keel_obs_stub_t, workers, 25360);
OBS_OFFSET(obs_worker_t, exhausted, 4);
OBS_OFFSET(obs_worker_t, published, 8);
OBS_OFFSET(obs_worker_t, tail, 16);
OBS_OFFSET(obs_worker_t, attempts, 20);
OBS_OFFSET(obs_worker_t, page_units, 24);
OBS_OFFSET(keel_obs_snapshot_req_t, generation, 80);
_Static_assert(sizeof(keel_obs_payload_t) == 1568, "native payload layout");
_Static_assert(sizeof(obs_worker_t) == 64, "worker stride");
_Static_assert(sizeof(obs_key_t) == 24, "ledger key stride");
#undef OBS_OFFSET

#if !defined(_WIN32)
static uint64_t obs_monotonic_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0)
        return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    return UINT64_MAX;
}
#endif

uint64_t keel_obs_pal_now(const keel_obs_stub_t *stub) {
    if (stub->config.clock)
        return stub->config.clock(stub->config.clock_ctx);
#if !defined(_WIN32)
    return obs_monotonic_now();
#else
    /* Match the native runtime's QPC epoch and the Windows client clock. The
     * standalone stub must not pull in the carrier/scheduler archive. */
    LARGE_INTEGER counter, frequency;
    if (QueryPerformanceCounter(&counter) && QueryPerformanceFrequency(&frequency) &&
        counter.QuadPart >= 0 && frequency.QuadPart > 0) {
        const uint64_t ticks = (uint64_t)counter.QuadPart;
        const uint64_t hz = (uint64_t)frequency.QuadPart;
        const uint64_t seconds = ticks / hz;
        const uint64_t ns = (uint64_t)((long double)(ticks % hz) * 1000000000 / hz);
        if (seconds <= (UINT64_MAX - ns) / UINT64_C(1000000000))
            return seconds * UINT64_C(1000000000) + ns;
    }
    return UINT64_MAX;
#endif
}

static uint64_t deadline(uint64_t now, uint64_t duration) {
    return duration > UINT64_MAX - now ? UINT64_MAX : now + duration;
}

keel_obs_stub_t *keel_obs_init(const keel_obs_config_t *config) {
    if (!config)
        return NULL;
    const uint32_t cap = config->ring_capacity;
    const uint32_t workers = config->worker_count;
    size_t pool = config->pool_bytes ? config->pool_bytes : KEEL_OBS_MAX_POOL_BYTES;
    const keel_obs_auth_t zero_auth = {0};
    if (!workers || !cap || (cap & (cap - 1)) || !config->attempts_per_worker ||
        !config->page_units_per_worker || config->probe_units < 2 ||
        config->probe_units / 2 > config->attempts_per_worker ||
        config->probe_units - config->probe_units / 2 > config->page_units_per_worker ||
        !config->soft_pressure || config->hard_pressure <= config->soft_pressure ||
        !config->budget_window_ns || !config->cooldown_ns || !config->probe_window_ns ||
        config->max_ttl_ns < config->probe_window_ns ||
        memcmp(config->auth.token, zero_auth.token, KEEL_OBS_TOKEN_BYTES) == 0 ||
        memcmp(config->auth.build_id, zero_auth.build_id, KEEL_OBS_BUILD_ID_BYTES) == 0 ||
        pool > KEEL_OBS_MAX_POOL_BYTES || pool < sizeof(keel_obs_stub_t))
        return NULL;
    const size_t overhead = sizeof(keel_obs_stub_t) + _Alignof(obs_worker_t) - 1;
    if (pool < overhead || cap > pool / sizeof(keel_obs_event_rec_t))
        return NULL;
    const size_t slice = sizeof(obs_worker_t) + cap * sizeof(keel_obs_event_rec_t);
    if (workers > (pool - overhead) / slice)
        return NULL;
    const size_t ring_bytes =
        ((size_t)workers * cap * sizeof(keel_obs_event_rec_t) + 4095) & ~(size_t)4095;
    /* Worker publication flags must remain valid between leases. */
    keel_obs_stub_t *stub = calloc(1, overhead + workers * sizeof(obs_worker_t));
    if (!stub)
        return NULL;

    stub->config = *config;
    stub->ring_bytes = ring_bytes;
#if !defined(_WIN32)
    /* Reserve the ring budget once without touching pages. Admission only
     * faults in already-reserved pages and reclaim releases them with madvise. */
    stub->rings = mmap(NULL, stub->ring_bytes, PROT_READ | PROT_WRITE,
                       MAP_PRIVATE | OBS_MAP_ANON, -1, 0);
    if (stub->rings == MAP_FAILED) {
        free(stub);
        return NULL;
    }
    stub->listener = -1;
    stub->peer_uid = config->peer_uid_configured ? (uid_t)config->peer_uid : geteuid();
#endif
    const uintptr_t mask = _Alignof(obs_worker_t) - 1;
    const size_t padding = (-(uintptr_t)(stub + 1)) & mask;
    stub->workers = (void *)((unsigned char *)(stub + 1) + padding);
    atomic_init(&stub->active_site, 0);
    atomic_init(&stub->disabled_gen, 0);
    for (uint32_t i = 0; i < workers; ++i) {
        obs_worker_t *w = &stub->workers[i];
        atomic_init(&w->reading_plan, false);
        atomic_init(&w->exhausted, false);
        atomic_init(&w->published, 0);
        atomic_init(&w->tail, 0);
    }
    return stub;
}

void keel_obs_destroy(keel_obs_stub_t *stub) {
    if (!stub) return;
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    keel_obs_windows_stop(stub);
#endif
#if !defined(_WIN32)
    if (stub->listener >= 0) {
        close(stub->listener);
        unlink(stub->socket_path);
    }
    if (stub->rings) munmap(stub->rings, stub->ring_bytes);
#else
    free(stub->rings);
#endif
    free(stub);
}

const keel_obs_tier0_site_t *keel_obs_pal_sites(void) {
    return keel_obs_tier0_sites;
}

bool keel_obs_pal_warm(keel_obs_stub_t *stub) {
#if defined(_WIN32)
    stub->rings = malloc(stub->ring_bytes);
    if (!stub->rings) return false;
#elif defined(__APPLE__)
    madvise(stub->rings, stub->ring_bytes, OBS_RING_REUSE);
#endif
    /* Fault in the reserved pages before workers publish events. */
    for (size_t i = 0; i < stub->ring_bytes; i += 4096)
        ((volatile unsigned char *)stub->rings)[i] = 0;
    return true;
}

void keel_obs_pal_reclaim(keel_obs_stub_t *stub) {
#if !defined(_WIN32)
    madvise(stub->rings, stub->ring_bytes, OBS_RING_RELEASE);
#else
    free(stub->rings);
    stub->rings = NULL;
#endif
}

keel_obs_status_t keel_obs_pal_snapshot(keel_obs_stub_t *stub, uint16_t opcode, uint64_t id,
                                     uint32_t generation, uint8_t *body, uint32_t *len) {
    return stub->config.snapshot(stub->config.snapshot_ctx, opcode, id, generation,
                                 stub->config.auth.build_id, body, len);
}

uint32_t keel_obs_request_admission(keel_obs_stub_t *stub, uint16_t opcode,
                                    keel_obs_payload_t *body, uint32_t *len, uint32_t *admission);

typedef struct {
    keel_obs_wire_hdr_t hdr;
    keel_obs_payload_t body;
} obs_frame_t;

_Static_assert(offsetof(obs_frame_t, body) == sizeof(keel_obs_wire_hdr_t),
               "contiguous frame");

bool keel_obs_wire_version_valid(const keel_obs_wire_hdr_t *hdr);
bool keel_obs_wire_request_fields_valid(const keel_obs_wire_hdr_t *hdr);
bool keel_obs_wire_client_request_valid(const keel_obs_wire_hdr_t *hdr, const void *payload, size_t size);
bool keel_obs_wire_client_reply_valid(const keel_obs_wire_hdr_t *request, const keel_obs_wire_hdr_t *reply,
                                      size_t capacity);
size_t keel_obs_wire_finish_reply(keel_obs_wire_hdr_t *hdr, const void *payload, uint32_t admission);

/* The Windows PAL includes the same framing checks as the UDS listener. */
#define obs_wire_version_valid keel_obs_wire_version_valid
#define obs_request_fields_valid keel_obs_wire_request_fields_valid

static size_t obs_reply(keel_obs_stub_t *stub, obs_frame_t *frame, bool valid) {
    keel_obs_wire_hdr_t *hdr = &frame->hdr;
    uint32_t admission = 0;
    if (valid) {
        hdr->status = keel_obs_request_admission(stub, hdr->opcode, &frame->body, &hdr->payload_len, &admission);
    } else {
        hdr->status = KEEL_OBS_BAD_REQUEST;
        hdr->payload_len = 0;
    }
    return keel_obs_wire_finish_reply(hdr, &frame->body, admission);
}

#if !defined(_WIN32)
static bool peer_matches(int fd, uid_t expected) {
#if defined(__linux__)
    struct ucred peer;
    socklen_t len = sizeof(peer);
    return getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &len) == 0 &&
           len == sizeof(peer) && peer.uid == expected;
#else
    uid_t uid;
    gid_t gid;
    return getpeereid(fd, &uid, &gid) == 0 && uid == expected;
#endif
}

static socklen_t uds_address(struct sockaddr_un *addr, int directory_fd, const char *name) {
    const size_t name_length = strnlen(name, sizeof(addr->sun_path));
    if (name_length == sizeof(addr->sun_path))
        return 0;
#if defined(__linux__)
    const int len = snprintf(addr->sun_path, sizeof(addr->sun_path), "/proc/self/fd/%d/%s",
                             directory_fd, name);
    if (len < 0 || (size_t)len >= sizeof(addr->sun_path))
        return 0;
#else
    (void)directory_fd;
    const size_t len = name_length;
    memcpy(addr->sun_path, name, len + 1);
#endif
    addr->sun_family = AF_UNIX;
    const socklen_t size = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + len + 1);
#ifdef __APPLE__
    addr->sun_len = (unsigned char)size;
#endif
    return size;
}

bool keel_obs_uds_identify(int directory_fd, const char *name,
                           keel_obs_uds_identity_t *identity) {
    struct sockaddr_un addr = {0};
    struct stat info;
    if (directory_fd < 0 || !name || !identity || !name[0] ||
        !uds_address(&addr, directory_fd, name) ||
        strpbrk(name, "/\\") || !strcmp(name, ".") || !strcmp(name, "..") ||
        fstat(directory_fd, &info) < 0 || !S_ISDIR(info.st_mode) ||
        (info.st_uid != 0 && info.st_uid != geteuid()) || (info.st_mode & 0022) ||
        fstatat(directory_fd, name, &info, AT_SYMLINK_NOFOLLOW) < 0 ||
        !S_ISSOCK(info.st_mode) || (info.st_mode & 07777) != 0600)
        return false;
    *identity = (keel_obs_uds_identity_t){info.st_dev, info.st_ino, info.st_uid};
    return true;
}

static bool uds_identity_matches(int directory_fd, const char *name,
                                 const keel_obs_uds_identity_t *expected) {
    keel_obs_uds_identity_t current;
    return keel_obs_uds_identify(directory_fd, name, &current) &&
           current.device == expected->device && current.inode == expected->inode &&
           current.owner_uid == expected->owner_uid;
}

static bool uds_wait(int fd, short events, uint64_t expires) {
    struct pollfd pfd = {fd, events, 0};
    for (;;) {
        const uint64_t now = obs_monotonic_now();
        if (now >= expires)
            return false;
        const uint64_t remaining = expires - now;
        const uint64_t ms = remaining / 1000000 + (remaining % 1000000 != 0);
        const int ready = poll(&pfd, 1, ms > INT_MAX ? INT_MAX : (int)ms);
        if (ready > 0)
            return (pfd.revents & (events | POLLHUP)) != 0 && obs_monotonic_now() < expires;
        if (ready < 0 && errno != EINTR)
            return false;
    }
}

static void uds_close_fd(void *context) {
    const int fd = *(const int *)context;
    if (fd >= 0) {
        int cancel_state;
        pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state);
        close(fd);
        pthread_setcancelstate(cancel_state, NULL);
    }
}

#if defined(__APPLE__)
/* Darwin exports this per-thread working-directory SPI from libSystem. */
extern int pthread_fchdir_np(int fd);

typedef struct {
    int socket_fd;
    int directory_fd;
    int result_fd;
    struct sockaddr_un address;
    socklen_t length;
    uint64_t expires;
} uds_connector_t;

enum { UDS_CONNECT_FAILED, UDS_CONNECT_DONE, UDS_CONNECT_PENDING };

static void *uds_run_connector(void *context) {
    uds_connector_t *job = context;
    unsigned char result = UDS_CONNECT_FAILED;
    sigset_t signals;
    /* Host signal handlers must not run with the connector's private cwd. */
    if (sigfillset(&signals) == 0 && pthread_sigmask(SIG_BLOCK, &signals, NULL) == 0 &&
        obs_monotonic_now() < job->expires && pthread_fchdir_np(job->directory_fd) == 0 &&
        obs_monotonic_now() < job->expires) {
        if (connect(job->socket_fd, (const struct sockaddr *)&job->address, job->length) == 0)
            result = UDS_CONNECT_DONE;
        else if (errno == EINPROGRESS)
            result = UDS_CONNECT_PENDING;
    }
    close(job->directory_fd);
    close(job->socket_fd);
    while (write(job->result_fd, &result, sizeof(result)) < 0 && errno == EINTR) {}
    close(job->result_fd);
    free(job);
    return NULL;
}

static int uds_connect_relative(int fd, int directory_fd, const struct sockaddr_un *addr,
                                socklen_t len, uint64_t expires) {
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0)
        return -1;
    int done[2];
    if (pipe(done) < 0) {
        pthread_setcancelstate(cancel_state, NULL);
        return -1;
    }

    unsigned char result = UDS_CONNECT_FAILED;
    uds_connector_t *job = NULL;
    pthread_cleanup_push(uds_close_fd, &done[0]);
    if (fcntl(done[0], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(done[1], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(done[1], F_SETNOSIGPIPE, 1) < 0)
        goto finish;
    job = malloc(sizeof(*job));
    if (!job)
        goto finish;
    *job = (uds_connector_t){fcntl(fd, F_DUPFD_CLOEXEC, 0),
                             fcntl(directory_fd, F_DUPFD_CLOEXEC, 0),
                             done[1], *addr, len, expires};
    /* The detached worker owns both duplicates and its result writer after
     * launch. The exchange can close its own descriptors at the deadline. */
    pthread_attr_t attrs;
    if (job->socket_fd < 0 || job->directory_fd < 0 || pthread_attr_init(&attrs) != 0)
        goto finish;
    pthread_t worker;
    const bool started = pthread_attr_setdetachstate(&attrs, PTHREAD_CREATE_DETACHED) == 0 &&
                         pthread_create(&worker, &attrs, uds_run_connector, job) == 0;
    pthread_attr_destroy(&attrs);
    if (started) {
        job = NULL;
        done[1] = -1;
        pthread_setcancelstate(cancel_state, NULL);
        while (uds_wait(done[0], POLLIN, expires)) {
            unsigned char reported;
            const ssize_t count = read(done[0], &reported, sizeof(reported));
            if (count == sizeof(reported))
                result = reported;
            if (count >= 0 || errno != EINTR)
                break;
        }
        pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, NULL);
    }

finish:
    if (job) {
        if (job->socket_fd >= 0)
            close(job->socket_fd);
        if (job->directory_fd >= 0)
            close(job->directory_fd);
        free(job);
    }
    if (done[1] >= 0)
        close(done[1]);
    pthread_cleanup_pop(1);
    pthread_setcancelstate(cancel_state, NULL);
    if (result == UDS_CONNECT_DONE)
        return 0;
    errno = result == UDS_CONNECT_PENDING ? EINPROGRESS : ECONNREFUSED;
    return -1;
}
#elif !defined(__linux__)
/* Resolve the basename relative to the pinned FD without changing the
 * calling process's working directory. The child only uses POSIX
 * async-signal-safe calls and shares the nonblocking socket with its parent. */
static int uds_connect_relative(int fd, int directory_fd, const struct sockaddr *addr,
                                socklen_t len, uint64_t expires) {
    int done[2];
    if (pipe(done) < 0)
        return -1;
    pid_t child = -1;
    if (fcntl(done[0], F_SETFD, FD_CLOEXEC) == 0 &&
        fcntl(done[1], F_SETFD, FD_CLOEXEC) == 0)
        child = fork();
    if (child == 0) {
        if (fchdir(directory_fd) < 0)
            _exit(2);
        if (connect(fd, addr, len) == 0)
            _exit(0);
        _exit(errno == EINPROGRESS ? 1 : 2);
    }
    close(done[1]);
    const bool ready = child > 0 && uds_wait(done[0], POLLIN, expires);
    close(done[0]);
    if (child > 0) {
        int status;
        pid_t reaped;
        do {
            reaped = waitpid(child, &status, ready ? 0 : WNOHANG);
        } while (reaped < 0 && errno == EINTR);
        if (reaped == 0) {
            kill(child, SIGKILL);
            do {
                reaped = waitpid(child, &status, 0);
            } while (reaped < 0 && errno == EINTR);
        }
        if (ready && reaped == child && WIFEXITED(status)) {
            if (WEXITSTATUS(status) == 0)
                return 0;
            if (WEXITSTATUS(status) == 1) {
                errno = EINPROGRESS;
                return -1;
            }
        }
    }
    errno = ECONNREFUSED;
    return -1;
}
#endif

static bool uds_connect(int fd, int directory_fd, const char *name, uint64_t expires) {
    struct sockaddr_un addr = {0};
    const socklen_t size = uds_address(&addr, directory_fd, name);
    if (!size)
        return false;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0)
        return false;
#endif
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0)
        return false;
#endif
#if defined(__linux__)
    const int connected = connect(fd, (const struct sockaddr *)&addr, size);
#elif defined(__APPLE__)
    const int connected = uds_connect_relative(fd, directory_fd, &addr, size, expires);
#else
    /* Reap the connector child before the caller can be canceled. */
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0)
        return false;
    const int connected = uds_connect_relative(fd, directory_fd, (const struct sockaddr *)&addr,
                                               size, expires);
    const int connect_error = errno;
    pthread_setcancelstate(cancel_state, NULL);
    errno = connect_error;
#endif
    if (connected < 0) {
        int error;
        socklen_t error_size = sizeof(error);
        if (errno != EINPROGRESS || !uds_wait(fd, POLLOUT, expires) ||
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &error_size) < 0 || error)
            return false;
    }
    return true;
}

static bool uds_transfer(int fd, const void *request, void *reply, size_t len,
                         uint64_t expires) {
    size_t offset = 0;
#ifdef MSG_NOSIGNAL
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    while (offset < len) {
        if (!uds_wait(fd, request ? POLLOUT : POLLIN, expires))
            return false;
        const ssize_t count = request
            ? send(fd, (const unsigned char *)request + offset, len - offset, send_flags)
            : recv(fd, (unsigned char *)reply + offset, len - offset, 0);
        if (count > 0)
            offset += (size_t)count;
        else if (count == 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK))
            return false;
    }
    return true;
}

static int uds_open_socket(void) {
#if defined(__linux__)
    return socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    return socket(AF_UNIX, SOCK_STREAM, 0);
#endif
}

size_t keel_obs_uds_exchange(int directory_fd, const char *name,
                             const keel_obs_uds_identity_t *identity, uint32_t timeout_ms,
                             const void *request, size_t request_size,
                             void *reply, size_t reply_capacity) {
    keel_obs_wire_hdr_t tx, rx;
    if (!timeout_ms || !identity || !request || request_size < sizeof(tx) ||
        !reply || reply_capacity < sizeof(rx))
        return 0;
    const uint64_t now = obs_monotonic_now();
    if (now == UINT64_MAX)
        return 0;
    const uint64_t expires = deadline(now, (uint64_t)timeout_ms * 1000000);
    memcpy(&tx, request, sizeof(tx));
    if (!keel_obs_wire_client_request_valid(&tx, (const unsigned char *)request + sizeof(tx),
                                            request_size - sizeof(tx)) ||
        !uds_identity_matches(directory_fd, name, identity) || obs_monotonic_now() >= expires)
        return 0;
    int fd = uds_open_socket();
    if (fd < 0)
        return 0;
    size_t size = 0;
    unsigned char *body = (unsigned char *)reply + sizeof(rx);
    pthread_cleanup_push(uds_close_fd, &fd);
    if (uds_connect(fd, directory_fd, name, expires) &&
        peer_matches(fd, (uid_t)identity->owner_uid) &&
        uds_identity_matches(directory_fd, name, identity) &&
        uds_transfer(fd, request, NULL, request_size, expires) &&
        uds_transfer(fd, NULL, &rx, sizeof(rx), expires) &&
        keel_obs_wire_client_reply_valid(&tx, &rx, reply_capacity - sizeof(rx)) &&
        uds_transfer(fd, NULL, body, rx.payload_len, expires) &&
        rx.crc32 == keel_obs_wire_crc32(&rx, body) &&
        uds_identity_matches(directory_fd, name, identity) && obs_monotonic_now() < expires) {
        memcpy(reply, &rx, sizeof(rx));
        size = sizeof(rx) + rx.payload_len;
    }
    pthread_cleanup_pop(1);
    return size;
}

int keel_obs_listen(keel_obs_stub_t *stub, const char *path) {
    struct sockaddr_un addr = {0};
    size_t len = strlen(path);
    if (stub->listener >= 0 || !len || len >= sizeof(addr.sun_path))
        return -1;
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, len + 1);
    int fd = uds_open_socket();
    if (fd < 0)
        return -1;
#if !defined(__linux__)
    addr.sun_len = sizeof(addr);
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
        close(fd);
        return -1;
    }
#endif
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
        if (chmod(path, 0600) == 0 && listen(fd, 16) == 0) {
            memcpy(stub->socket_path, path, len + 1);
            stub->listener = fd;
            return fd;
        }
        unlink(path);
    }
    close(fd);
    return -1;
}

static int serve_peer(keel_obs_stub_t *stub, int fd) {
    const struct timeval timeout = {0, 100000};
    if (!peer_matches(fd, stub->peer_uid) ||
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) < 0 ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0)
        return -1;
#if defined(SO_NOSIGPIPE)
    const int no_sigpipe = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &no_sigpipe, sizeof(no_sigpipe)) < 0)
        return -1;
#endif

    obs_frame_t msg;
    keel_obs_wire_hdr_t *hdr = &msg.hdr;
    if (recv(fd, hdr, sizeof(*hdr), MSG_WAITALL) != (ssize_t)sizeof(*hdr) ||
        !obs_wire_version_valid(hdr))
        return -1;

    const uint32_t len = hdr->payload_len;
    const bool valid = obs_request_fields_valid(hdr) && len <= sizeof(msg.body) &&
        (!len || recv(fd, &msg.body, len, MSG_WAITALL) == (ssize_t)len) &&
        hdr->crc32 == keel_obs_wire_crc32(hdr, &msg.body);
    const size_t reply_len = obs_reply(stub, &msg, valid);
#if defined(MSG_NOSIGNAL)
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    return send(fd, &msg, reply_len, send_flags) == (ssize_t)reply_len ? 0 : -1;
}

int keel_obs_serve_once(keel_obs_stub_t *stub) {
#if defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    if (stub && stub->windows_transport) return obs_windows_serve(stub);
#endif
#if defined(__linux__)
    int fd = accept4(stub->listener, NULL, NULL, SOCK_CLOEXEC);
#else
    int fd = accept(stub->listener, NULL, NULL);
#endif
    if (fd < 0)
        return -1;
    int result = -1;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && fcntl(fd, F_SETFL, 0) == 0)
#endif
        result = serve_peer(stub, fd);
    close(fd);
    return result;
}
#else
int keel_obs_listen(keel_obs_stub_t *stub, const char *path) {
    (void)stub;
    (void)path;
    return -1;
}

int keel_obs_serve_once(keel_obs_stub_t *stub) {
    return obs_windows_serve(stub);
}
#endif

#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
#include "obs_windows/transport.inc"
#endif
