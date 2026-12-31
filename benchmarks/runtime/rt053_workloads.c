#include "rt053_workloads.h"
#include "rt_sched_credit.h"
#include <inttypes.h>
#include <string.h>

extern keel_sl_sched_t *kova_sl_attach(keel_ws_sched_t *, size_t);
extern void *kova_sl_sched_reg_acquire(uintptr_t, void **);
extern void kova_sl_sched_reg_release(void *);
extern bool kova_rg_bind_current(uint64_t, uint64_t);

typedef struct {
    keel_coro_frame_hdr_t frame;
    kova_resource_group_handle_t group;
    stream_t *stream;
    uint64_t cpu[MAX_SECONDS], units, checksum;
    int64_t id;
    bool receiver, started, waiting;
} actor_t;

static int32_t receive(actor_t *a) {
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
        REQUIRE(!e->resumed);
        e->resumed = keel_monotonic_now_ns();
    }
}

static int32_t poll_actor(keel_coro_frame_hdr_t *frame, keel_task_ctx_t *ctx) {
    actor_t *a = (void *)frame;
    if (!a->started) {
        if (a->group.id) REQUIRE(kova_rg_bind_current(a->group.id, a->group.generation));
        a->started = true;
    }
    if (a->receiver) return receive(a);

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

static void report_cpu(actor_t *actors, unsigned seconds) {
    uint64_t total = 0, checksum = 0;
    for (unsigned i = 0; i < ACTORS; ++i) {
        total += actors[i].units;
        checksum ^= actors[i].checksum;
    }
    printf(",\"checksum\":%" PRIu64 ",\"batches_s\":%.3f,\"jain\":[", checksum,
           (double)total / seconds);
    for (unsigned w = 0; w < seconds; ++w) {
        double sum = 0, squares = 0;
        for (unsigned i = 0; i < ACTORS; ++i) {
            double x = actors[i].cpu[w];
            sum += x;
            squares += x * x;
        }
        REQUIRE(squares > 0);
        printf("%s%.9f", w ? "," : "", sum * sum / (ACTORS * squares));
    }
    printf("]");
}

void workload(const char *name, unsigned rate, unsigned warmup, unsigned seconds) {
    bool interactive = !strcmp(name, "interactive"), managed = strcmp(name, "l0") != 0;
    keel_ws_sched_t *pool = keel_ws_sched_create(1, ACTORS);
    REQUIRE(pool);
    keel_sl_sched_t *sl = kova_sl_attach(pool, ACTORS);
    REQUIRE(sl);
    stream_t stream = {.worker = pool->ready.workers, .seconds = seconds,
                       .warmup = warmup, .rate = rate};
    if (interactive) {
        stream.events = calloc((seconds + warmup) * rate, sizeof(event_t));
        stream.channel = keel_mpmc_chan_create(64);
        REQUIRE(stream.events && stream.channel);
    }
    kova_resource_group_config_t cfg = {.weight = 1024, .max_parallelism = 1,
        .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
    kova_resource_group_handle_t root = {0};
    actor_t actors[ACTORS] = {0};
    if (managed) {
        void *raw;
        void *pin = kova_sl_sched_reg_acquire((uintptr_t)sl, &raw);
        REQUIRE(pin && raw && !kova_rg_create(raw, 0, 0, &cfg, &root));
        for (unsigned i = 0; i < ACTORS; ++i)
            REQUIRE(!kova_rg_create(raw, root.id, root.generation, &cfg, &actors[i].group));
        kova_sl_sched_reg_release(pin);
    }
    stream.start = keel_monotonic_now_ns() + 50000000;
    for (unsigned i = 0; i < ACTORS; ++i) {
        actors[i].stream = &stream;
        actors[i].receiver = interactive && !i;
        REQUIRE(!keel_sl_sched_spawn_frame(sl, init, &actors[i], NULL));
    }
    if (interactive) {
        keel_os_thread_t producer;
        REQUIRE(keel_os_thread_start(&producer, generate, &stream));
        keel_os_thread_join(producer);
    }
    uint64_t limit = stream.start + (warmup + seconds + 10) * SECOND;
    REQUIRE(keel_sl_sched_wait_idle(sl, limit));
    if (interactive) {
        while (atomic_load(&stream.reclaimed) != stream.armed) {
            REQUIRE(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
    }
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
    printf("{\"workload\":\"%s\",\"seconds\":%u,\"warmup\":%u,\"rate\":%u", name,
           seconds, warmup, rate);
    if (interactive) {
        for (unsigned i = 1; i < ACTORS; ++i)
            for (unsigned w = 0; w < seconds; ++w) REQUIRE(actors[i].cpu[w]);
        report_stream(&stream);
        keel_mpmc_chan_destroy(stream.channel);
        free(stream.events);
    } else report_cpu(actors, seconds);
    puts("}");
    if (managed) {
        for (unsigned i = 0; i < ACTORS; ++i)
            kova_rg_release(actors[i].group.id, actors[i].group.generation);
        kova_rg_release(root.id, root.generation);
    }
}
