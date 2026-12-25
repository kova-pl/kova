#if !defined(_WIN32)
#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE 1
#endif
#elif !defined(_XOPEN_SOURCE)
#define _XOPEN_SOURCE 700
#endif
#endif

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

#if defined(__linux__)
#include <stdatomic.h>
#include <sys/inotify.h>
#endif

#if !defined(_WIN32)
static void check_cond(bool cond, const char* expr, int line) {
    if (!cond) {
        fprintf(stderr, "FAIL (%s:%d): %s\n", __FILE__, line, expr);
        abort();
    }
}

#define CHECK(cond) check_cond((cond), #cond, __LINE__)

extern char** environ;
extern int64_t kova_pal_socket_open(bool udp);
extern int64_t kova_pal_socket_accept(int64_t fd);

static void test_socket_cloexec_and_spawn(void) {
    int64_t udp = kova_pal_socket_open(true);
    CHECK(udp >= 0);
    CHECK((fcntl((int)udp, F_GETFD) & FD_CLOEXEC) != 0);
    CHECK((fcntl((int)udp, F_GETFL) & O_NONBLOCK) != 0);
    CHECK(close((int)udp) == 0);

    int64_t listener = kova_pal_socket_open(false);
    CHECK(listener >= 0);
    CHECK((fcntl((int)listener, F_GETFD) & FD_CLOEXEC) != 0);
    CHECK((fcntl((int)listener, F_GETFL) & O_NONBLOCK) != 0);

    int reuse = 1;
    CHECK(setsockopt((int)listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) == 0);
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    CHECK(bind((int)listener, (struct sockaddr*)&addr, sizeof(addr)) == 0);
    CHECK(listen((int)listener, 4) == 0);
    socklen_t addr_len = sizeof(addr);
    CHECK(getsockname((int)listener, (struct sockaddr*)&addr, &addr_len) == 0);

    int64_t client = kova_pal_socket_open(false);
    CHECK(client >= 0);
    int cr = connect((int)client, (struct sockaddr*)&addr, sizeof(addr));
    CHECK(cr == 0 || errno == EINPROGRESS);

    int64_t accepted = -1;
    for (int i = 0; i < 200; ++i) {
        accepted = kova_pal_socket_accept(listener);
        if (accepted >= 0) break;
        struct pollfd pfd = { .fd = (int)listener, .events = POLLIN, .revents = 0 };
        (void)poll(&pfd, 1, 10);
    }
    CHECK(accepted >= 0);
    CHECK((fcntl((int)accepted, F_GETFD) & FD_CLOEXEC) != 0);
    CHECK((fcntl((int)accepted, F_GETFL) & O_NONBLOCK) != 0);

    /* Verify accepted FD is not inherited across posix_spawn/exec. */
    char cmd[128];
    snprintf(cmd, sizeof(cmd),
             "if ( : <&%d ) 2>/dev/null; then exit 1; else exit 0; fi", (int)accepted);
    char* argv[] = { "sh", "-c", cmd, NULL };
    pid_t pid = -1;
    CHECK(posix_spawn(&pid, "/bin/sh", NULL, NULL, argv, environ) == 0);
    int status = 0;
    CHECK(waitpid(pid, &status, 0) == pid);
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);

    CHECK(close((int)accepted) == 0);
    CHECK(close((int)client) == 0);
    CHECK(close((int)listener) == 0);
}
#endif

#if defined(__linux__)
extern intptr_t kova_pal_watch_open(const char* path, uint32_t limit);
extern int kova_pal_watch_fd(intptr_t root);
extern int kova_pal_watch_take(intptr_t root);
extern int kova_pal_watch_stop(intptr_t root);

extern int __real_inotify_add_watch(int fd, const char* pathname, uint32_t mask);

static _Atomic size_t g_inotify_add_watch_calls = 0;
static _Atomic size_t g_inotify_injected_hits = 0;
static const char* g_inject_path = NULL;
static int g_inject_errno = 0;

