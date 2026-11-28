#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/shim/host_shim.h"

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <windows.h>
#include <process.h>
#define TEST_GETPID _getpid
#else
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#if defined(__linux__)
#include <sys/wait.h>
#endif
#include <unistd.h>
#define TEST_GETPID getpid
#endif

static int failures;

static void check(int condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "FAIL: %s\n", message);
    ++failures;
}

static const char* find_overlay(const void* context, const char* path) {
    if (strcmp(path, "source.keel") == 0) return context;
    if (strcmp(path, "empty.keel") == 0) return "";
    return NULL;
}

static void test_overlay(void) {
    const char source[] = "fn main() {}";
    const keel_host_overlay_t view = {source, find_overlay};
    const int64_t handle = (int64_t)(uintptr_t)&view;
    check(keel_host_overlay_read(handle, "source.keel") == source, "overlay borrows the source text");
    check(keel_host_overlay_has(handle, "empty.keel") && *keel_host_overlay_read(handle, "empty.keel") == '\0',
          "overlay preserves an empty file");
    check(!keel_host_overlay_has(handle, "missing.keel") && *keel_host_overlay_read(handle, "missing.keel") == '\0',
          "overlay reports a missing file");
    check(!keel_host_overlay_has(0, "source.keel") && !keel_host_overlay_has(handle, NULL),
          "overlay accepts an absent view or path");
}

static void test_cli_io_profile(void) {
    uint64_t initial = 0, selected = 0, current = 0;
    check(*keel_host_cli_io_profile(&initial) == '\0', "CLI I/O profile starts unset");
    char profile[] = "network-low-io";
    check(keel_host_set_io_profile(profile) == 0, "known CLI I/O profile is accepted");
    profile[0] = '\0';
    check(strcmp(keel_host_cli_io_profile(&selected), "network-low-io") == 0 && selected != initial,
          "CLI I/O profile has stable storage and updates the generation");
    check(keel_host_set_io_profile("invalid") == 1, "unknown CLI I/O profile is rejected");
    check(strcmp(keel_host_cli_io_profile(&current), "network-low-io") == 0 && current == selected,
          "invalid CLI I/O profile leaves the selection intact");
}

static int64_t write_all(int64_t handle, const char* text) {
    size_t length = strlen(text);
    while (length) {
        int64_t written = keel_host_write(handle, text, length);
        if (written <= 0) return -1;
        text += written;
        length -= (size_t)written;
    }
    return 0;
}

static int child_mode(int argc, char** argv) {
    if (argc < 2) return 0;
    if (strcmp(argv[1], "--host-shim-redirect-child") == 0) {
        if (write_all(keel_host_stdout_fd(), "stdout\n") != 0 ||
            write_all(keel_host_stderr_fd(), "stderr\n") != 0) {
            return 23;
        }
        return 0;
    }
    if (strcmp(argv[1], "--host-shim-child") != 0) return 0;
    char cwd[1024];
    uint64_t cwd_length = 0;
    if (keel_host_getcwd(cwd, sizeof(cwd), &cwd_length) != 0) return 20;
    const char* environment = getenv("KEEL_HOST_SHIM_CHILD_ENV");
    if (!environment) environment = "";
    for (int i = 2; i < argc; ++i) {
        if (write_all(keel_host_stdout_fd(), "arg=") != 0 ||
            write_all(keel_host_stdout_fd(), argv[i]) != 0 ||
            write_all(keel_host_stdout_fd(), "\n") != 0) {
            return 21;
        }
    }
    if (write_all(keel_host_stdout_fd(), "cwd=") != 0 ||
        write_all(keel_host_stdout_fd(), cwd) != 0 ||
        write_all(keel_host_stdout_fd(), "\nenv=") != 0 ||
        write_all(keel_host_stdout_fd(), environment) != 0 ||
        write_all(keel_host_stdout_fd(), "\n") != 0) {
        return 22;
    }
    return 0;
}

static int64_t read_all(int64_t handle, char* buffer, uint64_t capacity) {
    uint64_t used = 0;
    while (used + 1 < capacity) {
        int64_t count = keel_host_read(handle, buffer + used, capacity - used - 1);
        if (count < 0) return -1;
        if (count == 0) break;
        used += (uint64_t)count;
    }
    buffer[used] = '\0';
    return (int64_t)used;
}

static int contains(const char* text, const char* needle) {
    return strstr(text, needle) != NULL;
}

static int set_test_env(const char* name, const char* value) {
#if defined(_WIN32)
    return _putenv_s(name, value);
#else
    return setenv(name, value, 1);
#endif
}

static void remove_path(const char* path) {
    if (path && *path) keel_host_unlink(path);
}

