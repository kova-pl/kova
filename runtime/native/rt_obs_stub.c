#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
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
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include "rt_socket_internal.h"
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#if !defined(__linux__) && !defined(__APPLE__)
#include <sys/wait.h>
#endif
#if defined(__linux__)
#include "../obs/flight_recorder.h"
#include "../obs/log_export.h"
#include <stdio.h>
#endif
#include <unistd.h>
#endif

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KeelObsWire requires a little-endian target"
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

/* Kova owns the state prefix. The PAL uses the ABI config, ring allocation
 * fields and the platform-specific transport state at the end. */
struct keel_obs_stub {
    keel_obs_config_t config;
    uint8_t runtime_state[25336 - sizeof(keel_obs_config_t)];
    size_t ring_bytes;
    uint32_t rings_live;
    keel_obs_event_rec_t *rings;
    uintptr_t workers;
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    struct obs_windows_transport *windows_transport;
#endif
#if !defined(_WIN32)
    int listener;
    uid_t peer_uid;
    char socket_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
#endif
};

_Static_assert(sizeof(keel_obs_config_t) == 176 && offsetof(keel_obs_config_t, snapshot) == 160,
               "native config layout");
_Static_assert(offsetof(keel_obs_stub_t, rings) == 25352 && offsetof(keel_obs_stub_t, workers) == 25360,
               "native allocation layout");
_Static_assert(offsetof(keel_obs_snapshot_req_t, generation) == 80 && sizeof(keel_obs_payload_t) == 1568,
               "native payload layout");

#if !defined(_WIN32)
static uint64_t obs_monotonic_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0)
        return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    return UINT64_MAX;
}
#endif

