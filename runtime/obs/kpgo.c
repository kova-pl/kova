// Train-only worker shards. Each slot has one writer. The process collector
// retains the shard after thread exit and snapshots it before domain shutdown.
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_perf_counters.h"
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct sample {
    const char *key;
    const char *site;
    _Atomic uint64_t counts[2];
    struct sample *next;
} sample;

static _Atomic(sample *) head;
static atomic_bool failed;
static _Thread_local int registered_worker;
static atomic_uint workers;

void kova_train_hit(sample **tls, const char *key, const char *site, int32_t taken) {
    sample *s = *tls;
    if (!s) {
        s = calloc(1, sizeof(*s));
        if (!s) {
            atomic_store(&failed, 1);
            return;
        }
        s->key = key;
        s->site = site;
        atomic_init(&s->counts[0], 0);
        atomic_init(&s->counts[1], 0);
        if (!registered_worker) {
            atomic_fetch_add(&workers, 1);
            registered_worker = 1;
        }
        s->next = atomic_load(&head);
        while (!atomic_compare_exchange_weak(&head, &s->next, s)) {}
        *tls = s;
    }
    uint64_t n = atomic_load_explicit(&s->counts[taken], memory_order_relaxed);
    if (n == UINT64_MAX) atomic_store(&failed, 1);
    else atomic_store_explicit(&s->counts[taken], n + 1, memory_order_relaxed);
}

typedef struct {
    const char *key;
    const char *site;
    uint64_t counts[2];
} row;

static int compare(const void *a, const void *b) {
    return strcmp(((const row *)a)->key, ((const row *)b)->key);
}

typedef struct {
    uint64_t growth, oversized, errors, suspends, fallbacks;
} slow_counts;

extern int32_t kova_train_export(const row *, int64_t, const char *, const char *, uint32_t,
                                 const slow_counts *, const char *);

typedef struct {
    const char *path, *target, *build;
} train_output;

static void kova_train_flush(keel_domain_t *domain, keel_shutdown_phase_t phase, void *ctx) {
    (void)domain;
    (void)phase;
    const train_output *output = ctx;
    const char *path = output->path;
    if (!*path) path = getenv("KOVA_PGO_OUT");
    if (!path || !*path) path = "default.kpgo";
    sample *first = atomic_load(&head);
    size_t n = 0;
    for (sample *s = first; s; s = s->next) ++n;
    row *rows = calloc(n ? n : 1, sizeof(*rows));
    if (!rows || atomic_load(&failed)) goto failure;
    size_t i = 0;
    for (sample *s = first; s; s = s->next) {
        rows[i++] = (row){s->key, s->site, {atomic_load(&s->counts[0]), atomic_load(&s->counts[1])}};
    }
    qsort(rows, n, sizeof(*rows), compare);
    size_t used = 0;
    for (i = 0; i < n; ++i) {
        if (!used || compare(rows + used - 1, rows + i)) {
            rows[used++] = rows[i];
            continue;
        }
        for (int j = 0; j < 2; ++j) {
            if (UINT64_MAX - rows[used - 1].counts[j] < rows[i].counts[j]) goto failure;
            rows[used - 1].counts[j] += rows[i].counts[j];
        }
    }
    keel_perf_counters_t snapshot;
    keel_perf_counters_snapshot(&snapshot);
    slow_counts slow = {snapshot.chunk_slow_path_growth, snapshot.chunk_slow_path_oversized,
                        snapshot.cold_err_allocs_total, snapshot.stackless_suspends,
                        snapshot.stackless_fallbacks};
    if (kova_train_export(rows, (int64_t)used, path, output->target, atomic_load(&workers), &slow, output->build)) goto failure;
    free(rows);
    return;
failure:
    free(rows);
    fprintf(stderr, "kova: failed to export training profile to %s\n", path);
}

// The entry wrapper registers once. Both return and keel_exit shut down
// the default domain, which runs this hook once before destroying roots.
void kova_train_register(const char *path, const char *target, const char *build) {
    static train_output output;
    output = (train_output){path, target, build};
    if (!keel_rt_on_flush(kova_train_flush, &output)) {
        fprintf(stderr, "kova: failed to register training profile exporter\n");
        abort();
    }
}
