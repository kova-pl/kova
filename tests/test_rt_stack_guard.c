#define _GNU_SOURCE
#include "keel/runtime/rt_coro.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <sys/ucontext.h>
#else
#include <ucontext.h>
#endif
#if defined(__linux__)
#include <sys/ptrace.h>
#endif

static void require(bool ok, const char* message) {
    if (ok) return;
    fprintf(stderr, "%s\n", message);
    exit(1);
}

static void run_legacy(keel_coro_fn_t fn, void* arg) {
    keel_task_mgr_t mgr;
    keel_task_mgr_init(&mgr, KEEL_CONC_LOCAL, 1);
    require(keel_task_mgr_spawn(&mgr, fn, arg) == KEEL_SPAWN_OK, "could not spawn legacy coroutine");
    keel_task_mgr_run_all(&mgr);
}

static void normal_task(void* arg) {
    int* turns = arg;
    ++*turns;
    keel_coro_yield();
    ++*turns;
}

static void run_normal(void) {
    int turns = 0;
    run_legacy(normal_task, &turns);
    require(turns == 2, "coroutine did not finish after yielding");
}

__attribute__((noinline))
static unsigned grow_stack(unsigned depth) {
    /* The runtime's software frame check is absent in this C callback.
     * Touch every frame and keep it live across the recursive call. */
    volatile unsigned char frame[1024];
    size_t slot = depth % sizeof(frame);
    frame[slot] = (unsigned char)depth;
    unsigned next = 0;
    if (depth < 4 * KEEL_CORO_STACK_SIZE / sizeof(frame)) next = grow_stack(depth + 1);
    return next + frame[slot];
}

static void overflow_task(void* arg) {
    (void)arg;
    (void)grow_stack(0);
    _Exit(2);
}

static void run_legacy_overflow(void) {
    run_legacy(overflow_task, NULL);
}

static void run_overflow_with_closed_stderr(void) {
    struct sigaction action = {.sa_handler = SIG_DFL};
    sigset_t pipe_signal;
    sigemptyset(&action.sa_mask);
    sigemptyset(&pipe_signal);
    sigaddset(&pipe_signal, SIGPIPE);
    require(sigaction(SIGPIPE, &action, NULL) == 0 && sigprocmask(SIG_UNBLOCK, &pipe_signal, NULL) == 0,
            "could not restore default SIGPIPE behavior");
    run_legacy_overflow();
}

static void run_overflow_with_full_stderr(void) {
    int flags = fcntl(STDERR_FILENO, F_GETFL);
    require(flags >= 0 && fcntl(STDERR_FILENO, F_SETFL, flags | O_NONBLOCK) == 0,
            "could not make stderr nonblocking to fill pipe");
    char filler[4096] = {0};
    /* Fill any space left by the last failed chunk write. */
    for (size_t bytes = sizeof(filler); ; bytes = 1) {
        while (write(STDERR_FILENO, filler, bytes) > 0) {}
        require(errno == EAGAIN || errno == EWOULDBLOCK, "could not fill stderr pipe");
        if (bytes == 1) break;
    }
    require(fcntl(STDERR_FILENO, F_SETFL, flags & ~O_NONBLOCK) == 0,
            "could not make the full stderr pipe blocking");
    alarm(3);
    run_legacy_overflow();
}

static void overflow_in_key_destructor(void* arg) {
    (void)arg;
    run_legacy_overflow();
}

static void* register_destructor_after_drain(void* arg) {
    run_normal();
    /* glibc and Darwin visit the runtime key before this later key. */
    pthread_key_t key;
    require(pthread_key_create(&key, overflow_in_key_destructor) == 0 &&
            pthread_setspecific(key, arg) == 0, "could not register test destructor");
    return NULL;
}

static void run_destructor_overflow(void) {
    pthread_t thread;
    require(pthread_create(&thread, NULL, register_destructor_after_drain, &thread) == 0 &&
            pthread_join(thread, NULL) == 0, "could not run destructor on carrier thread");
}

static void overflow_after_nested_drain(void* arg) {
    run_normal();
    overflow_task(arg);
}

