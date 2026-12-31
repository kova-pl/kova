#include "rt053_workloads.h"
#include "rt_sched_credit.h"
#include <inttypes.h>
#include <string.h>

extern keel_sl_sched_t *kova_sl_attach(keel_ws_sched_t *, size_t);
extern void *kova_sl_sched_reg_acquire(uintptr_t, void **);
extern void kova_sl_sched_reg_release(void *);
extern bool kova_rg_bind_current(uint64_t, uint64_t);

extern bool kova_sched_set_priority(uint64_t, uint8_t);

typedef struct {
    keel_coro_frame_hdr_t frame;
    kova_resource_group_handle_t group;
    stream_t *stream;
    uint64_t cpu[MAX_SECONDS], units, checksum;
    int64_t id;
    unsigned lane;
    bool receiver, started, waiting, sleeping;
} actor_t;

// The runtime copies the receive ID before retiring the sample. Both
// callbacks run on the continuation owner, even after worker migration.
static void record(void *frame, const kova_latency_sample_t *sample) {
    actor_t *a = frame;
    if (sample->source != KOVA_COMPLETION_CHANNEL && sample->source != KOVA_COMPLETION_TIMER)
        return;
    REQUIRE(a && a->receiver && (sample->valid_mask & 0x83) == 0x83);
    REQUIRE(a->id >= 0 && (uint64_t)a->id < (a->stream->seconds + a->stream->warmup) * a->stream->rate);
    event_t *e = &a->stream->events[a->id];
    if (sample->source == KOVA_COMPLETION_TIMER) {
        REQUIRE(a->sleeping && !e->timer_return);
        e->deadline = sample->t[KOVA_T0_ARRIVAL];
        e->fired = sample->t[KOVA_T1_OBSERVED];
        e->timer_return = sample->t[KOVA_T7_RESUMED];
    } else {
        REQUIRE((sample->valid_mask & 4) && !e->channel_return);
        e->matched = sample->t[KOVA_T1_OBSERVED];
        e->settled = sample->t[KOVA_T2_SETTLED];
        e->channel_return = sample->t[KOVA_T7_RESUMED];
    }
}

static int32_t receive(actor_t *a, keel_task_ctx_t *ctx) {
    a->sleeping = false;
    stream_t *s = a->stream;
    for (;;) {
        if (!a->waiting) {
            int rc = keel_sl_chan_recv_arm((intptr_t)s->channel, (intptr_t)&a->id);
            if (rc == KEEL_SL_PENDING) {
                a->waiting = true;
                return KEEL_POLL_PENDING;
            }
            REQUIRE(rc == 0);
        }
        a->waiting = false;
        if (keel_sl_last_status() == KEEL_WAIT_CLOSED) return KEEL_POLL_READY;
        REQUIRE(keel_sl_last_status() == KEEL_WAIT_OK);
        REQUIRE(a->id >= 0 && (uint64_t)a->id < (s->seconds + s->warmup) * s->rate);
        event_t *e = &s->events[a->id];
        REQUIRE(!e->received);
        e->received = keel_monotonic_now_ns();
        if (s->timer_us) {
            a->sleeping = true;
            return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER,
                                       e->received + s->timer_us * 1000ULL, NULL, NULL);
        }
    }
}

static int32_t poll_actor(keel_coro_frame_hdr_t *frame, keel_task_ctx_t *ctx) {
    actor_t *a = (void *)frame;
    if (!a->started) {
        if (a->group.id) REQUIRE(kova_rg_bind_current(a->group.id, a->group.generation));
        if (a->lane) REQUIRE(kova_sched_set_priority(0, a->lane));
        a->started = true;
    }
    if (a->receiver) return receive(a, ctx);

    stream_t *s = a->stream;
    uint64_t start = s->start + s->warmup * SECOND;
    uint64_t now = keel_monotonic_now_ns();
    if (now >= start + s->seconds * SECOND) return KEEL_POLL_READY;

    // An identical bounded batch per cooperative turn on both paths.
    uint64_t begin = kova_credit_thread_cpu_ns();
    uint64_t x = a->checksum;
    for (unsigned i = 0; i < 4096; ++i) x = x * UINT64_C(6364136223846793005) + 1;
    a->checksum = x;
    uint64_t end = kova_credit_thread_cpu_ns();
    REQUIRE(end != UINT64_MAX && end >= begin);
    if (now >= start) {
        a->cpu[(now - start) / SECOND] += end - begin;
        ++a->units;
    }
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
}

static keel_coro_frame_hdr_t *init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)out;
    actor_t *a = arg;
    keel_coro_frame_link(ctx, &a->frame, poll_actor, NULL, "rt053.bench", sizeof(*a), 0);
    return &a->frame;
}

static void report_cpu(actor_t *actors, unsigned workers, unsigned groups,
                       const unsigned *weights, unsigned seconds) {
    uint64_t total = 0, checksum = 0;
    for (unsigned i = 0; i < workers * groups; ++i) {
        total += actors[i].units;
        checksum ^= actors[i].checksum;
    }
    printf(",\"checksum\":%" PRIu64 ",\"batches_s\":%.3f,\"weights\":[", checksum,
           (double)total / seconds);
    for (unsigned i = 0; i < groups; ++i) printf("%s%u", i ? "," : "", weights[i]);
    printf("],\"cpu_ns\":[");
    for (unsigned w = 0; w < seconds; ++w) {
        printf("%s[", w ? "," : "");
        for (unsigned i = 0; i < groups; ++i) {
            uint64_t cpu = 0;
            for (unsigned j = 0; j < workers; ++j) cpu += actors[j * groups + i].cpu[w];
            printf("%s%" PRIu64, i ? "," : "", cpu);
        }
        printf("]");
    }
    printf("]");
}