uint64_t keel_obs_pal_now(const keel_obs_stub_t *stub) {
    if (stub && stub->config.clock)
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

size_t keel_obs_pal_size(void) {
    return sizeof(keel_obs_stub_t);
}

bool keel_obs_pal_initialize(keel_obs_stub_t *stub) {
#if !defined(_WIN32)
    stub->rings = mmap(NULL, stub->ring_bytes, PROT_READ | PROT_WRITE,
                       MAP_PRIVATE | MAP_ANON, -1, 0);
    if (stub->rings == MAP_FAILED) return false;
    stub->listener = -1;
    stub->peer_uid = stub->config.peer_uid_configured ? (uid_t)stub->config.peer_uid : geteuid();
#if defined(__linux__)
    keel_obs_flight_start();
#endif
#else
    (void)stub;
#endif
    return true;
}

void keel_obs_pal_destroy(keel_obs_stub_t *stub) {
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    keel_obs_windows_stop(stub);
#endif
#if !defined(_WIN32)
    if (stub->listener >= 0) {
        close(stub->listener);
        unlink(stub->socket_path);
    }
    munmap(stub->rings, stub->ring_bytes);
#else
    free(stub->rings);
#endif
}

const keel_obs_tier0_site_t *keel_obs_pal_sites(void) {
    return keel_obs_tier0_sites;
}

bool keel_obs_pal_warm(keel_obs_stub_t *stub) {
#if defined(_WIN32)
    stub->rings = malloc(stub->ring_bytes);
    if (!stub->rings) return false;
#elif defined(__APPLE__)
    madvise(stub->rings, stub->ring_bytes, MADV_FREE_REUSE);
#endif
    /* Fault in the reserved pages before workers publish events. */
    for (size_t i = 0; i < stub->ring_bytes; i += 4096)
        ((volatile unsigned char *)stub->rings)[i] = 0;
    return true;
}

void keel_obs_pal_reclaim(keel_obs_stub_t *stub) {
#if defined(__APPLE__)
    madvise(stub->rings, stub->ring_bytes, MADV_FREE_REUSABLE);
#elif !defined(_WIN32)
    madvise(stub->rings, stub->ring_bytes, MADV_DONTNEED);
#else
    free(stub->rings);
    stub->rings = NULL;
#endif
}

typedef struct {
    keel_obs_wire_hdr_t hdr;
    keel_obs_payload_t body;
} obs_frame_t;

_Static_assert(offsetof(obs_frame_t, body) == sizeof(keel_obs_wire_hdr_t), "contiguous frame");

bool keel_obs_wire_version_valid(const keel_obs_wire_hdr_t *hdr);
bool keel_obs_wire_request_fields_valid(const keel_obs_wire_hdr_t *hdr);
size_t keel_obs_wire_reply(keel_obs_stub_t *stub, obs_frame_t *frame, bool valid);

/* Shared with the Windows TLS PAL. */
#define obs_wire_version_valid keel_obs_wire_version_valid
#define obs_request_fields_valid keel_obs_wire_request_fields_valid
#define obs_reply keel_obs_wire_reply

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
    size_t len = strnlen(name, sizeof(addr->sun_path));
    if (!len || len == sizeof(addr->sun_path)) return 0;
#if defined(__linux__)
    if (directory_fd >= 0) {
        const int written = snprintf(addr->sun_path, sizeof(addr->sun_path), "/proc/self/fd/%d/%s",
                                     directory_fd, name);
        if (written < 0 || (size_t)written >= sizeof(addr->sun_path)) return 0;
        len = (size_t)written;
    } else
#else
    (void)directory_fd;
#endif
        memcpy(addr->sun_path, name, len + 1);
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

typedef int (*obs_poll_fn)(int fd, bool writing, int timeout);
typedef int64_t (*obs_transfer_fn)(int fd, intptr_t buffer, size_t size, bool writing, bool server);

typedef struct {
    bool (*identify)(int, const char *, keel_obs_uds_identity_t *);
    bool (*connect)(int, const char *, uint64_t, uint64_t, int *);
    obs_poll_fn poll;
    obs_transfer_fn transfer;
} obs_uds_ops_t;

static const obs_uds_ops_t uds_ops;

bool keel_obs_wire_wait(int fd, bool writing, uint64_t expires, const obs_uds_ops_t *ops);
int keel_obs_wire_serve(keel_obs_stub_t *stub, int fd, obs_frame_t *frame, const obs_uds_ops_t *ops);

static int uds_poll(int fd, bool writing, int timeout) {
    const short events = writing ? POLLOUT : POLLIN;
    struct pollfd pfd = {fd, events, 0};
    const int ready = poll(&pfd, 1, timeout);
    if (ready > 0) return (pfd.revents & (events | POLLHUP)) ? 1 : -1;
    return ready < 0 && errno != EINTR ? -1 : 0;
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

enum { UDS_CONNECT_FAILED, UDS_CONNECT_DONE, UDS_CONNECT_PENDING };

typedef struct {
    bool (*pipe)(int *);
    bool (*spawn)(void *);
    bool (*enter)(int, uint64_t);
    int (*dup)(int);
    int (*connect)(int, const void *, uint32_t);
    int (*setcancelstate)(int, int *);
    int (*close)(int);
    ssize_t (*read)(int, void *, size_t);
    ssize_t (*write)(int, const void *, size_t);
    int *(*error)(void);
} obs_darwin_connector_ops_t;

void *keel_obs_darwin_connect_worker(void *job);
int keel_obs_darwin_connect(int fd, int directory, const void *address, uint32_t size, uint64_t expires,
                            int *fds, int cancel_state, const obs_uds_ops_t *ops,
                            const obs_darwin_connector_ops_t *connector);

static bool uds_darwin_enter(int directory, uint64_t expires) {
    sigset_t signals;
    return sigfillset(&signals) == 0 && pthread_sigmask(SIG_BLOCK, &signals, NULL) == 0 &&
           obs_monotonic_now() < expires && pthread_fchdir_np(directory) == 0;
}

static int uds_darwin_dup(int fd) {
    return fcntl(fd, F_DUPFD_CLOEXEC, 0);
}

static int uds_darwin_connect(int fd, const void *address, uint32_t size) {
    if (connect(fd, address, size) == 0) return UDS_CONNECT_DONE;
    return errno == EINPROGRESS ? UDS_CONNECT_PENDING : UDS_CONNECT_FAILED;
}

static bool uds_darwin_pipe(int *fds) {
    if (pipe(fds) < 0) return false;
    if (fcntl(fds[0], F_SETFD, FD_CLOEXEC) == 0 && fcntl(fds[1], F_SETFD, FD_CLOEXEC) == 0 &&
        fcntl(fds[1], F_SETNOSIGPIPE, 1) == 0) return true;
    close(fds[1]);
    return false;
}

static bool uds_darwin_spawn(void *job) {
    pthread_attr_t attrs;
    if (pthread_attr_init(&attrs) != 0) return false;
    pthread_t worker;
    const bool started = pthread_attr_setdetachstate(&attrs, PTHREAD_CREATE_DETACHED) == 0 &&
                         pthread_create(&worker, &attrs, keel_obs_darwin_connect_worker, job) == 0;
    pthread_attr_destroy(&attrs);
    return started;
}

static int uds_connect_relative(int fd, int directory_fd, const struct sockaddr_un *addr,
                                socklen_t len, uint64_t expires) {
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0) return -1;
    static const obs_darwin_connector_ops_t connector = {
        uds_darwin_pipe, uds_darwin_spawn, uds_darwin_enter, uds_darwin_dup, uds_darwin_connect,
        pthread_setcancelstate, close, read, write, __error,
    };
    int fds[3] = {-1, -1, 0};
    int result;
    pthread_cleanup_push(uds_close_fd, &fds[0]);
    result = keel_obs_darwin_connect(fd, directory_fd, addr, len, expires, fds, cancel_state, &uds_ops, &connector);
    pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, NULL);
    pthread_cleanup_pop(1);
    pthread_setcancelstate(cancel_state, NULL);
    if (result == UDS_CONNECT_DONE) return 0;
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
    const bool ready = child > 0 && keel_obs_wire_wait(done[0], false, expires, &uds_ops);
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
    if (!size || !socket_disable_sigpipe(fd)) return false;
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
        if (errno != EINPROGRESS || !keel_obs_wire_wait(fd, true, expires, &uds_ops) ||
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &error_size) < 0 || error)
            return false;
    }
    return true;
}

