// verify_cmd: cc -std=c11 -Wall -Wextra -O2 -pthread -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c runtime/native/rt_host_daemon_pal.c tests/rt_c99/test_rt_lazy_tls.c -o /tmp/f1a_test_rt_lazy_tls && /tmp/f1a_test_rt_lazy_tls && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
// POSIX primitives for the compiler coordinator. Policy lives in compiler/daemon_*.kova.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#include <stdint.h>
#include <stdio.h>
#ifdef KD_BRIDGE_LOADER
#include <dlfcn.h>
#include <limits.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

static void *bridge;
static pthread_once_t once = PTHREAD_ONCE_INIT;
static void open_bridge(void) {
    char path[PATH_MAX], full[PATH_MAX];
#ifdef __APPLE__
    uint32_t size = sizeof path;
    if (_NSGetExecutablePath(path, &size)) abort();
#else
    ssize_t n = readlink("/proc/self/exe", path, sizeof path - 1);
    if (n <= 0) abort();
    path[n] = 0;
#endif
    if (!realpath(path, full)) abort();
    char *base = strrchr(full, '/') + 1;
    if ((size_t)(base - full) + sizeof KD_BRIDGE_NAME > sizeof full) abort();
    strcpy(base, KD_BRIDGE_NAME);
    bridge = dlopen(full, RTLD_LOCAL | RTLD_NOW);
    if (!bridge) {
        fprintf(stderr, "kova: cannot load LLVM bridge: %s\n", dlerror());
        abort();
    }
}
void *kd_bridge_symbol(const char *name) {
    pthread_once(&once, open_bridge);
    void *symbol = dlsym(bridge, name);
    if (!symbol) {
        fprintf(stderr, "kova: missing LLVM bridge symbol: %s\n", name);
        abort();
    }
    return symbol;
}
#elif !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <spawn.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <libproc.h>
#ifndef POSIX_SPAWN_CLOEXEC_DEFAULT
#error "POSIX_SPAWN_CLOEXEC_DEFAULT must be defined on Apple platforms"
#endif
#endif

static int kd_valid_io_size(int64_t size) {
    return size >= 0 && (uint64_t)size <= (uint64_t)SIZE_MAX &&
           (uint64_t)size <= (uint64_t)SSIZE_MAX;
}

static int kd_valid_pid(int64_t pid, pid_t *out) {
    if (pid <= 1) return 0;
    if (sizeof(pid_t) < sizeof(int64_t)) {
        uint64_t max_pid = ((uint64_t)1 << (sizeof(pid_t) * CHAR_BIT - 1)) - 1;
        if ((uint64_t)pid > max_pid) return 0;
    }
    pid_t narrowed = (pid_t)pid;
    if (narrowed <= 1 || (int64_t)narrowed != pid) return 0;
    if (out) *out = narrowed;
    return 1;
}

int kova_pal_host_posix(void) { return 1; }

// Unlike the daemon, user listeners must never chmod a parent directory
// or remove an existing pathname. The caller owns the bound pathname.
int kova_pal_unix_bind(const char *path, int64_t len) {
    struct sockaddr_un addr = {0};
    if (len <= 0 || (uint64_t)len >= sizeof addr.sun_path || strlen(path) != (size_t)len)
        return -1;
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, len + 1);
#ifdef __APPLE__
    addr.sun_len = sizeof addr;
#endif
#ifdef __linux__
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
#else
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
#endif
    if (fd < 0) return -1;
#ifndef __linux__
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) || fcntl(fd, F_SETFL, O_NONBLOCK)) goto fail;
#endif
    if (bind(fd, (struct sockaddr *)&addr, sizeof addr)) goto fail;
    if (!listen(fd, SOMAXCONN)) return fd;
    unlink(path);
fail:
    close(fd);
    return -1;
}

