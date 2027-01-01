#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_perf_counters.h"
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "kpgo_internal.h"

_Thread_local kpgo_tls_state kpgo_tls;
kpgo_mapping *kpgo_current;
static atomic_flag registration = ATOMIC_FLAG_INIT;
static uint32_t generation, active_workers;

void kpgo_lock(void) {
    while (atomic_flag_test_and_set_explicit(&registration, memory_order_acquire)) {}
}

void kpgo_unlock(void) {
    atomic_flag_clear_explicit(&registration, memory_order_release);
}

static uint64_t aligned(uint64_t n, uint64_t a) {
    return (n + a - 1) & ~(a - 1);
}

// Instrumented archive constructors register before application startup.
// Keep the legacy and application-only paths free of provider references.
static const unsigned char *required_digest;
static bool invalid_binding;

void kpgo_require_catalog(const unsigned char *digest) {
    if (!digest || (required_digest && memcmp(required_digest, digest, 32))) {
        invalid_binding = true;
        return;
    }
    required_digest = digest;
}

static bool matches_image(const uint8_t *catalog, bool application_only) {
    if (invalid_binding) return false;
    if (!required_digest) return application_only;
    return !application_only && !memcmp(required_digest, catalog + 80, 32);
}

bool kpgo_open(kpgo_mapping *m, const kpgo_config *cfg) {
    uint16_t endian = 1;
    if (!cfg || !cfg->output || !*cfg->output || !cfg->catalog || cfg->catalog_bytes < 160 ||
        !cfg->workers || (cfg->symbol_count && !cfg->symbols) || *(uint8_t *)&endian != 1) return false;
    const uint8_t *catalog = cfg->catalog;
    uint64_t limit = cfg->limit_bytes ? cfg->limit_bytes : 256u << 20;
    uint64_t dict = aligned(sizeof(kpgo_header) + (uint64_t)cfg->catalog_bytes, 8);
    uint64_t dir = aligned(dict + (uint64_t)cfg->symbol_count * sizeof(kpgo_symbol), 64);
    uint64_t words = cfg->counters + 10ull * cfg->icp_sites;
    uint64_t stride = aligned(sizeof(kpgo_shard) + 8 * (words + (words + 63) / 64), 64);
    if (dir > KPGO_MAX_BYTES || stride > KPGO_MAX_BYTES) return false;
    uint64_t span = stride * cfg->workers;
    uint64_t size = dir + 3 * span + 128;
    if (size > limit || size > KPGO_MAX_BYTES) {
        fprintf(stderr, "kpgo: requested mapping exceeds memory limit\n");
        return false;
    }
    if (!matches_image(catalog, cfg->application_only)) {
        fprintf(stderr, "kpgo: linked runtime catalog mismatch\n");
        return false;
    }
    if (kova_train_validate_v2(catalog, cfg->catalog_bytes, cfg->counters, cfg->icp_sites)) return false;
    uint32_t functions;
    memcpy(&functions, catalog + 24, 4);
    for (uint32_t i = 0; i < cfg->symbol_count; ++i) {
        const kpgo_symbol *s = &cfg->symbols[i];
        if (!s->address || s->reserved || s->function >= functions ||
            (i && s[-1].address >= s->address)) return false;
    }
    kpgo_lock();
    uint64_t id;
    if (kpgo_current) { kpgo_unlock(); return false; }
    m->bytes = (uint32_t)size;
    if (!kpgo_absolute_path(cfg->output, m->destination, sizeof m->destination) ||
        !kpgo_map(m, m->destination, &id)) {
        kpgo_unlock();
        return false;
    }
    kpgo_header *h = m->header;
    memcpy(h->magic, "KPR2", 4);
    h->version = 2;
    h->endian = 1;
    h->width = 8;
    memcpy(h->build, catalog + 112, 32);
    memcpy(h->compatibility, catalog + 48, 32);
    memcpy(h->digest, catalog + 80, 32);
    h->workers = cfg->workers;
    h->counters = cfg->counters;
    h->icp_sites = cfg->icp_sites;
    h->descriptors = sizeof(*h);
    h->catalog_bytes = cfg->catalog_bytes;
    h->symbols = cfg->symbol_count;
    h->directory = (uint32_t)dir;
    h->stride = (uint32_t)stride;
    h->snapshots = (uint32_t)(dir + span);
    h->bytes = m->bytes;
    h->run_id = id;
    memcpy(h + 1, catalog, h->catalog_bytes);
    if (h->symbols) memcpy((char *)h + dict, cfg->symbols, h->symbols * sizeof(kpgo_symbol));
    h->checksum = kpgo_hash(kpgo_hash(KPGO_FNV, h, offsetof(kpgo_header, checksum)),
                            h + 1, dir - sizeof(*h));
    if (memcmp(h + 1, catalog, h->catalog_bytes) || !kpgo_sync(m, true)) {
        kpgo_unmap(m);
        kpgo_unlock();
        return false;
    }
    active_workers = 0;
    ++generation;
    atomic_store_explicit(&h->state, KPGO_ACTIVE, memory_order_release);
    kpgo_current = m;
    kpgo_unlock();
    return true;
}