static int64_t uds_transfer(int fd, intptr_t buffer, size_t size, bool writing, bool server) {
    const ssize_t count = writing ? send(fd, (void *)buffer, size, KEEL_SEND_FLAGS)
                                  : recv(fd, (void *)buffer, size, server ? MSG_WAITALL : 0);
    if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) return -2;
    return count;
}

static int uds_open_socket(void) {
#if defined(__linux__)
    return socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0 || (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && fcntl(fd, F_SETFL, O_NONBLOCK) == 0))
        return fd;
    close(fd);
    return -1;
#endif
}

typedef struct {
    int fd;
    keel_obs_wire_hdr_t tx, rx;
    keel_obs_uds_identity_t identity;
} obs_exchange_t;

_Static_assert(offsetof(obs_exchange_t, tx) == 8 && offsetof(obs_exchange_t, identity) == 72,
               "exchange workspace layout");

size_t keel_obs_wire_exchange(const obs_uds_ops_t *ops, obs_exchange_t *work, int dir,
                             const char *name, const keel_obs_uds_identity_t *identity,
                             uint32_t timeout_ms, const void *request, size_t request_size,
                             void *reply, size_t reply_capacity);

static bool uds_exchange_connect(int dir, const char *name, uint64_t owner, uint64_t expires, int *fd) {
    *fd = uds_open_socket();
    return *fd >= 0 && uds_connect(*fd, dir, name, expires) && peer_matches(*fd, (uid_t)owner);
}