int64_t kd_chunk(int fd, void *buf, int64_t size) {
    if (!kd_valid_io_size(size) || (size > 0 && !buf)) {
        errno = EINVAL;
        return -1;
    }
    return (int64_t)recv(fd, buf, (size_t)size, MSG_DONTWAIT);
}
int kd_output(int fd, const char *buf, int64_t size) {
    while (size > 0) {
        ssize_t n = write(fd, buf, (size_t)size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return 0;
        size -= n;
        buf += n;
    }
    return 1;
}
static int open_lock_fd(const char *path, int flags, mode_t perm) {
    int fd;
    do {
        fd = (flags & O_CREAT) ? open(path, flags, perm) : open(path, flags);
    } while (fd < 0 && errno == EINTR);
    return fd;
}

static int lock_file(const char *path, int mode) {
    int fd;
    if (mode & LOCK_SH) {
        fd = open_lock_fd(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW, 0);
        if (fd < 0 && errno == ENOENT) {
            fd = open_lock_fd(path, O_RDONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
        }
    } else {
        fd = open_lock_fd(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    }
    if (fd < 0) return -1;
    while (flock(fd, mode)) {
        if (errno == EINTR) continue;
        int busy = errno == EWOULDBLOCK || errno == EAGAIN;
        close(fd);
        return busy ? -2 : -1;
    }
    return fd;
}

int kd_lock(const char *path, int blocking) {
    int result = lock_file(path, LOCK_EX | (blocking ? 0 : LOCK_NB));
    return result < 0 ? -1 : result;
}

int kova_pal_flock(const char *path, int shared) {
    return lock_file(path, LOCK_NB | (shared ? LOCK_SH : LOCK_EX));
}
void kova_pal_unlock(int fd) { close(fd); }

int kova_pal_symlink(const char *target, const char *path) {
    return symlink(target, path);
}
int64_t kova_pal_readlink(const char *path, void *buf, int64_t size) {
    if (!path || !kd_valid_io_size(size) || (size > 0 && !buf)) {
        errno = EINVAL;
        return -1;
    }
    return (int64_t)readlink(path, buf, (size_t)size);
}

int kd_peer(int fd) {
#ifdef __linux__
    struct ucred peer;
    socklen_t size = sizeof peer;
    return !getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &size) &&
           size == sizeof peer && peer.uid == geteuid();
#else
    uid_t uid;
    gid_t gid;
    return !getpeereid(fd, &uid, &gid) && uid == geteuid();
#endif
}

// Each process has one reactor thread. Reset the interest set after every wait.
enum { KD_INTEREST_CAP = 4096 };
typedef struct {
    struct pollfd entries[KD_INTEREST_CAP];
    nfds_t count;
} kd_interests_t;
#ifndef PTHREAD_DESTRUCTOR_ITERATIONS
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif
static _Thread_local kd_interests_t* kd_interests;
static pthread_once_t kd_interests_once = PTHREAD_ONCE_INIT;
static pthread_key_t kd_interests_key;
static unsigned char kd_interests_tombstones[PTHREAD_DESTRUCTOR_ITERATIONS + 1];
static _Atomic size_t kd_interests_live_storages;

static int kd_interests_is_tombstone(const void* value) {
    uintptr_t addr = (uintptr_t)value;
    uintptr_t base = (uintptr_t)kd_interests_tombstones;
    return addr >= base && addr < base + sizeof(kd_interests_tombstones);
}

size_t kd_interests_live_storage_count(void) {
    return atomic_load_explicit(&kd_interests_live_storages, memory_order_acquire);
}

static void kd_interests_free(kd_interests_t* interests) {
    free(interests);
    atomic_fetch_sub_explicit(&kd_interests_live_storages, 1, memory_order_relaxed);
}

static void kd_interests_release(void* value) {
    if (kd_interests_is_tombstone(value)) {
        size_t index = (size_t)((const unsigned char*)value - kd_interests_tombstones);
        if (index + 1 < sizeof(kd_interests_tombstones) &&
            pthread_setspecific(kd_interests_key, &kd_interests_tombstones[index + 1]) != 0) {
            abort();
        }
        return;
    }
    kd_interests_t* interests = value;
    if (interests == NULL) return;
#if !defined(__APPLE__)
    if (kd_interests == interests) kd_interests = NULL;
#endif
    if (pthread_setspecific(kd_interests_key, &kd_interests_tombstones[0]) != 0) abort();
    kd_interests_free(interests);
}

static void kd_interests_init(void) {
    if (pthread_key_create(&kd_interests_key, kd_interests_release) != 0) abort();
}

static kd_interests_t* kd_interests_lookup(void) {
#if !defined(__APPLE__)
    kd_interests_t* interests = kd_interests;
    if (interests != NULL) return interests;
#endif
    if (pthread_once(&kd_interests_once, kd_interests_init) != 0) abort();
    void* keyed = pthread_getspecific(kd_interests_key);
    if (kd_interests_is_tombstone(keyed)) return NULL;
    if (keyed != NULL) {
#if !defined(__APPLE__)
        kd_interests = (kd_interests_t*)keyed;
#endif
        return (kd_interests_t*)keyed;
    }
    return NULL;
}

static kd_interests_t* kd_interests_get(void) {
    kd_interests_t* interests = kd_interests_lookup();
    if (interests != NULL) return interests;
    if (kd_interests_is_tombstone(pthread_getspecific(kd_interests_key))) return NULL;
    interests = calloc(1, sizeof(*interests));
    if (interests == NULL) abort();
    atomic_fetch_add_explicit(&kd_interests_live_storages, 1, memory_order_relaxed);
    if (pthread_setspecific(kd_interests_key, interests) != 0) {
        kd_interests_free(interests);
        abort();
    }
#if !defined(__APPLE__)
    kd_interests = interests;
#endif
    return interests;
}

void kd_interests_teardown(void) {
    if (pthread_once(&kd_interests_once, kd_interests_init) != 0) abort();
    void* keyed = pthread_getspecific(kd_interests_key);
    kd_interests_t* local = kd_interests;
    kd_interests = NULL;
    if (keyed == NULL && local != NULL) keyed = local;
    if (pthread_setspecific(kd_interests_key, NULL) != 0) {
        kd_interests = local;
        return;
    }
    if (keyed == NULL || kd_interests_is_tombstone(keyed)) return;
    kd_interests_free((kd_interests_t*)keyed);
}

int kd_add(int fd) {
    if (fd < 0) return -1;
    kd_interests_t* interests = kd_interests_get();
    if (interests == NULL) return -1;
    if (interests->count == KD_INTEREST_CAP) return -1;
    interests->entries[interests->count] = (struct pollfd){fd, POLLIN, 0};
    return (int)interests->count++;
}
int kd_poll(int timeout) {
    kd_interests_t* interests = kd_interests_lookup();
    if (interests == NULL) return poll(NULL, 0, timeout);
    int rc = poll(interests->entries, interests->count, timeout);
    interests->count = 0;
    return rc;
}
int kd_ready(int i) {
    kd_interests_t* interests = kd_interests_lookup();
    return interests != NULL && i >= 0 && i < KD_INTEREST_CAP &&
           interests->entries[i].revents != 0;
}

int64_t kd_cores(void) { return sysconf(_SC_NPROCESSORS_ONLN); }
int64_t kd_rss_bytes(int64_t pid) {
#ifdef __APPLE__
    struct proc_taskinfo info;
    if (proc_pidinfo((int)pid, PROC_PIDTASKINFO, 0, &info, sizeof info) == sizeof info)
        return (int64_t)info.pti_resident_size;
#elif defined(__linux__)
    char path[64];
    snprintf(path, sizeof path, "/proc/%ld/statm", (long)pid);
    FILE *f = fopen(path, "r");
    if (f) {
        long pages = 0;
        int n = fscanf(f, "%*d %ld", &pages);
        fclose(f);
        if (n == 1) return pages * sysconf(_SC_PAGESIZE);
    }
#endif
    return 0;
}

void kd_kill_pgroup(int64_t pid, int sig) {
    pid_t target;
    if (!kd_valid_pid(pid, &target)) return;
    kill(-target, sig);
    if (sig == SIGKILL) while (waitpid(target, NULL, 0) < 0 && errno == EINTR) {}
}

int kd_ready_fd(int fd) {
    char byte = 1;
    int ok = write(fd, &byte, 1) == 1;
    close(fd);
    return ok;
}
void kd_worker_init(void) {
    fcntl(3, F_SETFD, FD_CLOEXEC);
    fcntl(3, F_SETFL, O_NONBLOCK);
}
void kd_flush(void) { fflush(NULL); }

// Child fd 3 is a readiness channel for serve, or a duplex worker channel.
// Use spawn file actions so the coordinator never redirects its own stdio.
static int64_t spawn_group(const char *path, uintptr_t argv, uintptr_t env, int *fds, int streaming) {
    int pair[3][2] = {{-1,-1},{-1,-1},{-1,-1}};
    int n = fds ? 3 : 1;
    pid_t pid = -1;
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attr;
    if (posix_spawn_file_actions_init(&actions)) return -1;
    if (posix_spawnattr_init(&attr)) goto cleanup;
    sigset_t defaults;
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGTERM);
    if (streaming) sigaddset(&defaults, SIGPIPE);
    short spawn_flags = POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF;
#ifdef POSIX_SPAWN_CLOEXEC_DEFAULT
    spawn_flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    if (posix_spawnattr_setflags(&attr, spawn_flags) ||
        posix_spawnattr_setsigdefault(&attr, &defaults) ||
        posix_spawnattr_setpgroup(&attr, 0)) goto done;
    for (int i = 0; i < n; ++i) {
#ifdef __linux__
        if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, pair[i])) goto done;
#else
        if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair[i])) goto done;
