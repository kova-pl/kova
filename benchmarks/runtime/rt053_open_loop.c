#include "rt053_workloads.h"
#include <inttypes.h>

static void reclaim(kova_tw_entry_t *entry, void *arg) {
    (void)entry;
    atomic_fetch_add(((event_t *)arg)->reclaimed, 1);
}

static void fire(kova_tw_entry_t *entry, void *arg) {
    (void)entry;
    ((event_t *)arg)->fired = keel_monotonic_now_ns();
}

// Dedicated external thread. Neither a late issue nor a full queue shifts
// the following arrival. The array index is the immutable event ID.
void generate(void *arg) {
    stream_t *s = arg;
    unsigned count = (s->warmup + s->seconds) * s->rate;
    for (unsigned i = 0; i < count; ++i) {
        event_t *e = &s->events[i];
        e->scheduled = s->start + i * SECOND / s->rate;
        e->timer.on_fire = fire;
        e->timer.arg = e;
        e->timer.on_reclaim = reclaim;
        e->reclaimed = &s->reclaimed;
        do {
            e->issued = keel_monotonic_now_ns();
        } while (e->issued < e->scheduled);
        e->sent = keel_mpmc_chan_try_send(s->channel, i);
        kova_precise_ticket_t ticket;
        uint64_t now = keel_monotonic_now_ns();
        e->timer_error = kova_precise_arm(s->worker, &e->timer, now + 250000, now, true, &ticket);
        if (!e->timer_error) ++s->armed;
    }
    keel_mpmc_chan_close(s->channel);
}

static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static void quantiles(const char *name, uint64_t *values, size_t count) {
    REQUIRE(count);
    qsort(values, count, sizeof(*values), compare);
    printf(",\"%s\":[%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]", name,
           values[(count * 500 - 1) / 1000], values[(count * 990 - 1) / 1000],
           values[(count * 999 - 1) / 1000]);
}

void report_stream(const stream_t *s) {
    size_t n = s->rate * s->seconds;
    uint64_t *data = calloc(4 * n, sizeof(*data));
    REQUIRE(data);
    size_t sent = 0, timers = 0, late = 0, early = 0;
    for (size_t i = 0; i < n; ++i) {
        event_t *e = &s->events[i + s->warmup * s->rate];
        data[i] = e->issued - e->scheduled;
        late += data[i] >= SECOND / s->rate;
        if (e->sent) {
            REQUIRE(e->resumed >= e->issued);
            data[n + sent] = e->resumed - e->issued;
            data[2 * n + sent++] = e->resumed - e->scheduled;
        }
        if (!e->timer_error) {
            REQUIRE(e->fired);
            if (e->fired < e->timer.deadline_ns) ++early;
            else data[3 * n + timers++] = e->fired - e->timer.deadline_ns;
        }
    }
    printf(",\"offered\":%zu,\"late_period\":%zu,\"channel_rejected\":%zu,"
           "\"timer_rejected\":%zu,\"early\":%zu", n, late, n - sent, n - timers - early, early);
    quantiles("producer_ns", data, n);
    quantiles("return_ns", data + n, sent);
    quantiles("external_ns", data + 2 * n, sent);
    quantiles("timer_ns", data + 3 * n, timers);
    free(data);
}
