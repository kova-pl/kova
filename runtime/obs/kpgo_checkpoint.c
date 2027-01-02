#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <pthread.h>
#include <time.h>
#else
#include <windows.h>
#endif
#include "kpgo_internal.h"
#include "kova/runtime/rt_perf_counters.h"
#include <string.h>

typedef struct {
    kpgo_word sequence;
    uint64_t checksum, loss, slow[5];
} snapshot;

_Static_assert(sizeof(snapshot) == 64, "KPR2 snapshot");

// Copy single-writer cells atomically. Compound events must also fit
// between matching even revisions. A busy shard keeps its last prefix.
static bool copy_shard(kpgo_header *h, uint32_t id, uint64_t *out) {
    kpgo_shard *s = kpgo_at(h, id);
    if (!atomic_load_explicit(&s->owner, memory_order_acquire)) return true;
    for (int attempt = 0; attempt < 8; ++attempt) {
        uint64_t before = atomic_load_explicit(&s->revision, memory_order_acquire);
        if (before & 1) continue;
        out[0] = id + 1;
        out[1] = atomic_load_explicit(&s->flags, memory_order_acquire);
        out[2] = before;
        // Sample loop exits before entries. Concurrent forward progress
        // must not turn an interrupted loop into more exits than entries.
        for (uint32_t j = h->counters; j-- > 0;)
            out[3 + j] = atomic_load_explicit(&s->data[j], memory_order_acquire);
        kpgo_icp_cache *c = (kpgo_icp_cache *)(s->data + h->counters);
        uint64_t *p = out + 3 + h->counters;
        for (uint32_t j = 0; j < h->icp_sites; ++j, ++c, p += 10) {
            p[0] = atomic_load_explicit(&c->total, memory_order_relaxed);
            for (unsigned k = 0; k < 4; ++k) {
                p[1 + k * 2] = atomic_load_explicit(&c->entries[k].target, memory_order_relaxed);
                p[2 + k * 2] = atomic_load_explicit(&c->entries[k].count, memory_order_relaxed);
            }
            p[9] = atomic_load_explicit(&c->evictions, memory_order_relaxed);
        }
        uint32_t words = h->counters + 10 * h->icp_sites;
        for (uint32_t j = 0; j < (words + 63) / 64; ++j)
            p[j] = atomic_load_explicit(&s->data[words + j], memory_order_acquire);
        atomic_thread_fence(memory_order_acquire);
        if (atomic_load_explicit(&s->revision, memory_order_relaxed) == before) return true;
    }
    return false;
}

// One checkpoint writer. Finalization joins the periodic thread first.
bool kpgo_checkpoint(kpgo_mapping *m, bool final) {
    kpgo_header *h = m->header;
    uint64_t seq = atomic_load(&h->sequence) + 1;
    if (!seq) return false;
    size_t size = sizeof(snapshot) + h->snapshots - h->directory;
    char *base = (char *)h + h->snapshots;
    snapshot *next = (snapshot *)(base + ((seq - 1) & 1) * size);
    snapshot *prev = (snapshot *)(base + (seq & 1) * size);
    atomic_store(&next->sequence, 0);
    next->loss = atomic_load(&h->lost);
    for (uint32_t i = 0; i < h->workers; ++i) {
        size_t pos = sizeof(snapshot) + i * h->stride;
        uint64_t *out = (uint64_t *)((char *)next + pos);
        if (!copy_shard(h, i, out)) {
            memcpy(out, (char *)prev + pos, h->stride);
            next->loss |= KPGO_LOSS;
        }
        if (seq > 1 && out[0]) {
            const uint64_t *old = (const uint64_t *)((char *)prev + pos);
            // Keep wrap evidence discovered by earlier checkpoints even
            // when the live writer has no checked probes.
            uint32_t bits = 3 + h->counters + 10 * h->icp_sites;
            out[1] |= old[1];
            for (uint32_t j = 0; j < (bits - 3 + 63) / 64; ++j) out[bits + j] |= old[bits + j];
            for (uint32_t j = 0; j < h->counters; ++j) {
                if (old[3 + j] > out[3 + j]) {
                    out[1] |= KPGO_OVERFLOW;
                    out[bits + j / 64] |= UINT64_C(1) << (j % 64);
                }
            }
        }
    }
    keel_perf_counters_t perf;
    keel_perf_counters_snapshot(&perf);
    next->slow[0] = perf.chunk_slow_path_growth;
    next->slow[1] = perf.chunk_slow_path_oversized;
    next->slow[2] = perf.cold_err_allocs_total;
    next->slow[3] = perf.stackless_suspends;
    next->slow[4] = perf.stackless_fallbacks;
    next->checksum = kpgo_hash(kpgo_hash(KPGO_FNV, &seq, 8), &next->loss, size - 16);
    atomic_store_explicit(&next->sequence, seq, memory_order_release);
    atomic_store_explicit(&h->sequence, seq, memory_order_release);
    return kpgo_sync(m, final);
}

#if !defined(_MSC_VER)
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "signal notification needs lock-free atomic int");
#endif
static atomic_uint requested;
static atomic_bool stopping;

void kpgo_request_checkpoint(void) {
    atomic_store_explicit(&requested, 1, memory_order_relaxed);
}

static uint32_t period;

#ifdef _WIN32
static HANDLE thread;
static DWORD WINAPI timer(void *arg)
#else
static pthread_t thread;
static void *timer(void *arg)
#endif
{
    kpgo_mapping *m = arg;
    while (!atomic_load(&stopping)) {
        // Bound shutdown latency even with a long configured interval.
        for (uint32_t left = period; left; ) {
            uint32_t ms = left < 20 ? left : 20;
#ifdef _WIN32
            Sleep(ms);
#else
            struct timespec delay = {0, (long)ms * 1000000};
            nanosleep(&delay, NULL);
#endif
            if (atomic_load(&stopping)) return 0;
            if (atomic_exchange_explicit(&requested, 0, memory_order_relaxed)) break;
            left -= ms;
        }
        if (!kpgo_checkpoint(m, false)) atomic_store(&m->header->lost, KPGO_LOSS);
    }
    return 0;
}

bool kpgo_timer_start(kpgo_mapping *m, uint32_t interval) {
    period = interval ? interval : 1000;
    atomic_store(&requested, 0);
    atomic_store(&stopping, false);
#ifdef _WIN32
    thread = CreateThread(NULL, 0, timer, m, 0, NULL);
    return thread != NULL;
#else
    return pthread_create(&thread, NULL, timer, m) == 0;
#endif
}

void kpgo_timer_stop(void) {
    atomic_store(&stopping, true);
#ifdef _WIN32
    WaitForSingleObject(thread, INFINITE);
    CloseHandle(thread);
#else
    pthread_join(thread, NULL);
#endif
}