#endif
        // File actions must not clobber a later source when stdio was closed.
        for (int j = 0; j < 2; ++j) {
            int fd = pair[i][j];
            if (fd <= 3) {
                int high = fcntl(fd, F_DUPFD_CLOEXEC, 4);
                if (high < 0) goto done;
                close(fd);
                pair[i][j] = high;
            } else if (fcntl(fd, F_SETFD, FD_CLOEXEC)) goto done;
        }
        if (streaming) {
#ifdef SO_NOSIGPIPE
            int enabled = 1;
            if (setsockopt(pair[i][0], SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof enabled)) goto done;
#endif
            if (shutdown(pair[i][0], i ? SHUT_WR : SHUT_RD)) goto done;
        }
        if (fcntl(pair[i][0], F_SETFL, O_NONBLOCK) ||
            posix_spawn_file_actions_adddup2(&actions, pair[i][1], streaming || i ? i : 3)) goto done;
    }
    if (!streaming) {
        for (int i = 0; i < (fds ? 1 : 3); ++i)
            if (posix_spawn_file_actions_addopen(&actions, i, "/dev/null", O_RDWR, 0)) goto done;
    }
    if (posix_spawn(&pid, path, &actions, &attr, (char **)argv, (char **)env)) {
        pid = -1;
        goto done;
    }
    if (fds) {
        for (int i = 0; i < n; ++i) {
            fds[i] = pair[i][0];
            pair[i][0] = -1;
        }
    } else {
        close(pair[0][1]);
        pair[0][1] = -1;
        struct pollfd p = {pair[0][0], POLLIN, 0};
        char byte;
        if (poll(&p, 1, 10000) <= 0 || read(p.fd, &byte, 1) != 1) {
            kd_kill_pgroup(pid, SIGKILL);
            pid = -1;
        }
    }