static const obs_uds_ops_t uds_ops = {keel_obs_uds_identify, uds_exchange_connect, uds_poll, uds_transfer};

size_t keel_obs_uds_exchange(int dir, const char *name, const keel_obs_uds_identity_t *identity,
                             uint32_t timeout_ms, const void *request, size_t request_size,
                             void *reply, size_t reply_capacity) {
    obs_exchange_t work = {.fd = -1};
    size_t size;
    pthread_cleanup_push(uds_close_fd, &work.fd);
    size = keel_obs_wire_exchange(&uds_ops, &work, dir, name, identity, timeout_ms, request, request_size,
                                  reply, reply_capacity);
    pthread_cleanup_pop(1);
    return size;
}

int keel_obs_listen(keel_obs_stub_t *stub, const char *path) {
    struct sockaddr_un addr = {0};
    if (stub->listener >= 0 || !uds_address(&addr, -1, path)) return -1;
    int fd = uds_open_socket();
    if (fd < 0) return -1;
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
        if (chmod(path, 0600) == 0 && listen(fd, 16) == 0) {
            memcpy(stub->socket_path, addr.sun_path, sizeof(stub->socket_path));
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
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0 ||
        !socket_disable_sigpipe(fd)) return -1;
    obs_frame_t frame;
    return keel_obs_wire_serve(stub, fd, &frame, &uds_ops);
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

/* ============================================================================
 * KOV-1314 (S1-1) + R-Boot + W-Err + R-Spin + R-Frag + S-SubBucket + S-Digest:
 * Linux Out-of-Band MAP_SHARED Flight Ring, $XDG_RUNTIME_DIR/kova/<uid>/ (0700),
 * 512B BootContractHeaderV1, & RO External SeqLock Postmortem Surface
 * ============================================================================ */
#if defined(__linux__)
static void flight_publish_breadcrumb(uint32_t site_id);
#endif

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_err_breadcrumbs_record_cold(keel_err_breadcrumbs_16b_t *ring, uint32_t *cursor, uint32_t site_id) {
    if (!ring || !cursor) return;
    uint32_t idx = (*cursor) & 3u;
    ring->sites[idx] = site_id;
    *cursor = (*cursor) + 1u;
#if defined(__linux__)
    flight_publish_breadcrumb(site_id);
#endif
}

#if defined(__linux__)
#include <sys/resource.h>

/* The lock protects explicitly opened handles from global cold-path reporters.
 * Publication itself never waits for a competing reporter. */
static pthread_mutex_t flight_lock = PTHREAD_MUTEX_INITIALIZER;
static keel_obs_shm_oob_handle_t* g_keel_active_oob_shm;
static keel_obs_shm_oob_handle_t process_flight;
static keel_obs_shm_oob_handle_t* process_flight_open;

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
    boot->boot_mono_ns = obs_monotonic_now();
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

int keel_obs_shm_oob_open(keel_obs_shm_oob_handle_t* out, const char* dir_path,
                          const char* file_path, size_t requested_bytes,
                          uint32_t restart_gen, int force_fallocate_fail) {
    if (!out) return -1;
    memset(out, 0, sizeof(*out));
    out->fd = -1;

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
        if (p == MAP_FAILED) return -1;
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
    out->hdr->version = 1u;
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
    keel_flight_watchdog_t* watchdog = (void*)((char*)out->hdr + sizeof(*out->hdr));
    watchdog->magic = KEEL_FLIGHT_WATCHDOG_MAGIC;
    out->hdr->carrier_count = KEEL_OBS_MAX_CARRIERS;
    for (uint32_t i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i)
        out->hdr->carriers[i].carrier_id = i;
    __atomic_store_n(&out->hdr->magic, KEEL_OBS_SHM_MAGIC, __ATOMIC_RELEASE);
    pthread_mutex_lock(&flight_lock);
    g_keel_active_oob_shm = out;
    if (out == &process_flight) process_flight_open = out;
    pthread_mutex_unlock(&flight_lock);
    return 0;
}

#include "../obs/flight_watchdog.inc"

static void flight_open_process(void) {
    const char* enabled = getenv("KEEL_OBS_FLIGHT_RECORDER");
    if (!enabled || strcmp(enabled, "1") != 0) return;
    char dir[512];
    char path[640];
    const uint64_t now = obs_monotonic_now();
    if (keel_obs_resolve_xdg_runtime_dir(dir, sizeof(dir)) == 0) {
        int n = snprintf(path, sizeof(path), "%s/flight-%u-%llu.shm", dir,
                         (unsigned)getpid(), (unsigned long long)now);
        if (n > 0 && (size_t)n < sizeof(path)) {
            (void)keel_obs_shm_oob_open(&process_flight, dir, path, KEEL_OBS_SHM_MIN_BYTES,
                                        (uint32_t)(now ^ (now >> 32)), 0);
            if (process_flight.hdr) flight_start_watchdog(process_flight.hdr);
            return;
        }
    }
    (void)keel_obs_shm_oob_open(&process_flight, NULL, NULL, KEEL_OBS_SHM_MIN_BYTES,
                                (uint32_t)(now ^ (now >> 32)), 0);
    if (process_flight.hdr) flight_start_watchdog(process_flight.hdr);
}

void keel_obs_flight_start(void) {
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, flight_open_process);
}