#if !defined(_WIN32)
#if defined(__linux__)
static void test_partial_pipe_write(void) {
    int64_t read_fd;
    int64_t write_fd;
    int created = keel_host_pipe(&read_fd, &write_fd) == 0;
    check(created, "partial pipe write test creates a pipe");
    if (!created) return;

    int capacity = fcntl((int)write_fd, F_GETPIPE_SZ);
    size_t length = capacity > 0 ? (size_t)capacity + 1 : 0;
    char* bytes = length ? calloc(length, 1) : NULL;
    check(bytes != NULL, "partial pipe write test allocates more than the pipe capacity");
    pid_t reader = bytes ? fork() : -1;
    if (reader == 0) {
        close((int)write_fd);
        char byte;
        ssize_t count = read((int)read_fd, &byte, 1);
        close((int)read_fd);
        _exit(count == 1 ? 0 : 1);
    }
    close((int)read_fd);
    check(reader > 0, "partial pipe write test starts a reader");
    if (reader > 0) {
        int64_t count = keel_host_write(write_fd, bytes, length);
        check(count > 0 && (uint64_t)count < length,
              "partial pipe write survives the reader closing and reports the bytes written");
        int status;
        pid_t waited;
        do {
            waited = waitpid(reader, &status, 0);
        } while (waited < 0 && errno == EINTR);
        check(waited == reader && WIFEXITED(status) && WEXITSTATUS(status) == 0,
              "partial pipe write reader reads a byte and exits");
    }
    close((int)write_fd);
    free(bytes);
}
#endif

static void test_broken_pipe_write(void) {
    struct sigaction action;
    struct sigaction previous_action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = SIG_DFL;
    sigemptyset(&action.sa_mask);
    check(sigaction(SIGPIPE, &action, &previous_action) == 0,
          "test enables the default SIGPIPE action");

    sigset_t sigpipe;
    sigset_t previous_mask;
    sigemptyset(&sigpipe);
    sigaddset(&sigpipe, SIGPIPE);
    check(pthread_sigmask(SIG_UNBLOCK, &sigpipe, &previous_mask) == 0,
          "test unblocks SIGPIPE");

    int64_t read_fd = -1;
    int64_t write_fd = -1;
    check(keel_host_pipe(&read_fd, &write_fd) == 0, "broken-pipe test creates a pipe");
    if (read_fd >= 0) check(keel_host_close(read_fd) == 0, "test closes the pipe reader");
    if (write_fd >= 0) {
        errno = 0;
        int64_t written = keel_host_write(write_fd, "broken", 6);
        check(written < 0, "write to a broken pipe reports an error");
        check(errno == EPIPE, "write to a broken pipe reports EPIPE");
        sigset_t pending;
        check(sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 0,
              "broken-pipe write does not leave SIGPIPE pending");
        int blocked = pthread_sigmask(SIG_BLOCK, &sigpipe, NULL) == 0;
        check(blocked, "test blocks SIGPIPE before making it pending");
        if (blocked) {
            check(raise(SIGPIPE) == 0, "test queues SIGPIPE before writing");
            check(keel_host_write(write_fd, "broken", 6) < 0, "blocked broken-pipe write fails");
            int still_pending = sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1;
            check(still_pending, "broken-pipe write preserves an already pending SIGPIPE");
            if (still_pending) {
                int signal;
                check(sigwait(&sigpipe, &signal) == 0 && signal == SIGPIPE,
                      "test consumes its pending SIGPIPE");
            }
            check(pthread_sigmask(SIG_UNBLOCK, &sigpipe, NULL) == 0, "test unblocks SIGPIPE again");
        }
        check(keel_host_close(write_fd) == 0, "test closes the pipe writer");
    }

#if defined(__linux__)
    test_partial_pipe_write();
#endif
    check(pthread_sigmask(SIG_SETMASK, &previous_mask, NULL) == 0,
          "test restores the signal mask");
    check(sigaction(SIGPIPE, &previous_action, NULL) == 0,
          "test restores the SIGPIPE action");
}

