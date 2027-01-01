#include "rt_latency.h"
#include "rt_sched_internal.h"
#include <stdlib.h>

typedef struct {
    kova_latency_sample_t sample;
    kova_worker_diag_t* origin;
    atomic_bool busy;
} record_t;

typedef struct {
    atomic_uint writers;
    _Atomic uint64_t bins[KOVA_LATENCY_SOURCES][KOVA_LAT_METRICS][KOVA_LATENCY_BINS];
    _Atomic uint64_t samples, dropped, clock_errors;
} bank_t;

typedef struct {
    record_t records[KOVA_LATENCY_SLOTS];
    bank_t banks[2];
} sampling_t;

struct kova_worker_diag {
    atomic_uint refs, shift, counter, active;
    atomic_bool reading;
    _Atomic uint64_t sequence;
    uint16_t owner;
    kova_latency_observer_t observer;
    _Atomic(sampling_t*) storage;
};

kova_worker_diag_t* kova_latency_create(uint16_t owner) {
    kova_worker_diag_t* d = calloc(1, sizeof(*d));
    if (!d) return NULL;
    d->owner = owner;
    atomic_init(&d->refs, 1);
    atomic_init(&d->shift, UINT32_MAX);
    atomic_init(&d->storage, NULL);
    return d;
}

void kova_latency_retain(kova_worker_diag_t* d) {
    atomic_fetch_add_explicit(&d->refs, 1, memory_order_relaxed);
}

void kova_latency_release(kova_worker_diag_t* d) {
    if (d && atomic_fetch_sub_explicit(&d->refs, 1, memory_order_acq_rel) == 1) {
        free(atomic_load(&d->storage));
        free(d);
    }
}

#ifdef KOVA_RT_TEST_HOOKS
bool kova_latency_has_storage(kova_worker_diag_t* d) {
    return atomic_load(&d->storage) != NULL;
}
#endif

static sampling_t* storage(kova_worker_diag_t* d) {
    return atomic_load_explicit(&d->storage, memory_order_acquire);
}

bool kova_latency_configure(kova_worker_diag_t* d, uint32_t shift) {
    if (shift > 20 && shift != UINT32_MAX) return false;
    // Publish once. Reservations pin the head and its storage through finish,
    // even across disable, reconfiguration or release of the worker's ref.
    if (shift != UINT32_MAX && !storage(d)) {
        sampling_t* fresh = calloc(1, sizeof(*fresh));
        if (!fresh) return false;
        for (unsigned i = 0; i < KOVA_LATENCY_SLOTS; ++i) fresh->records[i].origin = d;
        sampling_t* expected = NULL;
        if (!atomic_compare_exchange_strong(&d->storage, &expected, fresh)) free(fresh);
    }
    atomic_store_explicit(&d->shift, shift, memory_order_release);
    return true;
}

// SC pairs the writer's increment/recheck with the snapshot's swap/drain.
// Readers never hold a bank needed by a writer.
static bank_t* enter(kova_worker_diag_t* d) {
    sampling_t* data = storage(d);
    for (;;) {
        unsigned index = atomic_load(&d->active);
        bank_t* b = &data->banks[index];
        atomic_fetch_add(&b->writers, 1);
        if (index == atomic_load(&d->active)) return b;
        atomic_fetch_sub(&b->writers, 1);
    }
}

kova_latency_sample_t* kova_latency_begin(kova_worker_diag_t* d, unsigned source,
                                          uint64_t task, uint64_t generation) {
    if (!d) return NULL;
    unsigned shift = atomic_load_explicit(&d->shift, memory_order_acquire);
    if (shift == UINT32_MAX || source == 0 || source > KOVA_LATENCY_SOURCES) return NULL;
    unsigned n = atomic_fetch_add_explicit(&d->counter, 1, memory_order_relaxed) + 1;
    if (n & ((1u << shift) - 1)) return NULL;
    sampling_t* data = storage(d);
    uint64_t seq = atomic_fetch_add_explicit(&d->sequence, 1, memory_order_relaxed);
    for (unsigned i = 0; i < KOVA_LATENCY_SLOTS; ++i) {
        record_t* r = &data->records[(seq + i) % KOVA_LATENCY_SLOTS];
        bool available = false;
        if (!atomic_compare_exchange_strong_explicit(&r->busy, &available, true,
                memory_order_acquire, memory_order_relaxed)) continue;
        kova_latency_retain(d);
        r->sample = (kova_latency_sample_t){.task_id = task, .generation = generation,
            .source = source, .owner = d->owner, .sequence = seq + 1};
        return &r->sample;
    }
    bank_t* b = enter(d);
    atomic_fetch_add_explicit(&b->dropped, 1, memory_order_relaxed);
    atomic_fetch_sub(&b->writers, 1);
    return NULL;
}