void workload(const char *name, unsigned rate, unsigned warmup, unsigned seconds,
              unsigned workers, unsigned timer_us) {
    bool timer = !strcmp(name, "timer");
    bool interactive = timer || !strcmp(name, "interactive");
    bool managed = strcmp(name, "l0") != 0;
    bool mixed = !strcmp(name, "mixed_431");
    bool weighted = !strcmp(name, "groups_1_2_4");
    unsigned groups = weighted || mixed ? 3 : GROUPS;
    unsigned weights[GROUPS];
    const unsigned priority[] = {1, 0, 2}, shares[] = {4, 3, 1};
    for (unsigned i = 0; i < groups; ++i)
        weights[i] = mixed ? shares[i] : weighted ? 1u << i : 1;
    unsigned cpu = (interactive ? HOGS : groups) * workers;
    // Several concurrent sleeps per worker allow the producer to keep
    // issuing while earlier deadlines are outstanding.
    unsigned receivers = timer ? (workers < 8 ? workers * 16 : 128) : interactive ? workers : 0;
    unsigned count = cpu + receivers;
    keel_ws_sched_t *pool = keel_ws_sched_create(workers, count);
    REQUIRE(pool);
    keel_sl_sched_t *sl = kova_sl_attach(pool, count);
    REQUIRE(sl);
    stream_t stream = {.seconds = seconds, .warmup = warmup, .rate = rate,
                       .timer_us = timer ? timer_us : 0};
    if (interactive) {
        stream.events = calloc((seconds + warmup) * rate, sizeof(event_t));
        stream.channel = keel_mpmc_chan_create(64);
        REQUIRE(stream.events && stream.channel);
        for (unsigned i = 0; i < workers; ++i) {
            kova_worker_diag_t *d = kova_worker_latency(pool->ready.workers+i);
            kova_latency_observe(d, record);
            REQUIRE(kova_latency_configure(d, 0));
        }
    }
    kova_resource_group_config_t cfg = {.weight = 1024, .max_parallelism = workers,
        .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
    kova_resource_group_handle_t root = {0}, children[GROUPS] = {0};
    actor_t *actors = calloc(count, sizeof(*actors));
    REQUIRE(actors);
    if (managed) {
        void *raw;
        void *pin = kova_sl_sched_reg_acquire((uintptr_t)sl, &raw);
        REQUIRE(pin && raw && !kova_rg_create(raw, 0, 0, &cfg, &root));
        for (unsigned i = 0; i < (mixed ? 1 : groups); ++i) {
            if (weighted) cfg.weight = 1024 * weights[i];
            REQUIRE(!kova_rg_create(raw, root.id, root.generation, &cfg, &children[i]));
        }
        kova_sl_sched_reg_release(pin);
    }
    stream.start = keel_monotonic_now_ns() + 50000000;
    for (unsigned i = 0; i < count; ++i) {
        actor_t *a = &actors[i];
        a->stream = &stream;
        a->receiver = i >= cpu;
        unsigned group = interactive ? (a->receiver ? HOGS : i % HOGS) : i % groups;
        a->group = children[mixed ? 0 : group];
        if (mixed) a->lane = priority[group];
        REQUIRE(!keel_sl_sched_spawn_frame(sl, init, a, NULL));
    }
    if (interactive) {
        keel_os_thread_t producer;
        REQUIRE(keel_os_thread_start(&producer, generate, &stream));
        keel_os_thread_join(producer);
    }
    uint64_t limit = stream.start + (warmup + seconds + 10) * SECOND;
    REQUIRE(keel_sl_sched_wait_idle(sl, limit));
    keel_sl_sched_destroy(sl);
    printf("{\"workload\":\"%s\",\"workers\":%u,\"seconds\":%u,\"warmup\":%u,\"rate\":%u",
           name, workers, seconds, warmup, rate);
    if (interactive) {
        kova_latency_snapshot_t stats = {0};
        uint64_t rejected = 0;
        for (unsigned i = 0; i < workers; ++i) {
            ws_worker_t *w = pool->ready.workers+i;
            REQUIRE(kova_latency_snapshot(kova_worker_latency(w), &stats, true));
            rejected += w->precise.rejected;
        }
        unsigned gaps = 0;
        for (unsigned i = 0; i < cpu; ++i)
            for (unsigned w = 0; w < seconds; ++w) gaps += !actors[i].cpu[w];
        printf(",\"timer_us\":%u,\"precise\":%s,\"fallback\":%" PRIu64
               ",\"dropped\":%" PRIu64 ",\"clock_errors\":%" PRIu64 ",\"idle_hog_windows\":%u",
               stream.timer_us, kova_pal_timer_capability() == KOVA_NANOSECOND_WAIT ? "true" : "false",
               rejected, stats.dropped, stats.clock_errors, gaps);
        report_stream(&stream);
        keel_mpmc_chan_destroy(stream.channel);
        free(stream.events);
    } else report_cpu(actors, workers, groups, weights, seconds);
    puts("}");
    keel_ws_sched_destroy(pool);
    free(actors);
    if (managed) {
        for (unsigned i = 0; i < (mixed ? 1 : groups); ++i)
            kova_rg_release(children[i].id, children[i].generation);
        kova_rg_release(root.id, root.generation);
    }
}