static void test_crossed_stdio_redirect(const char* executable) {
    int stdout_pipe[2] = {-1, -1};
    int stderr_pipe[2] = {-1, -1};
    int saved_stdout = dup(STDOUT_FILENO);
    int saved_stderr = dup(STDERR_FILENO);
    int created = saved_stdout >= 0 && saved_stderr >= 0 && pipe(stdout_pipe) == 0 &&
                  pipe(stderr_pipe) == 0;
    check(created, "crossed-stdio test creates its pipes");
    if (!created) {
        if (stdout_pipe[0] >= 0) close(stdout_pipe[0]);
        if (stdout_pipe[1] >= 0) close(stdout_pipe[1]);
        if (stderr_pipe[0] >= 0) close(stderr_pipe[0]);
        if (stderr_pipe[1] >= 0) close(stderr_pipe[1]);
        if (saved_stdout >= 0) close(saved_stdout);
        if (saved_stderr >= 0) close(saved_stderr);
        return;
    }

    fflush(NULL);
    int redirected = dup2(stdout_pipe[1], STDOUT_FILENO) == STDOUT_FILENO &&
                     dup2(stderr_pipe[1], STDERR_FILENO) == STDERR_FILENO;
    close(stdout_pipe[1]);
    close(stderr_pipe[1]);

    const char* args[] = {executable, "--host-shim-redirect-child", NULL};
    keel_host_spawn_opts_t options = {
        args, NULL, NULL, KEEL_HOST_INHERIT_FD, STDERR_FILENO, STDOUT_FILENO,
    };
    int64_t process = redirected ? keel_host_spawn(&options) : -1;

    check(dup2(saved_stdout, STDOUT_FILENO) == STDOUT_FILENO,
          "crossed-stdio test restores stdout");
    check(dup2(saved_stderr, STDERR_FILENO) == STDERR_FILENO,
          "crossed-stdio test restores stderr");
    close(saved_stdout);
    close(saved_stderr);

    check(redirected, "crossed-stdio test redirects both streams");
    check(process >= 0, "crossed-stdio spawn starts a child");
    char stdout_output[64] = {0};
    char stderr_output[64] = {0};
    int64_t stdout_length =
        process >= 0 ? read_all(stdout_pipe[0], stdout_output, sizeof(stdout_output)) : -1;
    int64_t stderr_length =
        process >= 0 ? read_all(stderr_pipe[0], stderr_output, sizeof(stderr_output)) : -1;
    close(stdout_pipe[0]);
    close(stderr_pipe[0]);
    int64_t exit_code = -1;
    check(process >= 0 && keel_host_wait(process, &exit_code) == 0,
          "crossed-stdio wait reaps the child");
    check(exit_code == 0, "crossed-stdio child exits successfully");
    check(stdout_length >= 0 && strcmp(stdout_output, "stderr\n") == 0,
          "stdout source survives a crossed stderr redirect");
    check(stderr_length >= 0 && strcmp(stderr_output, "stdout\n") == 0,
          "stderr source survives a crossed stdout redirect");
}

static void test_relative_path_from_cwd(const char* executable, const char* root) {
    char bin_dir[1200];
    char probe_path[1200];
    char shadow_path[1200];
    snprintf(bin_dir, sizeof(bin_dir), "%s/path-bin", root);
    snprintf(probe_path, sizeof(probe_path), "%s/path-bin/keel-host-shim-path-child", root);
    snprintf(shadow_path, sizeof(shadow_path), "%s/keel-host-shim-path-child", root);
    check(keel_host_mkdir_p(bin_dir) == 0, "PATH test creates a child-relative bin directory");
    int linked = symlink(executable, probe_path) == 0;
    check(linked, "PATH test links the child executable");
    if (!linked) {
        (void)keel_host_rmdir(bin_dir);
        return;
    }
    check(keel_host_mkdir_p(shadow_path) == 0, "PATH test creates a directory matching the name");

    int64_t pipe_read = -1;
    int64_t pipe_write = -1;
    check(keel_host_pipe(&pipe_read, &pipe_write) == 0, "PATH test creates an output pipe");
    const char* args[] = {
        "keel-host-shim-path-child", "--host-shim-child", "from-relative-path", NULL,
    };
    const char* environment[] = {"PATH=.:path-bin", NULL};
    keel_host_spawn_opts_t options = {
        args, environment, root, KEEL_HOST_INHERIT_FD, pipe_write, KEEL_HOST_INHERIT_FD,
    };
    int64_t process = pipe_write >= 0 ? keel_host_spawn(&options) : -1;
    check(process >= 0, "PATH test spawns a bare executable name");
    if (pipe_write >= 0) check(keel_host_close(pipe_write) == 0, "PATH test closes its writer");
    char output[4096] = {0};
    int64_t output_length =
        process >= 0 && pipe_read >= 0 ? read_all(pipe_read, output, sizeof(output)) : -1;
    if (pipe_read >= 0) check(keel_host_close(pipe_read) == 0, "PATH test closes its reader");
    int64_t exit_code = -1;
    check(process >= 0 && keel_host_wait(process, &exit_code) == 0, "PATH test reaps the child");
    check(exit_code == 0, "PATH test child exits successfully");
    check(output_length >= 0 && contains(output, "arg=from-relative-path\n"),
          "PATH test skips the directory and finds the executable from the requested cwd");

    check(keel_host_rmdir(shadow_path) == 0, "PATH test removes its shadow directory");
    check(keel_host_unlink(probe_path) == 0, "PATH test removes its executable link");
    check(keel_host_rmdir(bin_dir) == 0, "PATH test removes its bin directory");
}
#else
static void check_realpath_reopens(const char* path, int needs_prefix) {
    int64_t file = keel_host_open(path, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_CREATE |
                                            KEEL_HOST_OPEN_EXCLUSIVE,
                                  0);
    check(file >= 0, "realpath test creates a file using its extended path");
    if (file < 0) return;
    check(keel_host_write(file, "data", 4) == 4, "realpath test writes the file");
    check(keel_host_close(file) == 0, "realpath test closes the file");

    char resolved[1600];
    uint64_t length;
    int found = keel_host_realpath(path, resolved, sizeof(resolved), &length) == 0;
    check(found, "realpath resolves the extended path");
    if (found) {
        check(length == strlen(resolved), "extended realpath reports its length");
        if (needs_prefix) {
            check(strncmp(resolved, "\\\\?\\", 4) == 0, "long realpath preserves the prefix");
        }
        file = keel_host_open(resolved, KEEL_HOST_OPEN_READ, 0);
        check(file >= 0, "open accepts the result of realpath");
        if (file >= 0) {
            char data[8];
            check(read_all(file, data, sizeof(data)) == 4 && strcmp(data, "data") == 0,
                  "the reopened path refers to the original file");
            check(keel_host_close(file) == 0, "realpath test closes the reopened file");
        }
    }
    check(keel_host_unlink(path) == 0, "realpath test removes its file");
}