static void run_worker_overflow(void) {
    keel_ws_sched_t* sched = keel_ws_sched_create(1, 1);
    require(sched && keel_ws_sched_spawn(sched, overflow_after_nested_drain, NULL) == KEEL_SPAWN_OK,
            "could not spawn worker coroutine");
    keel_ws_sched_destroy(sched);
}

static void raise_segv(void* arg) {
    (void)arg;
    require(raise(SIGSEGV) == 0, "raise failed");
}

static void set_default_segv(void) {
    struct sigaction action = {.sa_handler = SIG_DFL};
    sigemptyset(&action.sa_mask);
    require(sigaction(SIGSEGV, &action, NULL) == 0, "could not set default SIGSEGV action");
}

static void run_default_signal(void) {
    set_default_segv();
    run_legacy(raise_segv, NULL);
}

static void ignore_segv(void) {
    struct sigaction action = {.sa_handler = SIG_IGN};
    sigemptyset(&action.sa_mask);
    require(sigaction(SIGSEGV, &action, NULL) == 0, "could not ignore SIGSEGV");
}

static void run_ignored_signal(void) {
    ignore_segv();
    run_legacy(raise_segv, NULL);
}

static bool handler_on_altstack(void) {
    stack_t stack;
    if (sigaltstack(NULL, &stack) != 0) _Exit(74);
    bool onstack = (stack.ss_flags & SS_ONSTACK) != 0;
    if (onstack != ((uintptr_t)&stack - (uintptr_t)stack.ss_sp < stack.ss_size)) _Exit(74);
    return onstack;
}

static void prior_handler(int sig, siginfo_t* info, void* context) {
    if (!info || info->si_signo != sig || !context) _Exit(74);
    _Exit(handler_on_altstack() ? 75 : 73);
}

static void* touch_guard_on_native_stack(void* arg) {
    *(volatile unsigned char*)arg = 1;
    return NULL;
}

static void fault_on_native_stack(void* arg) {
    (void)arg;
    uintptr_t limit = keel_coro_current_stack_limit();
    require(limit > KEEL_CORO_GUARD_SIZE, "coroutine stack limit is missing");
    void* guard = (void*)(limit - KEEL_CORO_GUARD_SIZE - 1);
    keel_systemstack_call(touch_guard_on_native_stack, guard);
}

static void install_prior_handler(int flags) {
    struct sigaction action = {.sa_sigaction = prior_handler, .sa_flags = SA_SIGINFO | flags};
    sigemptyset(&action.sa_mask);
    require(sigaction(SIGSEGV, &action, NULL) == 0 && sigaction(SIGBUS, &action, NULL) == 0,
            "could not install prior handlers");
}

static void run_prior_handler(void) {
    install_prior_handler(0);
    run_legacy(fault_on_native_stack, NULL);
}

static void run_prior_altstack_handler(void) {
    install_prior_handler(SA_ONSTACK);
    run_legacy(fault_on_native_stack, NULL);
}

static volatile sig_atomic_t nested_deliveries;

static void nested_altstack_handler(int sig) {
    if (sig != SIGUSR1 || !handler_on_altstack()) _Exit(74);
    ++nested_deliveries;
}

static void returning_prior_handler(int sig, siginfo_t* info, void* context) {
    ucontext_t* interrupted = context;
    int blocked = sigismember(&interrupted->uc_sigmask, SIGUSR2);
    if (sig != SIGSEGV || handler_on_altstack() || raise(SIGUSR1) != 0 || handler_on_altstack() ||
        info->si_signo != sig || sigismember(&interrupted->uc_sigmask, SIGUSR2) != blocked) _Exit(74);
    if (blocked) sigdelset(&interrupted->uc_sigmask, SIGUSR2);
    else sigaddset(&interrupted->uc_sigmask, SIGUSR2);
}

static void check_returning_handler(void* arg) {
    (void)arg;
    stack_t before, after;
    sigset_t mask;
    require(sigaltstack(NULL, &before) == 0 && !(before.ss_flags & SS_DISABLE), "missing carrier altstack");
    require(sigprocmask(SIG_SETMASK, NULL, &mask) == 0, "could not read signal mask");
    int blocked = sigismember(&mask, SIGUSR2);
    raise_segv(NULL);
    require(sigprocmask(SIG_SETMASK, NULL, &mask) == 0 && sigismember(&mask, SIGUSR2) == !blocked,
            "signal return did not apply the prior handler's edited context");
    raise_segv(NULL);
    require(nested_deliveries == 2 && sigaltstack(NULL, &after) == 0 && before.ss_sp == after.ss_sp &&
            before.ss_size == after.ss_size && before.ss_flags == after.ss_flags,
            "returning signal handler did not preserve altstack");
}