int __wrap_inotify_add_watch(int fd, const char* pathname, uint32_t mask) {
    atomic_fetch_add_explicit(&g_inotify_add_watch_calls, 1, memory_order_relaxed);
    if (g_inject_path != NULL && pathname != NULL && strcmp(pathname, g_inject_path) == 0) {
        atomic_fetch_add_explicit(&g_inotify_injected_hits, 1, memory_order_relaxed);
        errno = g_inject_errno;
        return -1;
    }
    return __real_inotify_add_watch(fd, pathname, mask);
}

static void reset_watch_fault(const char* path, int err) {
    g_inject_path = path;
    g_inject_errno = err;
    atomic_store_explicit(&g_inotify_injected_hits, 0, memory_order_relaxed);
}

static void join_path(char* out, size_t cap, const char* base, const char* name) {
    int n = snprintf(out, cap, "%s/%s", base, name);
    CHECK(n > 0 && (size_t)n < cap);
}

static void write_file(const char* path, const char* text) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    CHECK(fd >= 0);
    size_t len = strlen(text);
    ssize_t written = write(fd, text, len);
    CHECK(written == (ssize_t)len);
    CHECK(close(fd) == 0);
}

static bool watch_wait_event(intptr_t root, int timeout_ms) {
    int wfd = kova_pal_watch_fd(root);
    if (wfd < 0) return false;
    struct pollfd pfd = { .fd = wfd, .events = POLLIN, .revents = 0 };
    if (poll(&pfd, 1, timeout_ms) <= 0) return false;
    return kova_pal_watch_take(root) > 0;
}

static void test_fswatch_add_dir_error_policy(void) {
    char root_dir[] = "/tmp/kova-fswatch-err-XXXXXX";
    CHECK(mkdtemp(root_dir) != NULL);

    char sub_eacces[256], sub_enoent[256], sub_enospc[256], sibling[256], sib_file[256];
    join_path(sub_eacces, sizeof(sub_eacces), root_dir, "sub_eacces");
    join_path(sub_enoent, sizeof(sub_enoent), root_dir, "sub_enoent");
    join_path(sub_enospc, sizeof(sub_enospc), root_dir, "sub_enospc");
    join_path(sibling, sizeof(sibling), root_dir, "sibling");
    join_path(sib_file, sizeof(sib_file), sibling, "a.txt");
    CHECK(mkdir(sub_eacces, 0700) == 0);
    CHECK(mkdir(sub_enoent, 0700) == 0);
    CHECK(mkdir(sub_enospc, 0700) == 0);
    CHECK(mkdir(sibling, 0700) == 0);

    /* Subdir (level > 0) EACCES must be skipped without aborting watch open. */
    reset_watch_fault(sub_eacces, EACCES);
    intptr_t root = kova_pal_watch_open(root_dir, 64);
    CHECK(root > 0);
    CHECK(atomic_load_explicit(&g_inotify_injected_hits, memory_order_relaxed) == 1);
    write_file(sib_file, "ok");
    CHECK(watch_wait_event(root, 2000));
    int wfd = kova_pal_watch_stop(root);
    if (wfd >= 0) CHECK(close(wfd) == 0);

    /* Subdir (level > 0) ENOENT must also be skipped without aborting watch open. */
    reset_watch_fault(sub_enoent, ENOENT);
    root = kova_pal_watch_open(root_dir, 64);
    CHECK(root > 0);
    CHECK(atomic_load_explicit(&g_inotify_injected_hits, memory_order_relaxed) == 1);
    wfd = kova_pal_watch_stop(root);
    if (wfd >= 0) CHECK(close(wfd) == 0);

    /* Subdir ENOSPC (watch limit exhaustion) must still fail watch open. */
    reset_watch_fault(sub_enospc, ENOSPC);
    CHECK(kova_pal_watch_open(root_dir, 64) == 0);
    CHECK(atomic_load_explicit(&g_inotify_injected_hits, memory_order_relaxed) == 1);

    /* Root (level == 0) EACCES and ENOENT must still fail watch open. */
    reset_watch_fault(root_dir, EACCES);
    CHECK(kova_pal_watch_open(root_dir, 64) == 0);
    CHECK(atomic_load_explicit(&g_inotify_injected_hits, memory_order_relaxed) == 1);

    reset_watch_fault(root_dir, ENOENT);
    CHECK(kova_pal_watch_open(root_dir, 64) == 0);
    CHECK(atomic_load_explicit(&g_inotify_injected_hits, memory_order_relaxed) == 1);

    reset_watch_fault(NULL, 0);
    (void)unlink(sib_file);
    CHECK(rmdir(sibling) == 0);
    CHECK(rmdir(sub_enospc) == 0);
    CHECK(rmdir(sub_enoent) == 0);
    CHECK(rmdir(sub_eacces) == 0);
    CHECK(rmdir(root_dir) == 0);
}

