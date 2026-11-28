#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#ifdef __APPLE__
#define INTERPOSE(result, name, args)                                       \
    static result test_##name args;                                         \
    __attribute__((used, section("__DATA,__interpose")))                    \
    static const struct { const void *replacement, *original; }            \
        interpose_##name = { (const void *)test_##name, (const void *)name }; \
    static result test_##name args
#define CALL_REAL(name, ...) name(__VA_ARGS__)
#else
#include <dlfcn.h>
#include <sys/vfs.h>
#define INTERPOSE(result, name, args) result name args
#define CALL_REAL(name, ...) \
    ((__typeof__(&name))dlsym(RTLD_NEXT, #name))(__VA_ARGS__)
#endif

__attribute__((constructor))
static void configure_sigchld(void)
{
    const char *mode = getenv("DWU041_SIGCHLD");
    if (!mode)
        return;

    struct sigaction action = {0};
    sigemptyset(&action.sa_mask);
    if (strcmp(mode, "default") == 0) {
        action.sa_handler = SIG_DFL;
    } else if (strcmp(mode, "ignore") == 0) {
        action.sa_handler = SIG_IGN;
    } else if (strcmp(mode, "no-cld-wait") == 0) {
        action.sa_handler = SIG_DFL;
        action.sa_flags = SA_NOCLDWAIT;
    } else {
        fprintf(stderr, "unknown DWU041_SIGCHLD mode: %s\n", mode);
        abort();
    }
    if (sigaction(SIGCHLD, &action, NULL) != 0) {
        perror("configure SIGCHLD");
        abort();
    }
}

INTERPOSE(int, mkdirat, (int parent, const char *path, mode_t mode))
{
    if (getenv("DWU041_STAGE_ENOSPC")) {
        errno = ENOSPC;
        return -1;
    }
    return CALL_REAL(mkdirat, parent, path, mode);
}

#ifdef __APPLE__
static int rollback_pipe[2] = {-1, -1};
static pid_t rollback_child;
static pid_t inherited_child;

INTERPOSE(pid_t, fork, (void))
{
    if (getenv("DWU041_HELPER_DIES")) {
        // Simulate a concurrent fork that inherits the parent's open descriptors.
        inherited_child = CALL_REAL(fork);
        if (inherited_child < 0) {
            perror("fork test descriptor holder");
            abort();
        }
        if (inherited_child == 0) {
            alarm(10);
            for (;;)
                pause();
        }
        // Fail the test if bind waits for the unrelated child to exit.
        alarm(5);
    }
    if (!getenv("DWU041_WAIT_DENIED"))
        return CALL_REAL(fork);

    if (pipe(rollback_pipe) != 0 || (rollback_child = CALL_REAL(fork)) < 0) {
        perror("create rollback test helper");
        abort();
    }
    close(rollback_pipe[rollback_child == 0 ? 1 : 0]);
    return rollback_child;
}

INTERPOSE(pid_t, waitpid, (pid_t child, int *status, int options))
{
    if (rollback_child > 0 && child == rollback_child) {
        errno = EPERM;
        return -1;
    }
    return CALL_REAL(waitpid, child, status, options);
}

INTERPOSE(int, unlinkat, (int directory, const char *path, int flags))
{
    int result = CALL_REAL(unlinkat, directory, path, flags);
    if (rollback_child > 0 && flags == 0 && strcmp(path, "s") == 0) {
        if (result != -1 || errno != ENOENT) {
            fputs("expected staged path to be absent on the first unlink\n", stderr);
            abort();
        }
        // Release the helper after unlink, and ensure it binds before rmdir.
        close(rollback_pipe[1]);
        while (CALL_REAL(waitpid, rollback_child, NULL, 0) < 0 && errno == EINTR) {}
        struct stat status;
        if (fstatat(directory, path, &status, AT_SYMLINK_NOFOLLOW) != 0 || !S_ISSOCK(status.st_mode)) {
            fputs("expected the helper to bind during rollback\n", stderr);
            abort();
        }
        rollback_child = 0;
        rollback_pipe[0] = rollback_pipe[1] = -1;
        errno = ENOENT;
    }
    return result;
}

INTERPOSE(int, unsetenv, (const char *name))
{
    if (strcmp(name, "DWU041_HELPER_DIES") == 0) {
        alarm(0);
        if (inherited_child <= 0 || kill(inherited_child, SIGKILL) != 0) {
            fprintf(stderr, "expected a live test descriptor holder\n");
            abort();
        }
        while (CALL_REAL(waitpid, inherited_child, NULL, 0) < 0 && errno == EINTR) {}
        inherited_child = 0;
    }
    return CALL_REAL(unsetenv, name);
}

INTERPOSE(int, pipe, (int descriptors[2]))
{
    if (getenv("DWU041_RENAME_FROM")) {
        fputs("staged bind created an inheritable pipe\n", stderr);
        abort();
    }
    return CALL_REAL(pipe, descriptors);
}
#else
static int verified_proc_fds = -1;

INTERPOSE(int, openat, (int directory, const char *path, int flags, ...))
{
    const char *mode = getenv("DWU041_PROCFS_MODE");
    if (mode && strcmp(mode, "missing") == 0 && strcmp(path, "/proc/thread-self/fd") == 0) {
        errno = ENOENT;
        return -1;
    }
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE) {
        va_list args;
        va_start(args, flags);
        mode_t permissions = va_arg(args, mode_t);
        va_end(args);
        return CALL_REAL(openat, directory, path, flags, permissions);
    }
    return CALL_REAL(openat, directory, path, flags);
}

INTERPOSE(int, fstatfs, (int fd, struct statfs *status))
{
    int result = CALL_REAL(fstatfs, fd, status);
    if (result == 0) {
        verified_proc_fds = fd;
        if (getenv("DWU041_BAD_PROCFS"))
            status->f_type = 0;
    }
    return result;
}

INTERPOSE(pid_t, fork, (void))
{
    fputs("Linux staged bind attempted to fork\n", stderr);
    abort();
}

INTERPOSE(pid_t, waitpid, (pid_t child, int *status, int options))
{
    (void)child;
    (void)status;
    (void)options;
    errno = EPERM;
    return -1;
}
#endif

INTERPOSE(int, bind, (int fd, const struct sockaddr *address, socklen_t length))
{
    const char *path = ((const struct sockaddr_un *)address)->sun_path;
    size_t path_offset = offsetof(struct sockaddr_un, sun_path);
#ifdef __APPLE__
    int staged = length == path_offset + sizeof("s") && memcmp(path, "s", sizeof("s")) == 0;
#else
    const char prefix[] = "/proc/thread-self/fd/";
    int staged = length >= path_offset + sizeof(prefix) &&
        length <= sizeof(struct sockaddr_un) && path[length - path_offset - 1] == '\0' &&
        memcmp(path, prefix, sizeof(prefix) - 1) == 0;
    if (address->sa_family == AF_UNIX && staged) {
        int proc_fds;
        if (getenv("DWU041_BAD_PROCFS") || sscanf(path + sizeof(prefix) - 1, "%d/", &proc_fds) != 1 ||
            proc_fds != verified_proc_fds || fcntl(proc_fds, F_GETFD) < 0) {
            fputs("expected the verified procfs fd to stay open through bind\n", stderr);
            abort();
        }
        const char *mode = getenv("DWU041_PROCFS_MODE");
        if (mode && strcmp(mode, "denied") == 0) {
            errno = EACCES;
            return -1;
        }
    }
    staged = staged || (length == path_offset + sizeof("s") && memcmp(path, "s", sizeof("s")) == 0);
#endif
    if (address->sa_family == AF_UNIX && staged && getenv("DWU041_STAGE_EACCES")) {
        errno = EACCES;
        return -1;
    }
#ifdef __APPLE__
    if (address->sa_family == AF_UNIX && staged && getenv("DWU041_HELPER_DIES")) {
        // Give the parent time to enter waitpid before the helper exits.
        usleep(100000);
        if (CALL_REAL(bind, fd, address, length) != 0) {
            perror("bind before aborting helper");
            abort();
        }
        _exit(1);
    }
    if (rollback_child == 0 && rollback_pipe[0] >= 0) {
        char unused;
        ssize_t result;
        do {
            result = read(rollback_pipe[0], &unused, 1);
        } while (result < 0 && errno == EINTR);
        if (result != 0 || CALL_REAL(bind, fd, address, length) != 0) {
            perror("bind during rollback");
            abort();
        }
        return 0;
    }
#endif
    const char *from = getenv("DWU041_RENAME_FROM");
    const char *to = getenv("DWU041_RENAME_TO");
    int move_parent = address->sa_family == AF_UNIX && from && to;
    int before_bind = getenv("DWU041_RENAME_BEFORE_BIND") != NULL;
    if (move_parent && before_bind && rename(from, to) != 0) {
        perror("rename Unix socket parent before bind");
        abort();
    }
    int result = CALL_REAL(bind, fd, address, length);
    if (move_parent && !before_bind && result == 0 && rename(from, to) != 0) {
        perror("rename Unix socket parent after bind");
        abort();
    }
    return result;
}
