// C99 client of the C11 training ABI. The binary integration test exercises
// the real Kova validator separately.
#include "kpgo_internal.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_perf_counters.h"
#include <assert.h>
#include <stdlib.h>
#include <pthread.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

static unsigned char expected_digest[32];

bool keel_rt_on_flush(keel_shutdown_fn fn, void *ctx) { (void)fn; (void)ctx; return true; }
void keel_perf_counters_reset(void) {}
void keel_perf_counters_snapshot(keel_perf_counters_t *s) { memset(s, 0, sizeof(*s)); }
int32_t kova_train_export(void) { abort(); }
int32_t kova_train_export_v2(const char *raw, const char *path) { (void)raw; (void)path; return 0; }
int32_t kova_train_validate_v2(const void *p, int64_t n, int64_t words, int64_t sites) {
    return n < 160 || memcmp(p, "KPGO", 4) || words != 3 || sites != 1;
}

static void *worker(void *unused) {
    (void)unused;
    assert(kpgo_worker_enter());
    kpgo_tls_state t = kpgo_tls;
    assert(kpgo_worker_enter() && t.base == kpgo_tls.base);
    for (int i = 0; i < 100000; ++i) {
        kpgo_increment(t, 0);
        kpgo_increment(t, i % 100 < 94 ? 1 : 2);
    }
    for (uint64_t i = 1; i <= 5; ++i) kpgo_indirect(t, 0, i);
    for (int i = 0; i < 100; ++i) kpgo_indirect(t, 0, 2);
    kpgo_indirect(t, 0, 0);
    kpgo_icp_cache *cache = t.icp_base;
    assert(cache->evictions == 1 && cache->total == 106);
    assert(cache->entries[0].target == 2 && cache->entries[0].count == 100);
    kpgo_worker_leave();
    assert(!kpgo_tls.base);
    return NULL;
}

int main(void) {
    kpgo_word hist[68] = {0}, overflow[2] = {0}, flags = 0, revision = 0;
    kpgo_tls_state local = {hist, NULL, 0, 0, &flags, &revision, overflow};
    kpgo_alloc_size(local, 0, 0);
    kpgo_alloc_size(local, 0, UINT64_MAX);
    assert(hist[0] == 2 && hist[3] == 1 && hist[67] == 1 && hist[2] == UINT64_MAX);
    kpgo_alloc_size(local, 0, 1);
    assert(flags == KPGO_OVERFLOW && hist[0] == UINT64_MAX);
    unsigned char catalog[160] = "KPGO";
    kpgo_mapping m = {0};
    kpgo_config cfg = {"sample", catalog, sizeof catalog, 4, 3, 1, NULL, 0, 256, 0, false};
    kpgo_increment(kpgo_tls, 0);
    hist[0] = UINT64_MAX;
    flags = 0;
    kpgo_increment(local, 0);
#ifdef KPGO_CHECKED
    assert(hist[0] == UINT64_MAX && flags == KPGO_OVERFLOW);
#else
    assert(hist[0] == 0);
#endif
    assert(!kpgo_open(&m, &cfg));
    cfg.limit_bytes = 0;
    assert(!kpgo_open(&m, &cfg) && !m.header);
    kpgo_require_catalog(expected_digest);
    cfg.application_only = true;
    assert(!kpgo_open(&m, &cfg) && !m.header);
    cfg.application_only = false;
    catalog[80] = 1;
    assert(!kpgo_open(&m, &cfg) && !m.header);
    catalog[80] = 0;
    assert(kpgo_open(&m, &cfg));
    struct stat st;
    assert(!stat(m.path, &st) && !(st.st_mode & 077) && st.st_size == m.header->bytes);
    assert(kpgo_timer_start(&m, 1));
    pthread_t threads[4];
    for (int i = 0; i < 4; ++i) assert(!pthread_create(&threads[i], NULL, worker, NULL));
    for (int i = 0; i < 4; ++i) assert(!pthread_join(threads[i], NULL));
    assert(!kpgo_worker_enter() && m.header->lost == KPGO_LOSS);
    for (int i = 0; i < 4; ++i) {
        kpgo_word *p = kpgo_at(m.header, i)->data;
        assert(p[0] == 100000 && p[1] == 94000 && p[2] == 6000);
    }
    kpgo_timer_stop();
    assert(kpgo_checkpoint(&m, false));
    kpgo_at(m.header, 0)->data[1] = 1;
    assert(kpgo_checkpoint(&m, true));
    kpgo_header *h = m.header;
    uint32_t snap = h->snapshots + ((h->sequence - 1) & 1) * (64 + h->workers * h->stride);
    uint64_t *words = (uint64_t *)((char *)h + snap + 64);
    assert(words[1] == KPGO_OVERFLOW && words[4] == 1 && words[16] == 2);
    assert(words[3] == 100000 && words[5] == 6000);
    pid_t child = fork();
    assert(child >= 0);
    if (!child) {
        assert(!kpgo_worker_enter() && kpgo_open(&m, &cfg) && kpgo_worker_enter());
        assert(kpgo_tls.base[0] == 0);
        kpgo_detach();
        unlink(m.path);
        _exit(0);
    }
    int status;
    assert(waitpid(child, &status, 0) == child && status == 0);
    assert(kpgo_at(m.header, 0)->data[0] == 100000);
    kpgo_detach();
    unlink(m.path);
    return 0;
}