static void flight_publish_event(keel_obs_shm_header_t* hdr, const keel_obs_shm_event64_t* ev) {
    uint64_t idx = atomic_load_explicit(&hdr->write_cursor, memory_order_relaxed);
    if (idx == UINT64_MAX) return;
    keel_obs_shm_event64_t* slot = &hdr->ring[idx % KEEL_OBS_SHM_EVENT_SLOTS];
    __atomic_store_n(&slot->seq, 0u, __ATOMIC_RELAXED);
    atomic_thread_fence(memory_order_release);
#define STORE_EVENT(field) __atomic_store_n(&slot->field, ev->field, __ATOMIC_RELAXED)
    KEEL_FLIGHT_EVENT_FIELDS(STORE_EVENT);
#undef STORE_EVENT
    __atomic_store_n(&slot->seq, idx + 1u, __ATOMIC_RELEASE);
    atomic_store_explicit(&hdr->write_cursor, idx + 1u, memory_order_release);
}

void keel_obs_shm_oob_publish_event(keel_obs_shm_oob_handle_t* h, const keel_obs_shm_event64_t* ev) {
    if (!h || !ev || pthread_mutex_trylock(&flight_lock) != 0) return;
    if (h->hdr) flight_publish_event(h->hdr, ev);
    pthread_mutex_unlock(&flight_lock);
}

static void flight_publish_breadcrumb(uint32_t site_id) {
    if (pthread_mutex_trylock(&flight_lock) != 0) return;
    if (g_keel_active_oob_shm) {
        const keel_obs_shm_event64_t event = {
            .mono_ns = obs_monotonic_now(), .kind = KEEL_FLIGHT_ERR_BREADCRUMB, .site_id = site_id,
        };
        flight_publish_event(g_keel_active_oob_shm->hdr, &event);
    }
    pthread_mutex_unlock(&flight_lock);
}