static void run_returning_handler(void) {
    struct sigaction prior = {.sa_sigaction = returning_prior_handler, .sa_flags = SA_SIGINFO};
    struct sigaction nested = {.sa_handler = nested_altstack_handler, .sa_flags = SA_ONSTACK};
    sigemptyset(&prior.sa_mask);
    sigemptyset(&nested.sa_mask);
    require(sigaction(SIGSEGV, &prior, NULL) == 0 && sigaction(SIGUSR1, &nested, NULL) == 0,
            "could not install returning handlers");
    run_legacy(check_returning_handler, NULL);
}

static sigjmp_buf resume_after_signal;

static void jumping_prior_handler(int sig) {
    if (sig != SIGSEGV || handler_on_altstack()) _Exit(74);
    siglongjmp(resume_after_signal, 1);
}

static void check_jumping_handler(void* arg) {
    (void)arg;
    stack_t before, after;
    require(sigaltstack(NULL, &before) == 0 && !(before.ss_flags & SS_DISABLE), "missing carrier altstack");
    if (sigsetjmp(resume_after_signal, 1) == 0) {
        raise_segv(NULL);
        _Exit(74);
    }
    require(sigaltstack(NULL, &after) == 0 && before.ss_sp == after.ss_sp &&
            before.ss_size == after.ss_size && before.ss_flags == after.ss_flags,
            "siglongjmp from signal handler changed altstack");
}

static void run_jumping_handler(void) {
    struct sigaction prior = {.sa_handler = jumping_prior_handler};
    sigemptyset(&prior.sa_mask);
    require(sigaction(SIGSEGV, &prior, NULL) == 0, "could not install jumping handler");
    run_legacy(check_jumping_handler, NULL);
}

static int wait_child(pid_t child) {
    int status;
    pid_t waited;
    do {
        waited = waitpid(child, &status, 0);
    } while (waited < 0 && errno == EINTR);
    require(waited == child, "could not collect test child status");
    return status;
}

enum stderr_check { EMPTY_STDERR, OVERFLOW_DIAGNOSTIC, CLOSED_STDERR_PIPE, FULL_STDERR_PIPE };

static void check_child(const char* name, void (*body)(void), int code, int sig, enum stderr_check check) {
    int output[2];
    require(pipe(output) == 0, "could not create stderr pipe");
    if (check == CLOSED_STDERR_PIPE) close(output[0]);
    pid_t child = fork();
    require(child >= 0, "could not fork test child");
    if (child == 0) {
        struct rlimit no_core = {0, 0};
        if ((check != CLOSED_STDERR_PIPE && close(output[0]) != 0) ||
            dup2(output[1], STDERR_FILENO) < 0 || close(output[1]) != 0 ||
            setrlimit(RLIMIT_CORE, &no_core) != 0 || unsetenv("KEEL_STACK_SLAB") != 0 ||
            unsetenv("KEEL_CORO_SLAB_STACKS") != 0) _Exit(3);
        body();
        _Exit(0);
    }

    close(output[1]);
    char stderr_text[512];
    size_t used = 0;
    bool capture_stderr = check == EMPTY_STDERR || check == OVERFLOW_DIAGNOSTIC;
    while (capture_stderr && used < sizeof(stderr_text) - 1) {
        ssize_t bytes = read(output[0], stderr_text + used, sizeof(stderr_text) - 1 - used);
        if (bytes < 0 && errno == EINTR) continue;
        require(bytes >= 0, "could not read child stderr");
        if (!bytes) break;
        used += (size_t)bytes;
    }
    if (capture_stderr) close(output[0]);
    stderr_text[used] = '\0';

    int status = wait_child(child);
    if (check == FULL_STDERR_PIPE) close(output[0]);
    bool expected_status = sig ? WIFSIGNALED(status) && WTERMSIG(status) == sig
                               : WIFEXITED(status) && WEXITSTATUS(status) == code;
    const char* message = check == OVERFLOW_DIAGNOSTIC ? "keel: E9010: coroutine stack overflow\n" : "";
    if (!expected_status || strcmp(stderr_text, message) != 0) {
        fprintf(stderr, "%s returned wait status %d and stderr [%s]\n", name, status, stderr_text);
        exit(1);
    }
}