bool kpgo_worker_enter(void) {
    kpgo_lock();
    kpgo_header *h = kpgo_current ? kpgo_current->header : NULL;
    if (!h || atomic_load(&h->state) != KPGO_ACTIVE) {
        kpgo_unlock();
        return false;
    }
    if (kpgo_tls.base && kpgo_tls.generation == generation) {
        kpgo_unlock();
        return true;
    }
    uint32_t id = (uint32_t)atomic_load(&h->allocated);
    if (id == h->workers) {
        atomic_store(&h->lost, KPGO_LOSS);
        kpgo_tls = (kpgo_tls_state){0};
        kpgo_unlock();
        return false;
    }
    kpgo_shard *s = kpgo_at(h, id);
    kpgo_tls = (kpgo_tls_state){s->data, (kpgo_icp_cache *)(s->data + h->counters),
                                id, generation, &s->flags, &s->revision,
                                s->data + h->counters + 10 * h->icp_sites};
    ++active_workers;
    atomic_store_explicit(&s->owner, id + 1, memory_order_release);
    atomic_store_explicit(&h->allocated, id + 1, memory_order_release);
    kpgo_unlock();
    return true;
}

static void leave_locked(void) {
    if (kpgo_tls.base && kpgo_tls.generation == generation) --active_workers;
    kpgo_tls = (kpgo_tls_state){0};
}

void kpgo_worker_leave(void) {
    kpgo_lock();
    leave_locked();
    kpgo_unlock();
}

void kpgo_detach(void) {
    kpgo_lock();
    leave_locked();
    if (kpgo_current && !active_workers) {
        kpgo_unmap(kpgo_current);
        kpgo_current = NULL;
    }
    kpgo_unlock();
}

#if !defined(KOVA_KPGO_DISABLE_V1_COMPAT)
// Legacy v1 entry points for bootstrap seeds and modules emitted by kpgo_ir.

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

#endif // !defined(KOVA_KPGO_DISABLE_V1_COMPAT)

// One v2 image per process. Start and finish are domain lifecycle calls,
// serialized by the owner. Worker entry is concurrent with collection.
static kpgo_mapping training;
extern int32_t kova_train_export_v2(const char *raw, const char *path);

bool kpgo_finish(void) {
    kpgo_lock();
    kpgo_header *h = training.header;
    if (!h || atomic_load(&h->state) != KPGO_ACTIVE) {
        kpgo_unlock();
        return false;
    }
    atomic_store(&h->state, KPGO_FINALIZING);
    // Closing registration and retiring this thread under the same lock
    // pairs with each worker's last use of its hoisted shard pointer.
    leave_locked();
    bool quiescent = active_workers == 0;
    if (!quiescent) atomic_store(&h->lost, KPGO_LOSS);
    kpgo_unlock();
    kpgo_timer_stop();
    bool ok = kpgo_checkpoint(&training, true) &&
              !kova_train_export_v2(training.path, training.destination);
    atomic_store(&h->state, ok && quiescent ? KPGO_COMPLETE : KPGO_PARTIAL);
    ok = kpgo_sync(&training, true) && ok;
    // A non-quiescent run stays pinned even if workers leave during
    // export. Only process teardown may reclaim their cached addresses.
    if (quiescent) kpgo_detach();
    if (!ok) fprintf(stderr, "kpgo: finalization failed, recover %s\n", training.path);
    return ok;
}

static void finish_training(keel_domain_t *domain, keel_shutdown_phase_t phase, void *ctx) {
    (void)domain;
    (void)phase;
    if (training.header && (uintptr_t)ctx == generation) (void)kpgo_finish();
}

// Generated CGU constructors run before main. No worker accesses this
// scratch dictionary. kpgo_open copies the sorted result into the mapping.
static kpgo_symbol *targets;
static uint32_t target_count, target_capacity;

void kpgo_register_target(const void *address, uint32_t function) {
    if (target_count == target_capacity) {
        uint32_t capacity = target_capacity ? 2 * target_capacity : 64;
        if (capacity > KPGO_MAX_BYTES / sizeof(*targets)) return;
        kpgo_symbol *next = realloc(targets, capacity * sizeof(*targets));
        if (!next) return; // Unregistered targets are counted as unknown.
        targets = next;
        target_capacity = capacity;
    }
    targets[target_count++] = (kpgo_symbol){(uintptr_t)address, function, 0};
}

static int compare_address(const void *left, const void *right) {
    uint64_t a = ((const kpgo_symbol *)left)->address;
    uint64_t b = ((const kpgo_symbol *)right)->address;
    return (a > b) - (a < b);
}

static uint32_t unique_targets(void) {
    qsort(targets, target_count, sizeof(*targets), compare_address);
    uint32_t out = 0;
    for (uint32_t i = 0; i < target_count;) {
        kpgo_symbol first = targets[i++];
        bool ambiguous = false;
        while (i < target_count && targets[i].address == first.address) {
            if (targets[i++].function != first.function) ambiguous = true;
        }
        if (!ambiguous) targets[out++] = first;
    }
    return out;
}

bool kpgo_start(const kpgo_config *config) {
    kpgo_config image;
    if (config && target_count && !config->symbol_count) {
        image = *config;
        image.symbols = targets;
        image.symbol_count = unique_targets();
        config = &image;
    }
    bool opened = kpgo_open(&training, config);
    free(targets);
    targets = NULL;
    target_count = target_capacity = 0;
    if (!opened) {
        fprintf(stderr, "kpgo: cannot initialize exact training mapping\n");
        return false;
    }
    keel_perf_counters_reset();
    if (kpgo_worker_enter() && kpgo_timer_start(&training, config->interval_ms)) {
        if (keel_rt_on_flush(finish_training, (void *)(uintptr_t)generation)) return true;
        kpgo_timer_stop();
    }
    atomic_store(&training.header->state, KPGO_PARTIAL);
    kpgo_detach();
    fprintf(stderr, "kpgo: cannot start checkpoint writer or register shutdown hook\n");
    return false;
}
