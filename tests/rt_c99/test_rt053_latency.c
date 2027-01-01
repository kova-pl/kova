#include "rt053_fixture.h"
#include "rt_latency.h"
#include "rt_sched_internal.h"
#undef NDEBUG
#include <assert.h>
#include <string.h>

static kova_latency_snapshot_t totals;
static atomic_bool start;
static atomic_uint done;

static void produce(void* arg) {
    kova_worker_diag_t* d = arg;
    while (!atomic_load(&start)) keel_wait_spin_yield();
    for (unsigned n = 0; n < 10000; ++n) {
        kova_latency_sample_t* s = kova_latency_begin(d, 8, 10, n);
        assert(s);
        for (unsigned j = 0; j < 8; ++j) kova_latency_stamp(s, j, 10 * j);
        assert(atomic_load_explicit(&s->valid_mask, memory_order_relaxed) == UINT8_MAX);
        kova_latency_finish(s, true);
    }
    atomic_fetch_add(&done, 1);
}

int main(void) {
    assert(!kova_latency_bin(0) && kova_latency_bin(1) == 1);
    assert(kova_latency_bin(2) == 9 && kova_latency_bin(15) == 32);
    assert(kova_latency_bin(UINT64_MAX) == 255);
    for (uint64_t n = 1; n < UINT64_C(1) << 34; n += 1 + n / 64) {
        unsigned i = kova_latency_bin(n);
        assert(kova_latency_upper(i - 1) < n && n <= kova_latency_upper(i));
    }

    kova_worker_diag_t* d = kova_latency_create(12);
    assert(d && !kova_latency_begin(d, 1, 0, 0));
    assert(!kova_latency_configure(d, 21) && !kova_latency_configure(d, 32));
    assert(kova_latency_configure(d, UINT32_MAX));
    assert(kova_latency_snapshot(d, &totals, false) && !totals.samples);
#ifdef KOVA_RT_TEST_HOOKS
    assert(!kova_latency_has_storage(d));
#endif
    assert(kova_latency_configure(d, 2));
#ifdef KOVA_RT_TEST_HOOKS
    assert(kova_latency_has_storage(d));
#endif
    for (unsigned n = 0; n < 3; ++n) assert(!kova_latency_begin(d, 1, 0, n));
    kova_latency_sample_t* s = kova_latency_begin(d, 1, 42, 17);
    assert(s && s->owner == 12 && s->task_id == 42 && s->generation == 17);
    rt053_clock_set(100);
    rt053_stamp(s, KOVA_T0_ARRIVAL);
    rt053_clock_set(99);
    rt053_stamp(s, KOVA_T1_OBSERVED);
    rt053_clock_set(200);
    rt053_stamp(s, KOVA_T7_RESUMED);
    kova_latency_finish(s, true);
    assert(kova_latency_snapshot(d, &totals, false));
    assert(totals.samples == 1 && totals.clock_errors == 1);
    assert(totals.bins[0][KOVA_LAT_INTERNAL][kova_latency_bin(101)] == 1);
    for (unsigned i = 0; i < 256; ++i) assert(!totals.bins[0][KOVA_LAT_QUEUE][i]);

    assert(kova_latency_configure(d, 0));
    kova_latency_sample_t* held[KOVA_LATENCY_SLOTS];
    for (unsigned i = 0; i < KOVA_LATENCY_SLOTS; ++i) {
        held[i] = kova_latency_begin(d, 3, i, 1);
        assert(held[i] && !held[i]->valid_mask);
    }
    assert(!kova_latency_begin(d, 3, 1, 2));
    for (unsigned i = 0; i < KOVA_LATENCY_SLOTS; ++i) kova_latency_finish(held[i], false);
    assert(kova_latency_snapshot(d, &totals, true));
    assert(totals.samples == 2 && totals.dropped == 1 && totals.clock_errors == 2);
    memset(&totals, 0, sizeof(totals));

    keel_os_thread_t threads[4];
    for (unsigned i = 0; i < 4; ++i) assert(keel_os_thread_start(&threads[i], produce, d));
    atomic_store(&start, true);
    do {
        assert(kova_latency_snapshot(d, &totals, true));
        assert(totals.bins[7][KOVA_LAT_QUEUE][kova_latency_bin(10)] == totals.samples);
    } while (atomic_load(&done) != 4);
    for (unsigned i = 0; i < 4; ++i) keel_os_thread_join(threads[i]);
    assert(kova_latency_snapshot(d, &totals, true));
    assert(totals.samples == 40000 && !totals.dropped && !totals.clock_errors);
    for (unsigned m = 0; m < 9; ++m) {
        unsigned duration = m < 7 ? 10 : m == 7 ? 60 : 70;
        assert(totals.bins[7][m][kova_latency_bin(duration)] == totals.samples);
    }
    s = kova_latency_begin(d, 1, 42, 18);
    assert(s && kova_latency_configure(d, UINT32_MAX));
    assert(!kova_latency_begin(d, 1, 42, 19));
    assert(kova_latency_snapshot(d, &totals, true) && totals.samples == 40000);
    kova_latency_release(d);
    kova_latency_finish(s, true); // Last reference survives worker teardown.

    // Disabled snapshot(reset=true) must clear previously committed samples so
    // re-enabling starts from an empty histogram.
    d = kova_latency_create(13);
    assert(d && kova_latency_configure(d, 0));
    s = kova_latency_begin(d, 2, 7, 1);
    assert(s);
    kova_latency_stamp(s, KOVA_T0_ARRIVAL, 100);
    kova_latency_stamp(s, KOVA_T1_OBSERVED, 125);
    kova_latency_finish(s, true);
    assert(kova_latency_configure(d, UINT32_MAX));
    memset(&totals, 0, sizeof(totals));
    assert(kova_latency_snapshot(d, &totals, true));
    assert(!totals.samples && !totals.bins[1][KOVA_LAT_QUEUE][kova_latency_bin(25)]);
    assert(kova_latency_configure(d, 0));
    memset(&totals, 0, sizeof(totals));
    assert(kova_latency_snapshot(d, &totals, true));
    assert(!totals.samples && !totals.bins[1][KOVA_LAT_QUEUE][kova_latency_bin(25)]);
    kova_latency_release(d);
    return 0;
}