#if defined(__linux__)
static void touch_unrelated_page(void* page) {
    *(volatile unsigned char*)page = 1;
}

static void run_ignored_hardware_fault(void) {
    long bytes = sysconf(_SC_PAGESIZE);
    require(bytes > 0, "could not get page size");
    void* page = mmap(NULL, (size_t)bytes, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    require(page != MAP_FAILED, "could not map unrelated fault page");
    ignore_segv();
    alarm(3);
    run_legacy(touch_unrelated_page, page);
}

static void check_default_fault_siginfo(void) {
    size_t bytes = (size_t)sysconf(_SC_PAGESIZE);
    void* page = mmap(NULL, bytes, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    require(page != MAP_FAILED, "could not map unrelated fault page");
    pid_t child = fork();
    require(child >= 0, "could not fork hardware fault child");
    if (child == 0) {
        struct rlimit no_core = {0, 0};
        if (setrlimit(RLIMIT_CORE, &no_core) != 0 || ptrace(PTRACE_TRACEME, 0, NULL, NULL) != 0) _Exit(3);
        set_default_segv();
        run_legacy(touch_unrelated_page, page);
        _Exit(2);
    }

    /* Observe the initial fault and then the fatal delivery after the wrapper returns. */
    for (int delivery = 0; delivery < 2; ++delivery) {
        int status = wait_child(child);
        require(WIFSTOPPED(status) && WSTOPSIG(status) == SIGSEGV, "missing hardware SIGSEGV delivery");
        siginfo_t info;
        require(ptrace(PTRACE_GETSIGINFO, child, NULL, &info) == 0, "could not read hardware siginfo");
        require(info.si_code == SEGV_ACCERR && info.si_addr == page, "SIGSEGV lost its fault code or address");
        require(ptrace(PTRACE_CONT, child, NULL, (void*)(uintptr_t)SIGSEGV) == 0, "could not deliver SIGSEGV");
    }
    int status = wait_child(child);
    require(WIFSIGNALED(status) && WTERMSIG(status) == SIGSEGV, "hardware SIGSEGV did not terminate child");
    require(munmap(page, bytes) == 0, "could not unmap unrelated fault page");
}
#endif

int main(void) {
    check_child("normal coroutine", run_normal, 0, 0, EMPTY_STDERR);
    check_child("legacy coroutine overflow", run_legacy_overflow, 134, 0, OVERFLOW_DIAGNOSTIC);
    check_child("overflow with closed stderr pipe", run_overflow_with_closed_stderr, 134, 0, CLOSED_STDERR_PIPE);
    check_child("overflow with full stderr pipe", run_overflow_with_full_stderr, 134, 0, FULL_STDERR_PIPE);
    check_child("coroutine overflow in pthread destructor", run_destructor_overflow, 134, 0, OVERFLOW_DIAGNOSTIC);
    check_child("worker coroutine overflow", run_worker_overflow, 134, 0, OVERFLOW_DIAGNOSTIC);
    check_child("raised SIGSEGV", run_default_signal, 0, SIGSEGV, EMPTY_STDERR);
    check_child("ignored SIGSEGV", run_ignored_signal, 0, 0, EMPTY_STDERR);
    check_child("native stack guard access", run_prior_handler, 73, 0, EMPTY_STDERR);
    check_child("native stack guard access with SA_ONSTACK", run_prior_altstack_handler, 75, 0, EMPTY_STDERR);
    check_child("returning handler with nested SA_ONSTACK signal", run_returning_handler, 0, 0, EMPTY_STDERR);
    check_child("handler exiting by siglongjmp", run_jumping_handler, 0, 0, EMPTY_STDERR);
#if defined(__linux__)
    check_child("hardware fault after ignoring SIGSEGV", run_ignored_hardware_fault, 0, SIGSEGV, EMPTY_STDERR);
    check_default_fault_siginfo();
#endif
    return 0;
}