done:
    posix_spawnattr_destroy(&attr);
cleanup:
    posix_spawn_file_actions_destroy(&actions);
    for (int i = 0; i < n; ++i)
        for (int j = 0; j < 2; ++j)
            if (pair[i][j] >= 0) close(pair[i][j]);
    return pid;
}

int64_t kd_spawn_worker(const char *path, uintptr_t argv, uintptr_t env, int *fds) {
    return spawn_group(path, argv, env, fds, 0);
}

// The packed arguments are owned by the caller until posix_spawn returns.
int64_t kova_pal_child_spawn(char *args, size_t size, size_t argc, int *fds) {
    if (!args || !fds || !size || !argc || argc > size || args[size - 1] ||
        argc >= SIZE_MAX / sizeof(char *)) {
        errno = EINVAL;
        return -1;
    }
    char **argv = calloc(argc + 1, sizeof *argv);
    if (!argv) return -1;
    size_t pos = 0;
    for (size_t i = 0; i < argc; ++i) {
        if (pos >= size) { free(argv); errno = EINVAL; return -1; }
        argv[i] = args + pos;
        pos += strlen(argv[i]) + 1;
    }
    if (pos != size || !argv[0][0]) {
        free(argv);
        errno = EINVAL;
        return -1;
    }
    extern char **environ;
    int64_t pid = spawn_group(argv[0], (uintptr_t)argv, (uintptr_t)environ, fds, 1);
    free(argv);
    return pid;
}

int kova_pal_child_signal(int64_t pid, int group) {
    pid_t target;
    if (!kd_valid_pid(pid, &target)) {
        errno = EINVAL;
        return -1;
    }
    return kill(group ? -target : target, SIGKILL);
}

// -2 running, -1 error, otherwise shell-compatible exit status.
int kova_pal_child_status(int64_t pid, int block) {
    pid_t target;
    if (!kd_valid_pid(pid, &target)) {
        errno = EINVAL;
        return -1;
    }
    int status;
    pid_t rc;
    do { rc = waitpid(target, &status, block ? 0 : WNOHANG); }
    while (rc < 0 && errno == EINTR);
    if (!rc) return -2;
    if (rc < 0) return -1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
#else
int64_t kova_pal_child_spawn(char *a, size_t n, size_t c, int *f) { return -3; }
int kova_pal_child_signal(int64_t p, int g) { return -3; }
int kova_pal_child_status(int64_t p, int b) { return -3; }
int kova_pal_host_posix(void) { return -3; }
int kova_pal_unix_bind(const char *p, int64_t n) { return -3; }
int64_t kd_chunk(int fd, void *buf, int64_t size) { return -1; }
int kd_output(int fd, const char *buf, int64_t size) { return 0; }
int kova_pal_flock(const char *p, int s) { return -3; }
void kova_pal_unlock(int fd) {}
int kova_pal_symlink(const char *t, const char *p) { return -3; }
int64_t kova_pal_readlink(const char *p, void *b, int64_t n) { return -3; }
int kd_lock(const char *p, int b) { return -1; }
int kd_peer(int fd) { return 0; }
int kd_add(int fd) { return -1; }
int kd_poll(int t) { return -1; }
int kd_ready(int i) { return 0; }
size_t kd_interests_live_storage_count(void) { return 0; }
int64_t kd_cores(void) { return 1; }
int64_t kd_rss_bytes(int64_t pid) { return 0; }
void kd_kill_pgroup(int64_t pid, int sig) {}
int kd_ready_fd(int fd) { return 0; }
void kd_worker_init(void) {}
void kd_flush(void) {}
int64_t kd_spawn_worker(const char *p, uintptr_t a, uintptr_t e, int *f) { return -1; }
#endif