static void test_fswatch_rmdir_no_rescan_and_mkdir_refresh(void) {
    char root_dir[] = "/tmp/kova-fswatch-dir-XXXXXX";
    CHECK(mkdtemp(root_dir) != NULL);

    char sibling[256], transient[256], late_dir[256], sib_file[256], late_file[256];
    join_path(sibling, sizeof(sibling), root_dir, "sibling");
    join_path(transient, sizeof(transient), root_dir, "transient_dir");
    join_path(late_dir, sizeof(late_dir), root_dir, "late_dir");
    join_path(sib_file, sizeof(sib_file), sibling, "a.txt");
    join_path(late_file, sizeof(late_file), late_dir, "b.txt");
    CHECK(mkdir(sibling, 0700) == 0);
    CHECK(mkdir(transient, 0700) == 0);

    reset_watch_fault(NULL, 0);
    atomic_store_explicit(&g_inotify_add_watch_calls, 0, memory_order_relaxed);
    intptr_t root = kova_pal_watch_open(root_dir, 64);
    CHECK(root > 0);
    size_t initial_calls = atomic_load_explicit(&g_inotify_add_watch_calls, memory_order_relaxed);
    CHECK(initial_calls == 3);

    write_file(sib_file, "hello");
    CHECK(watch_wait_event(root, 2000));

    /* Removing a watched subdirectory must NOT trigger a full-tree scan(r). */
    CHECK(rmdir(transient) == 0);
    CHECK(watch_wait_event(root, 2000));
    write_file(sib_file, "updated");
    CHECK(watch_wait_event(root, 2000));
    size_t after_rmdir_calls = atomic_load_explicit(&g_inotify_add_watch_calls, memory_order_relaxed);
    CHECK(after_rmdir_calls == initial_calls);

    /* Creating a new subdirectory must trigger refresh and watch the new subdir. */
    CHECK(mkdir(late_dir, 0700) == 0);
    CHECK(watch_wait_event(root, 2000));
    size_t after_mkdir_calls = atomic_load_explicit(&g_inotify_add_watch_calls, memory_order_relaxed);
    CHECK(after_mkdir_calls > after_rmdir_calls);

    write_file(late_file, "nested");
    CHECK(watch_wait_event(root, 2000));

    int wfd = kova_pal_watch_stop(root);
    if (wfd >= 0) CHECK(close(wfd) == 0);
    CHECK(unlink(late_file) == 0);
    CHECK(rmdir(late_dir) == 0);
    CHECK(unlink(sib_file) == 0);
    CHECK(rmdir(sibling) == 0);
    CHECK(rmdir(root_dir) == 0);
}
#endif

int main(void) {
#if !defined(_WIN32)
    test_socket_cloexec_and_spawn();
#endif
#if defined(__linux__)
    test_fswatch_add_dir_error_policy();
    test_fswatch_rmdir_no_rescan_and_mkdir_refresh();
#endif
    return EXIT_SUCCESS;
}
