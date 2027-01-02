#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#include "kpgo_internal.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <direct.h>
#include <windows.h>
#define chdir _chdir
typedef HANDLE worker_thread;
#define WORKER_RESULT DWORD WINAPI
static void spawn(worker_thread *thread, LPTHREAD_START_ROUTINE fn) {
    *thread = CreateThread(NULL, 0, fn, NULL, 0, NULL);
    assert(*thread);
}

static void join(worker_thread thread) {
    assert(WaitForSingleObject(thread, INFINITE) == WAIT_OBJECT_0);
    assert(CloseHandle(thread));
}
#else
#include <signal.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <time.h>
#include <pthread.h>
#include <unistd.h>
typedef pthread_t worker_thread;
#define WORKER_RESULT void *
static void spawn(worker_thread *thread, void *(*fn)(void *)) {
    assert(!pthread_create(thread, NULL, fn, NULL));
}

static void join(worker_thread thread) {
    assert(!pthread_join(thread, NULL));
}

static void request(int signo) {
    (void)signo;
    kpgo_request_checkpoint();
}

// Interpose only in this fixture. The production rooted writer prepares
// the actual replacement. Save its bytes, then stop on the chosen side of
// the libc operation without a timer or scheduler race.
int renameat(int source, const char *from, int parent, const char *to) {
    int (*replace)(int, const char *, int, const char *) = dlsym(RTLD_NEXT, "renameat");
    assert(replace);
    const char *mode = getenv("KPGO_TEST");
    if (strcmp(to, "profile.kpgo") || !mode || strncmp(mode, "publish_", 8))
        return replace(source, from, parent, to);
    int fd = openat(source, from, O_RDONLY);
    assert(fd >= 0);
    FILE *expected = fopen("replacement.kpgo", "wb");
    assert(expected);
    char buf[4096];
    ssize_t n;
    while ((n = read(fd, buf, sizeof buf)) > 0)
        assert(fwrite(buf, 1, (size_t)n, expected) == (size_t)n);
    assert(n == 0 && !fclose(expected) && !close(fd));
    if (!strcmp(mode, "publish_before")) kill(getpid(), SIGKILL);
    assert(!replace(source, from, parent, to));
    kill(getpid(), SIGKILL);
    abort();
}

#endif

static WORKER_RESULT extra_worker(void *arg) {
    (void)arg;
    if (!kpgo_worker_enter()) return 0;
    kpgo_increment(kpgo_tls, 0);
    kpgo_indirect(kpgo_tls, 0, 0x1122334455667788ULL);
    kpgo_worker_leave();
    return 0;
}

extern void keel_exit(int64_t code);
static atomic_int phase;
static worker_thread live;

static WORKER_RESULT live_worker(void *unused) {
    (void)unused;
    assert(kpgo_worker_enter());
    kpgo_tls_state cached = kpgo_tls;
    atomic_store(&phase, 1);
    while (atomic_load(&phase) == 1) {}
    // Deliberately use the hoisted pointer after the flush hook returned.
    kpgo_increment(cached, 0);
    assert(cached.base[0] == 1 && !kpgo_worker_enter());
    kpgo_worker_leave();
    return 0;
}

static void after_flush(void) {
    atomic_store(&phase, 2);
    join(live);
}