void keel_obs_flight_log_anchor(const keel_obs_log_anchor_t* anchor) {
    if (pthread_mutex_trylock(&flight_lock) != 0) return;
    if (g_keel_active_oob_shm) {
        const keel_obs_shm_event64_t event = {
            .mono_ns = anchor->mono_ns, .task_id_gen = anchor->task_id_gen, .span_id = anchor->span_id,
            .kind = anchor->severity == 2u ? KEEL_FLIGHT_LOG_WARN : KEEL_FLIGHT_LOG_ERROR,
            .site_id = anchor->site_id, .arg0 = anchor->log_seq,
            .arg1 = anchor->trace_id_hi, .arg2 = anchor->trace_id_lo,
        };
        flight_publish_event(g_keel_active_oob_shm->hdr, &event);
    }
    pthread_mutex_unlock(&flight_lock);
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

void keel_obs_shm_oob_record_fatal_trap(keel_obs_shm_oob_handle_t* h, uint32_t trap_kind,
                                        uint32_t site_id, uint64_t mono_ns,
                                        uint64_t task_id_gen, uint64_t lhs_val, uint64_t rhs_val) {
    if (!h || pthread_mutex_trylock(&flight_lock) != 0) return;
    if (h->hdr) flight_publish_fatal(h->hdr, (keel_obs_shm_fatal_v1_t){
        .trap_kind = trap_kind, .site_id = site_id, .active_site_id = site_id,
        .mono_ns = mono_ns, .task_id_gen = task_id_gen, .lhs_val = lhs_val, .rhs_val = rhs_val,
    });
    pthread_mutex_unlock(&flight_lock);
}

static void flight_publish_invariant(keel_obs_shm_header_t* hdr,
                                     uint32_t site_id, uint32_t build_id_fold32,
                                     uint64_t chaos_seed, uint64_t transcript_hash,
                                     uint64_t lhs_val, uint64_t rhs_val) {
    flight_publish_fatal(hdr, (keel_obs_shm_fatal_v1_t){
        .trap_kind = KEEL_OBS_TRAP_INVARIANT_VIOLATION, .site_id = site_id, .active_site_id = site_id,
        .mono_ns = obs_monotonic_now(), .build_id_fold32 = build_id_fold32,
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
    if (!h || pthread_mutex_trylock(&flight_lock) != 0) return;
    if (h->hdr)
        flight_publish_invariant(h->hdr, active_site_id, build_id_fold32, chaos_seed,
                                  transcript_hash, lhs_val, rhs_val);
    pthread_mutex_unlock(&flight_lock);
}

void keel_obs_record_global_invariant_fatal(uint32_t active_site_id, uint32_t build_id_fold32,
                                            uint64_t chaos_seed, uint64_t transcript_hash,
                                            uint64_t lhs_val, uint64_t rhs_val) {
    if (pthread_mutex_trylock(&flight_lock) != 0) return;
    keel_obs_shm_oob_handle_t* h = g_keel_active_oob_shm;
    if (h) flight_publish_invariant(h->hdr, active_site_id, build_id_fold32, chaos_seed,
                                    transcript_hash, lhs_val, rhs_val);
    pthread_mutex_unlock(&flight_lock);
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

void keel_obs_shm_oob_close(keel_obs_shm_oob_handle_t* h) {
    if (!h) return;
    pthread_mutex_lock(&flight_lock);
    if (process_flight_open == h) process_flight_open = NULL;
    if (g_keel_active_oob_shm == h) g_keel_active_oob_shm = process_flight_open;
    if (h->hdr && h->mapped_bytes > 0) munmap(h->hdr, h->mapped_bytes);
    if (h->fd >= 0) close(h->fd);
    memset(h, 0, sizeof(*h));
    h->fd = -1;
    pthread_mutex_unlock(&flight_lock);
}
#else
int keel_obs_resolve_xdg_runtime_dir(char *out_dir, size_t cap) {
    (void)out_dir;
    (void)cap;
    return -1;
}
void keel_obs_record_global_invariant_fatal(uint32_t active_site_id, uint32_t build_id_fold32,
                                            uint64_t chaos_seed, uint64_t transcript_hash,
                                            uint64_t lhs_val, uint64_t rhs_val) {
    (void)active_site_id;
    (void)build_id_fold32;
    (void)chaos_seed;
    (void)transcript_hash;
    (void)lhs_val;
    (void)rhs_val;
}
#endif