static int extend_test_path(const char* path, char* result, size_t capacity) {
    int unc = strncmp(path, "\\\\", 2) == 0;
    int length = snprintf(result, capacity, "%s%s",
                          unc ? "\\\\?\\UNC\\" : "\\\\?\\", unc ? path + 2 : path);
    if (length <= 0 || (size_t)length >= capacity) return 0;
    for (char* at = result; *at; ++at) {
        if (*at == '/') *at = '\\';
    }
    return 1;
}

static void test_extended_realpath(const char* root) {
    char extended_root[1100];
    int extended = extend_test_path(root, extended_root, sizeof(extended_root));
    check(extended, "realpath test constructs the extended path prefix");
    if (!extended) return;

    char exact_file[1120];
    snprintf(exact_file, sizeof(exact_file), "%s\\trailing-dot.", extended_root);
    check_realpath_reopens(exact_file, 0);

    char component[161];
    memset(component, 'x', sizeof(component) - 1);
    component[sizeof(component) - 1] = '\0';
    char outer[1280];
    char inner[1450];
    char long_file[1470];
    snprintf(outer, sizeof(outer), "%s\\%s", extended_root, component);
    snprintf(inner, sizeof(inner), "%s\\%s", outer, component);
    snprintf(long_file, sizeof(long_file), "%s\\long-file", inner);
    int created = keel_host_mkdir_p(inner) == 0;
    check(created, "realpath test creates directories beyond MAX_PATH");
    if (created) {
        check_realpath_reopens(long_file, 1);
        check(keel_host_rmdir(inner) == 0, "realpath test removes the inner directory");
    }
    check(keel_host_rmdir(outer) == 0, "realpath test removes the outer directory");
}

static void test_relative_application(const char* root) {
    char path[1200];
    snprintf(path, sizeof(path), "%s/sub/child program.exe", root);
    wchar_t source[1024];
    DWORD source_length = GetModuleFileNameW(NULL, source, sizeof(source) / sizeof(*source));
    wchar_t destination[1200];
    int copied = source_length > 0 && source_length < sizeof(source) / sizeof(*source) &&
                 MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, destination,
                                     sizeof(destination) / sizeof(*destination)) > 0 &&
                 CopyFileW(source, destination, TRUE);
    check(copied, "relative application test copies the executable into the child directory");
    if (!copied) return;

    const char* args[] = {".\\sub/child program.exe", "--host-shim-child", NULL};
    const char* relative_cwd = strrchr(root, '/') + 1;
    keel_host_spawn_opts_t options = {
        args, NULL, relative_cwd, KEEL_HOST_INHERIT_FD, KEEL_HOST_INHERIT_FD, KEEL_HOST_INHERIT_FD,
    };
    int64_t process = keel_host_spawn(&options);
    check(process >= 0, "spawn resolves an explicit relative application from the child cwd");
    int64_t exit_code = -1;
    check(process >= 0 && keel_host_wait(process, &exit_code) == 0 && exit_code == 0,
          "the relative application runs successfully");

    char extended_cwd[1100];
    int extended = extend_test_path(root, extended_cwd, sizeof(extended_cwd));
    check(extended, "relative application test constructs an extended child cwd");
    if (extended) {
        args[0] = ".\\sub\\nested\\..\\child program.exe";
        options.cwd = extended_cwd;
        process = keel_host_spawn(&options);
        check(process >= 0 && keel_host_wait(process, &exit_code) == 0 && exit_code == 0,
              "spawn resolves relative segments from an extended child cwd");
    }
    check(keel_host_unlink(path) == 0, "relative application test removes its executable copy");
}

static void test_directory_handle_release(const char* root) {
    DWORD before = 0;
    check(GetProcessHandleCount(GetCurrentProcess(), &before) != 0,
          "directory leak test counts process handles");
    int walked = 1;
    for (int iteration = 0; iteration < 64 && walked; ++iteration) {
        int64_t directory = keel_host_opendir(root);
        if (directory < 0) {
            walked = 0;
            break;
        }
        for (;;) {
            char name[256];
            uint64_t name_length = 0;
            int64_t next = keel_host_readdir_next(directory, name, sizeof(name), &name_length);
            if (next < 0) {
                walked = 0;
                break;
            }
            if (next == 0) break;
        }
        if (keel_host_closedir(directory) != 0) walked = 0;
    }
    check(walked, "directory leak test walks directories to EOF");
    DWORD after = 0;
    check(GetProcessHandleCount(GetCurrentProcess(), &after) != 0,
          "directory leak test recounts process handles");
    check(after <= before + 8, "closedir releases the search handle after EOF");
}