int32_t train_fixture(void) {
    const char *mode = getenv("KPGO_TEST");
    if (!mode) mode = "normal";
    unsigned char catalog[4096];
    FILE *f = fopen("catalog", "rb");
    assert(f);
    size_t n = fread(catalog, 1, sizeof catalog, f);
    fclose(f);
    const kpgo_symbol symbols[] = {{0x1122334455667788ULL, 0, 0}};
    kpgo_config config = {"profile.kpgo", catalog, (uint32_t)n, 1, 145, 1, symbols, 1, 0, 2, true};
    if (!strcmp(mode, "missing_digest") || !strcmp(mode, "wrong_digest")) {
        static const unsigned char wrong[32] = {1};
        config.application_only = false;
        kpgo_require_catalog(!strcmp(mode, "missing_digest") ? NULL : wrong);
        assert(!kpgo_start(&config) && !kpgo_current && !kpgo_tls.base);
        return 0;
    }
    bool active = !strcmp(mode, "live_exit") || !strcmp(mode, "live_finish");
    if (active) config.workers = 2;
    if (!strcmp(mode, "threaded")) config.workers = 5;
    if (!strcmp(mode, "large")) {
        config.workers = 8192;
        config.interval_ms = 60000;
    }
    if (!strcmp(mode, "early") || !strcmp(mode, "notify")) config.interval_ms = 60000;
    if (!kpgo_start(&config)) return 1;
    kpgo_tls_state t = kpgo_tls;
    kpgo_increment(t, 0);
    for (int i = 0; i < 100; ++i) {
        kpgo_increment(t, i < 94 ? 1 : 2);
        kpgo_increment(t, 3 + (i % 2));
        kpgo_indirect(t, 0, i < 95 ? symbols[0].address : (uint64_t)i);
    }
    kpgo_increment(t, 6);
    kpgo_increment(t, 8);
    if (!strcmp(mode, "max_alloc")) {
        kpgo_alloc_size(t, 9, UINT64_MAX);
        kpgo_alloc_size(t, 77, UINT64_MAX);
        kpgo_alloc_size(t, 77, 1);
        return 0;
    }
    kpgo_alloc_size(t, 9, 64);
    kpgo_alloc_size(t, 9, 0);
    if (!strcmp(mode, "chdir")) {
        assert(chdir("other") == 0);
        return 0;
    }
    if (active) {
        spawn(&live, live_worker);
        while (!atomic_load(&phase)) {}
        if (!strcmp(mode, "live_exit")) {
            assert(!atexit(after_flush));
            keel_exit(0);
        }
        assert(kpgo_finish());
        after_flush();
        return 0;
    }
    if (!strcmp(mode, "broken_loop")) kpgo_increment(t, 8);
    if (!strcmp(mode, "early")) _Exit(33);
    if (!strcmp(mode, "threaded") || !strcmp(mode, "capacity")) {
        worker_thread threads[4];
        for (int i = 0; i < 4; ++i) spawn(&threads[i], extra_worker);
        for (int i = 0; i < 4; ++i) join(threads[i]);
        return 0;
    }
    if (!strcmp(mode, "overflow")) {
        t.base[0] = UINT64_MAX;
        kpgo_increment(t, 0);
        return 0;
    }
    if (!strncmp(mode, "publish_", 8)) {
        kpgo_increment(t, 0);
        return 0;
    }
    if (!strcmp(mode, "normal") || !strcmp(mode, "large")) return 0;
#ifndef _WIN32
    struct sigaction sa = {0};
    sa.sa_handler = request;
    sigemptyset(&sa.sa_mask);
    assert(sigaction(SIGUSR1, &sa, NULL) == 0);
#endif
    kpgo_header *h = kpgo_current->header;
    uint64_t start = h->sequence;
    for (unsigned i = 0; h->sequence < start + 2; ++i) {
        assert(i < 5000);
#ifdef _WIN32
        if (!strcmp(mode, "notify")) kpgo_request_checkpoint();
        Sleep(1);
#else
        if (!strcmp(mode, "notify")) raise(SIGUSR1);
        struct timespec delay = {0, 1000000};
        nanosleep(&delay, NULL);
#endif
    }
#ifdef _WIN32
    if (!strcmp(mode, "kill")) TerminateProcess(GetCurrentProcess(), 34);
#else
    if (!strcmp(mode, "kill")) kill(getpid(), SIGKILL);
    if (!strcmp(mode, "term")) raise(SIGTERM);
#endif
    _Exit(35);
}
