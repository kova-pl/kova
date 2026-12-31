#define _POSIX_C_SOURCE 200809L
#include "kpgo_internal.h"
#include <signal.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <time.h>
#include <pthread.h>
#include <unistd.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void request(int signo) {
    (void)signo;
    kpgo_request_checkpoint();
}

// Read the shared file through a separate mapping so the observer stays
// valid even if shutdown wins the race and unmaps its own view.
static void *interrupt_publication(void *arg) {
    const kpgo_header *h = arg;
    while (atomic_load(&h->state) == KPGO_ACTIVE) {}
    uint64_t prefix = atomic_load(&h->sequence);
    while (atomic_load(&h->sequence) == prefix) {
        if (atomic_load(&h->state) != KPGO_FINALIZING) break;
    }
    kill(getpid(), SIGKILL);
    return NULL;
}

static void *extra_worker(void *arg) {
    (void)arg;
    if (!kpgo_worker_enter()) return NULL;
    kpgo_increment(kpgo_tls, 0);
    kpgo_indirect(kpgo_tls, 0, 0x1122334455667788ULL);
    kpgo_worker_leave();
    return NULL;
}

extern void keel_exit(int64_t code);
static atomic_int phase;
static pthread_t live;

static void *live_worker(void *unused) {
    (void)unused;
    assert(kpgo_worker_enter());
    kpgo_tls_state cached = kpgo_tls;
    atomic_store(&phase, 1);
    while (atomic_load(&phase) == 1) {}
    // Deliberately use the hoisted pointer after the flush hook returned.
    kpgo_increment(cached, 0);
    assert(cached.base[0] == 1 && !kpgo_worker_enter());
    kpgo_worker_leave();
    return NULL;
}

static void after_flush(void) {
    atomic_store(&phase, 2);
    assert(!pthread_join(live, NULL));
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
        assert(!pthread_create(&live, NULL, live_worker, NULL));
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
        pthread_t threads[4];
        for (int i = 0; i < 4; ++i) assert(!pthread_create(&threads[i], NULL, extra_worker, NULL));
        for (int i = 0; i < 4; ++i) assert(!pthread_join(threads[i], NULL));
        return 0;
    }
    if (!strcmp(mode, "overflow")) {
        t.base[0] = UINT64_MAX;
        kpgo_increment(t, 0);
        return 0;
    }
    if (!strcmp(mode, "normal") || !strcmp(mode, "large")) return 0;
    struct sigaction sa = {0};
    sa.sa_handler = request;
    sigemptyset(&sa.sa_mask);
    assert(sigaction(SIGUSR1, &sa, NULL) == 0);
    kpgo_header *h = kpgo_current->header;
    uint64_t start = h->sequence;
    for (unsigned i = 0; h->sequence < start + 2; ++i) {
        assert(i < 5000);
        if (!strcmp(mode, "notify")) raise(SIGUSR1);
        struct timespec delay = {0, 1000000};
        nanosleep(&delay, NULL);
    }
    if (!strcmp(mode, "publishing")) {
        int fd = open(kpgo_current->path, O_RDONLY);
        assert(fd >= 0);
        void *view = mmap(NULL, sizeof(*h), PROT_READ, MAP_SHARED, fd, 0);
        assert(view != MAP_FAILED);
        close(fd);
        pthread_t observer;
        assert(!pthread_create(&observer, NULL, interrupt_publication, view));
        assert(kpgo_finish());
        pthread_join(observer, NULL);
        abort();
    }
    if (!strcmp(mode, "kill")) kill(getpid(), SIGKILL);
    if (!strcmp(mode, "term")) raise(SIGTERM);
    _Exit(35);
}