static void test_absent_inherited_stdin(const char* executable) {
    HANDLE previous_stdin = GetStdHandle(STD_INPUT_HANDLE);
    int64_t pipe_read = -1;
    int64_t pipe_write = -1;
    check(SetStdHandle(STD_INPUT_HANDLE, NULL) != 0,
          "absent-stdin test removes the parent standard handle");
    check(keel_host_pipe(&pipe_read, &pipe_write) == 0, "absent-stdin test creates a pipe");
    const char* args[] = {executable, "--host-shim-child", "stdin-absent", NULL};
    keel_host_spawn_opts_t options = {
        args, NULL, NULL, KEEL_HOST_INHERIT_FD, pipe_write, KEEL_HOST_INHERIT_FD,
    };
    int64_t process = pipe_write >= 0 ? keel_host_spawn(&options) : -1;
    check(SetStdHandle(STD_INPUT_HANDLE, previous_stdin) != 0,
          "absent-stdin test restores the parent standard handle");

    if (pipe_write >= 0) check(keel_host_close(pipe_write) == 0, "absent-stdin test closes its writer");
    char output[4096] = {0};
    int64_t output_length =
        process >= 0 && pipe_read >= 0 ? read_all(pipe_read, output, sizeof(output)) : -1;
    if (pipe_read >= 0) check(keel_host_close(pipe_read) == 0, "absent-stdin test closes its reader");
    int64_t exit_code = -1;
    check(process >= 0, "spawn preserves an absent inherited stdin");
    check(process >= 0 && keel_host_wait(process, &exit_code) == 0,
          "absent-stdin test reaps the child");
    check(exit_code == 0, "absent-stdin child exits successfully");
    check(output_length >= 0 && contains(output, "arg=stdin-absent\n"),
          "absent-stdin child still receives its stdout pipe");
}
#endif