void kova_latency_stamp(kova_latency_sample_t* s, kova_latency_stage_t stage, uint64_t ns) {
    if (!s || (unsigned)stage > KOVA_T7_RESUMED) return;
    s->t[stage] = ns;
    // A cancel wake can overtake a provider writing a disjoint stage.
    atomic_fetch_or_explicit(&s->valid_mask, (uint8_t)(1u << stage), memory_order_relaxed);
}

void kova_latency_now(kova_latency_sample_t* s, kova_latency_stage_t stage) {
    if (s) kova_latency_stamp(s, stage, keel_monotonic_now_ns());
}

unsigned kova_latency_bin(uint64_t ns) {
    if (!ns) return 0;
    if (ns >= (UINT64_C(1) << 32)) return 255;
#if defined(__GNUC__) || defined(__clang__)
    unsigned e = 63u - (unsigned)__builtin_clzll(ns);
#else
    unsigned e = 0;
    for (uint64_t x = ns; x >>= 1;) ++e;
#endif
    unsigned bin = 1 + 8 * e + (unsigned)(((ns << 3) >> e) - 8);
    return bin < 255 ? bin : 255;
}

uint64_t kova_latency_upper(unsigned bin) {
    if (!bin) return 0;
    if (bin >= 255) return UINT64_MAX;
    unsigned e = (bin - 1) / 8, sub = (bin - 1) % 8;
    return (((uint64_t)(9 + sub) << e) - 1) >> 3;
}

void kova_latency_observe(kova_worker_diag_t* d, kova_latency_observer_t observer) {
    d->observer = observer;
}

void kova_latency_resumed(kova_latency_sample_t* sample, void* frame) {
    kova_latency_now(sample, KOVA_T7_RESUMED);
    kova_worker_diag_t* origin = ((record_t*)sample)->origin;
    if (origin->observer) origin->observer(frame, sample);
}

void kova_latency_finish(kova_latency_sample_t* s, bool consumed) {
    if (!s) return;
    record_t* r = (record_t*)s;
    kova_worker_diag_t* d = r->origin;
    if (consumed) {
        bank_t* b = enter(d);
        for (unsigned m = 0; m < KOVA_LAT_METRICS; ++m) {
            unsigned from = m < 7 ? m : m == KOVA_LAT_INTERNAL ? 1 : 0;
            unsigned to = m < 7 ? m + 1 : 7;
            unsigned mask = (1u << from) | (1u << to);
            if ((s->valid_mask & mask) != mask) continue;
            if (s->t[to] < s->t[from]) {
                atomic_fetch_add_explicit(&b->clock_errors, 1, memory_order_relaxed);
                continue;
            }
            unsigned bin = kova_latency_bin(s->t[to] - s->t[from]);
            atomic_fetch_add_explicit(&b->bins[s->source - 1][m][bin], 1, memory_order_relaxed);
        }
        atomic_fetch_add_explicit(&b->samples, 1, memory_order_relaxed);
        atomic_fetch_sub(&b->writers, 1);
    }
    atomic_store_explicit(&r->busy, false, memory_order_release);
    kova_latency_release(d);
}

bool kova_latency_snapshot(kova_worker_diag_t* d, kova_latency_snapshot_t* out, bool reset) {
    bool disabled = atomic_load_explicit(&d->shift, memory_order_acquire) == UINT32_MAX;
    sampling_t* data = storage(d);
    if (!data || (disabled && !reset)) return true;
    if (atomic_exchange(&d->reading, true)) return false;
    unsigned index = atomic_fetch_xor(&d->active, 1);
    bank_t* b = &data->banks[index];
    while (atomic_load(&b->writers)) keel_wait_spin_yield();
    // For a non-destructive snapshot, carry the frozen totals forward.
    bank_t* live = &data->banks[index ^ 1];
#define COLLECT(field) do { \
    uint64_t n = atomic_exchange_explicit(&b->field, 0, memory_order_relaxed); \
    if (!disabled) out->field += n; \
    if (n && !reset) atomic_fetch_add_explicit(&live->field, n, memory_order_relaxed); \
} while (0)
    COLLECT(samples);
    COLLECT(dropped);
    COLLECT(clock_errors);
    for (unsigned s = 0; s < KOVA_LATENCY_SOURCES; ++s)
        for (unsigned m = 0; m < KOVA_LAT_METRICS; ++m)
            for (unsigned i = 0; i < KOVA_LATENCY_BINS; ++i) COLLECT(bins[s][m][i]);
#undef COLLECT
    atomic_store(&d->reading, false);
    return true;
}
