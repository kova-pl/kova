// Build this same translation unit against both runtime archives. Only use
// public calls present at 57ce2fa88. Arguments are workers, warmup, seconds.
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_stackless.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

#define SECOND UINT64_C(1000000000)

typedef struct {
    keel_coro_frame_hdr_t frame;
    uint64_t start, end, batches, checksum;
} probe_t;

static int32_t poll_cpu(keel_coro_frame_hdr_t *h, keel_task_ctx_t *ctx) {
    probe_t *p = (void *)h;
    uint64_t now = keel_monotonic_now_ns();
    if (now >= p->end) return KEEL_POLL_READY;
    uint64_t x = p->checksum;
    for (unsigned i = 0; i < 4096; ++i) x = x * UINT64_C(6364136223846793005) + 1;
    p->checksum = x;
    if (now >= p->start) ++p->batches;
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
}

static keel_coro_frame_hdr_t *init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)out;
    keel_coro_frame_link(ctx, arg, poll_cpu, NULL, "rt053.l0", sizeof(probe_t), 0);
    return arg;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    unsigned workers = atoi(argv[1]), warmup = atoi(argv[2]), seconds = atoi(argv[3]);
    if (!workers || workers > 256 || warmup > 120 || !seconds || seconds > 120) return 2;
    unsigned count = 11 * workers;
    keel_sl_sched_t *sl = keel_sl_sched_create(workers, count);
    probe_t *probes = calloc(count, sizeof(*probes));
    if (!sl || !probes) return 1;
    uint64_t start = keel_monotonic_now_ns() + 50000000 + warmup * SECOND;
    uint64_t end = start + seconds * SECOND;
    for (unsigned i = 0; i < count; ++i) {
        probes[i].start = start;
        probes[i].end = end;
        if (keel_sl_sched_spawn_frame(sl, init, probes+i, NULL)) return 1;
    }
    if (!keel_sl_sched_wait_idle(sl, end + 10*SECOND)) return 1;
    keel_sl_sched_destroy(sl);
    uint64_t batches = 0, checksum = 0;
    for (unsigned i = 0; i < count; ++i) {
        batches += probes[i].batches;
        checksum ^= probes[i].checksum;
    }
    free(probes);
    printf("{\"revision\":\"%s\",\"workers\":%u,\"warmup\":%u,\"seconds\":%u,"
           "\"checksum\":%" PRIu64 ",\"batches_s\":%.3f}\n",
           RT053_REVISION, workers, warmup, seconds, checksum, (double)batches / seconds);
    return 0;
}