int main(int argc, char** argv) {
    if (argc == 4 && strcmp(argv[1], "--host-shim-env-child") == 0) {
        const char* overridden = getenv("KEEL_HOST_SHIM_OVERRIDE");
        const char* inherited = getenv("KEEL_HOST_SHIM_INHERIT");
        char cwd[1024];
        uint64_t length;
        if (!overridden || strcmp(overridden, "child") != 0 || !inherited ||
            strcmp(inherited, "parent") != 0 || strcmp(argv[3], "spaced argument") != 0 ||
            keel_host_realpath(".", cwd, sizeof(cwd), &length) != 0 || strcmp(cwd, argv[2]) != 0) {
            return 1;
        }
        return 37;
    }
    if (argc >= 2 && (strcmp(argv[1], "--host-shim-child") == 0 ||
                      strcmp(argv[1], "--host-shim-redirect-child") == 0)) {
        return child_mode(argc, argv);
    }

    test_overlay();
    test_cli_io_profile();
    check(keel_host_os()[0] != '\0', "host OS is available");
    check(keel_host_arch()[0] != '\0', "host architecture is available");
#if defined(_WIN32)
    check(strcmp(keel_host_executable_suffix(), ".exe") == 0, "Windows executable suffix");
#else
    check(keel_host_executable_suffix()[0] == '\0', "Unix executable suffix");
#endif
    check(keel_host_set_pointer_width(32) == 64, "compiler starts with the native pointer width");
    check(keel_host_pointer_width() == 32, "compiler can select a 32-bit target");
    check(keel_host_set_pointer_width(64) == 32, "compiler can restore its pointer width");

    char initial_cwd[1024];
    uint64_t initial_length = 0;
    check(keel_host_getcwd(initial_cwd, sizeof(initial_cwd), &initial_length) == 0,
          "getcwd succeeds");
    check(initial_length == strlen(initial_cwd), "getcwd reports its length");
    char scratch_root[sizeof(initial_cwd)];
    check(keel_host_scratch_root(initial_cwd, scratch_root, sizeof(scratch_root)) == (int64_t)initial_length &&
              strcmp(scratch_root, initial_cwd) == 0, "scratch root preserves an absolute override");
    check(keel_host_scratch_root(initial_cwd, scratch_root, 1) == -1,
          "scratch root rejects an undersized buffer");

    char test_executable[1024];
    uint64_t test_executable_length = 0;
    check(keel_host_realpath(argv[0], test_executable, sizeof(test_executable),
                             &test_executable_length) == 0,
          "test resolves its own executable");

    char root[1024];
    int root_length = snprintf(root, sizeof(root), "%s/keel-host-shim-%ld-%llu", initial_cwd,
                               (long)TEST_GETPID(), (unsigned long long)keel_host_monotonic_ns());
    int root_fits = root_length > 0 && (size_t)root_length < sizeof(root);
    check(root_fits, "the test root path fits in its buffer");
    if (!root_fits) return 1;
    check(keel_host_mkdir_p(root) == 0, "mkdir_p creates a nested root");
    char nested[1200];
    snprintf(nested, sizeof(nested), "%s/sub/nested", root);
    check(keel_host_mkdir_p(nested) == 0, "mkdir_p creates nested directories");

    check(set_test_env("KEEL_HOST_SHIM_OVERRIDE", "parent") == 0 &&
          set_test_env("KEEL_HOST_SHIM_INHERIT", "parent") == 0, "set up inherited environment");
    char canonical_root[1024];
    uint64_t canonical_length;
    if (keel_host_realpath(root, canonical_root, sizeof(canonical_root), &canonical_length) == 0) {
        const char* const child_argv[] = {test_executable, "--host-shim-env-child", canonical_root,
                                          "spaced argument", NULL};
        const char* const overrides[] = {"KEEL_HOST_SHIM_OVERRIDE=child", NULL};
        check(kovar_process_run(child_argv, overrides, canonical_root) == 37,
              "run passes arguments, working directory and merged environment");
        const char* parent = getenv("KEEL_HOST_SHIM_OVERRIDE");
        check(parent && strcmp(parent, "parent") == 0, "environment overrides are local to the child");
    } else {
        check(0, "resolve process test root");
    }

    char file[1200];
    char renamed[1200];
    char link_path[1200];
    char append_path[1200];
    snprintf(file, sizeof(file), "%s/file.txt", root);
    snprintf(renamed, sizeof(renamed), "%s/renamed.txt", root);
    snprintf(link_path, sizeof(link_path), "%s/link.txt", root);
    snprintf(append_path, sizeof(append_path), "%s/append.txt", root);

    int64_t handle = keel_host_open(file, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_CREATE |
                                              KEEL_HOST_OPEN_TRUNCATE,
                                    0644);
    check(handle >= 0, "open creates a file");
    char open_path[4096];
    char absolute_path[4096];
    uint64_t open_path_length = 0;
    uint64_t absolute_path_length = 0;
    check(handle >= 0 && keel_host_file_path(handle, open_path, sizeof(open_path), &open_path_length) == 0 &&
          keel_host_realpath(file, absolute_path, sizeof(absolute_path), &absolute_path_length) == 0 &&
          open_path_length == absolute_path_length && strcmp(open_path, absolute_path) == 0,
          "file path resolves an open write handle");
    check(handle >= 0 && keel_host_write(handle, "hello", 5) == 5, "write transfers all bytes");
    check(handle >= 0 && keel_host_close(handle) == 0, "close succeeds");

    keel_host_stat_t status;
    check(keel_host_stat(file, &status) == 0, "stat reads a file");
    check(status.size == 5, "stat reports file size");
    check(status.is_file == 1 && status.is_dir == 0 && status.is_symlink == 0,
          "stat classifies a regular file");
    check(status.mtime_ns > 0 && status.ctime_ns > 0, "stat reports timestamps");
    check(keel_host_rename(file, renamed) == 0, "rename replaces the file name");
    check(keel_host_open(file, KEEL_HOST_OPEN_READ, 0) < 0, "missing open fails");
    char error[256];
    keel_host_last_error(error, sizeof(error));
    check(error[0] != '\0', "last_error reports a failed operation");

    handle = keel_host_open(renamed, KEEL_HOST_OPEN_READ, 0);
    check(handle >= 0, "open reads the renamed file");
    char chunk[3] = {0};
    check(handle >= 0 && keel_host_read(handle, chunk, 2) == 2, "read returns a partial buffer");
    check(strcmp(chunk, "he") == 0, "read preserves file contents");
    char rest[16] = {0};
    check(handle >= 0 && keel_host_read(handle, rest, sizeof(rest)) == 3, "read returns the rest");
    check(strcmp(rest, "llo") == 0, "read reaches the end of the content");
    check(handle >= 0 && keel_host_read(handle, rest, sizeof(rest)) == 0, "read reports EOF");
    check(handle >= 0 && keel_host_close(handle) == 0, "read handle closes");

    check(keel_host_copy_file(renamed, file) == 0, "copy creates the destination");
    check(keel_host_copy_file(renamed, file) < 0, "copy preserves an existing destination");
    handle = keel_host_open(file, KEEL_HOST_OPEN_READ, 0);
    char copied[16] = {0};
    check(handle >= 0 && read_all(handle, copied, sizeof(copied)) == 5 && strcmp(copied, "hello") == 0,
          "copy preserves the source bytes");
    if (handle >= 0) check(keel_host_close(handle) == 0, "close the copied file");
    check(keel_host_unlink(file) == 0, "remove the copied file");

    handle = keel_host_open(append_path, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_CREATE |
                                             KEEL_HOST_OPEN_TRUNCATE,
                            0644);
    check(handle >= 0 && keel_host_write(handle, "first", 5) == 5, "append test creates a file");
    check(handle >= 0 && keel_host_close(handle) == 0, "append test closes its first handle");
    handle = keel_host_open(append_path, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_APPEND, 0);
    check(handle >= 0 && keel_host_write(handle, " second", 7) == 7, "append writes at EOF");
    check(handle >= 0 && keel_host_close(handle) == 0, "append test closes its append handle");
    handle = keel_host_open(append_path, KEEL_HOST_OPEN_READ, 0);
    char append_contents[64] = {0};
    check(handle >= 0 && read_all(handle, append_contents, sizeof(append_contents)) == 12,
          "append test reads the appended file");
    check(strcmp(append_contents, "first second") == 0, "append preserves the existing content");
    check(handle >= 0 && keel_host_close(handle) == 0, "append test closes its read handle");
    handle = keel_host_open(append_path, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_APPEND |
                                             KEEL_HOST_OPEN_TRUNCATE,
                            0);
    check(handle >= 0, "append and truncate can be combined");
    check(handle >= 0 && keel_host_write(handle, "reset", 5) == 5,
          "append and truncate writes to the empty file");
    check(handle >= 0 && keel_host_close(handle) == 0,
          "append and truncate closes its handle");
    handle = keel_host_open(append_path, KEEL_HOST_OPEN_READ, 0);
    memset(append_contents, 0, sizeof(append_contents));
    check(handle >= 0 && read_all(handle, append_contents, sizeof(append_contents)) == 5,
          "append and truncate reads back the replacement");
    check(strcmp(append_contents, "reset") == 0, "append and truncate discards old content");
    check(handle >= 0 && keel_host_close(handle) == 0,
          "append and truncate closes its read handle");

    handle = keel_host_open(append_path, KEEL_HOST_OPEN_READ | KEEL_HOST_OPEN_WRITE |
                                             KEEL_HOST_OPEN_APPEND | KEEL_HOST_OPEN_TRUNCATE,
                            0);
    check(handle >= 0 && keel_host_read(handle, append_contents, sizeof(append_contents)) == 0,
          "read-write append and truncate starts with an empty file");
    check(keel_host_stat(append_path, &status) == 0 && status.size == 0,
          "read-write append and truncate clears the existing file");
    check(handle >= 0 && keel_host_write(handle, "new", 3) == 3,
          "read-write append and truncate keeps an appendable handle");
    check(handle >= 0 && keel_host_close(handle) == 0,
          "read-write append and truncate closes its handle");

    int64_t directory = keel_host_opendir(root);
    check(directory >= 0, "opendir opens the root");
    int saw_file = 0;
    int saw_directory = 0;
    for (int i = 0; i < 16; ++i) {
        char name[256];
        uint64_t name_length = 0;
        int64_t next = keel_host_readdir_next(directory, name, sizeof(name), &name_length);
        if (next == 0) break;
        check(next == 1, "readdir returns entries");
        if (next != 1) break;
        check(name_length == strlen(name), "readdir reports the name length");
        if (strcmp(name, "renamed.txt") == 0) saw_file = 1;
        if (strcmp(name, "sub") == 0) saw_directory = 1;
    }
    check(directory >= 0 && keel_host_closedir(directory) == 0, "closedir succeeds");
    check(saw_file && saw_directory, "directory walk finds files and directories");
#if defined(_WIN32)
    test_directory_handle_release(root);
#endif

    char resolved[1024];
    uint64_t resolved_length = 0;
    check(keel_host_realpath(root, resolved, sizeof(resolved), &resolved_length) == 0,
          "realpath resolves the root");
    check(resolved_length == strlen(resolved), "realpath reports its length");
#if defined(_WIN32)
    test_extended_realpath(root);
#endif

    check(set_test_env("KEEL_HOST_SHIM_TEST", "present") == 0, "test environment is writable");
    char value[64];
    uint64_t value_length = 0;
    check(keel_host_getenv("KEEL_HOST_SHIM_TEST", value, sizeof(value), &value_length) == 1,
          "getenv finds a value");
    check(strcmp(value, "present") == 0 && value_length == 7, "getenv copies the value");
    check(keel_host_getenv("KEEL_HOST_SHIM_MISSING", value, sizeof(value), &value_length) == 0,
          "getenv reports a missing variable");
    check(value_length == 0, "missing getenv has zero length");
    check(keel_host_getenv("KEEL_HOST_SHIM_TEST", value, 2, &value_length) < 0,
          "short getenv buffer fails");

    int64_t pipe_read = -1;
    int64_t pipe_write = -1;
    check(keel_host_pipe(&pipe_read, &pipe_write) == 0, "pipe creates both ends");
    check(pipe_read >= 0 && pipe_write >= 0, "pipe handles are live");
#if !defined(_WIN32)
    check(pipe_read >= 0 && (fcntl((int)pipe_read, F_GETFD) & FD_CLOEXEC) != 0,
          "pipe read end is close-on-exec");
    check(pipe_write >= 0 && (fcntl((int)pipe_write, F_GETFD) & FD_CLOEXEC) != 0,
          "pipe write end is close-on-exec");
#endif
    check(pipe_write >= 0 && keel_host_write(pipe_write, "pipe", 4) == 4, "pipe write succeeds");
    char pipe_bytes[8] = {0};
    check(pipe_read >= 0 && keel_host_read(pipe_read, pipe_bytes, sizeof(pipe_bytes)) == 4,
          "pipe read succeeds");
    check(strcmp(pipe_bytes, "pipe") == 0, "pipe preserves bytes");
    check(pipe_read >= 0 && keel_host_close(pipe_read) == 0, "pipe read end closes");
    check(pipe_write >= 0 && keel_host_close(pipe_write) == 0, "pipe write end closes");

#if !defined(_WIN32)
    test_broken_pipe_write();
#endif

    pipe_read = pipe_write = -1;
    check(keel_host_pipe(&pipe_read, &pipe_write) == 0, "spawn pipe is created");
    const char* child_args[] = {
        test_executable,
        "--host-shim-child",
        "alpha beta",
        "",
        "quote\"slash\\",
        "one\\\"quote",
        "two\\\\\"quote",
        "tail\\\\",
        NULL,
    };
    const char* child_env[] = {"KEEL_HOST_SHIM_CHILD_ENV=child value", NULL};
    keel_host_spawn_opts_t options = {
        child_args, child_env, root, KEEL_HOST_INHERIT_FD, pipe_write, KEEL_HOST_INHERIT_FD,
    };
    int64_t process = keel_host_spawn(&options);
    check(process >= 0, "spawn starts a child");
    if (pipe_write >= 0) check(keel_host_close(pipe_write) == 0, "parent closes the pipe writer");
    char output[4096] = {0};
    int64_t output_length = process >= 0 ? read_all(pipe_read, output, sizeof(output)) : -1;
    check(output_length >= 0, "parent reads child output");
    if (pipe_read >= 0) check(keel_host_close(pipe_read) == 0, "parent closes the pipe reader");
    int64_t exit_code = -1;
    check(process >= 0 && keel_host_wait(process, &exit_code) == 0, "wait reaps the child");
    check(exit_code == 0, "child exits successfully");
    check(contains(output, "arg=alpha beta\n"), "spawn preserves an argument with spaces");
    check(contains(output, "arg=\n"), "spawn preserves an empty argument");
    check(contains(output, "arg=quote\"slash\\\n"), "spawn preserves quotes and backslashes");
    check(contains(output, "arg=one\\\"quote\n"),
          "spawn preserves one backslash before an embedded quote");
    check(contains(output, "arg=two\\\\\"quote\n"),
          "spawn preserves multiple backslashes before an embedded quote");
    check(contains(output, "arg=tail\\\\\n"), "spawn preserves trailing backslashes");
    check(contains(output, "env=child value\n"), "spawn forwards an explicit environment");
    char cwd_line[1200];
    snprintf(cwd_line, sizeof(cwd_line), "cwd=%s\n", resolved);
    check(contains(output, cwd_line), "spawn applies the requested working directory");

#if !defined(_WIN32)
    test_crossed_stdio_redirect(test_executable);
    test_relative_path_from_cwd(test_executable, resolved);
#else
    test_relative_application(root);
    test_absent_inherited_stdin(test_executable);
#endif

    check(keel_host_isatty(keel_host_stdin_fd()) >= 0, "isatty accepts stdin");
    check(keel_host_isatty(keel_host_stdout_fd()) >= 0, "isatty accepts stdout");
    check(keel_host_isatty(keel_host_stderr_fd()) >= 0, "isatty accepts stderr");
    check(keel_host_isatty(-2) < 0, "isatty rejects an invalid handle");

#if !defined(_WIN32)
    if (symlink("renamed.txt", link_path) == 0) {
        keel_host_stat_t link_status;
        check(keel_host_stat(link_path, &link_status) == 0, "stat reads a symbolic link");
        check(link_status.is_symlink == 1 && link_status.is_file == 0,
              "stat does not follow a symbolic link");
        check(keel_host_copy_file(link_path, file) == 0, "copy accepts a symbolic link");
        char target[32];
        const ssize_t target_size = readlink(file, target, sizeof(target));
        check(target_size == 11 && memcmp(target, "renamed.txt", 11) == 0,
              "copy preserves the relative link target");
        check(keel_host_unlink(file) == 0, "remove the copied link");
    }
#endif

    remove_path(link_path);
    remove_path(append_path);
    remove_path(renamed);
    check(keel_host_unlink(renamed) < 0, "unlink reports a missing file");
    check(keel_host_rmdir(nested) == 0, "rmdir removes the nested directory");
    snprintf(nested, sizeof(nested), "%s/sub", root);
    check(keel_host_rmdir(nested) == 0, "rmdir removes the parent directory");
    check(keel_host_rmdir(root) == 0, "rmdir removes the test root");
    return failures ? 1 : 0;
}
