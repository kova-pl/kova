#include "rt053_workloads.h"
#include <inttypes.h>

// The array index is the immutable event ID. Neither a late issue nor a
// rejected send moves the next arrival. Only receivers write return times.
void generate(void *arg) {
    stream_t *s = arg;
    unsigned count = (s->warmup + s->seconds) * s->rate;
    for (unsigned i = 0; i < count; ++i) {
        event_t *e = &s->events[i];
        e->scheduled = s->start + i * SECOND / s->rate;
        do {
            e->issued = keel_monotonic_now_ns();
        } while (e->issued < e->scheduled);
        e->sent = keel_mpmc_chan_try_send(s->channel, i);
    }
    keel_mpmc_chan_close(s->channel);
}

static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static void quantiles(const char *name, uint64_t *values, size_t count) {
    if (!count) {
        printf(",\"%s\":null", name);
        return;
    }
    qsort(values, count, sizeof(*values), compare);
    printf(",\"%s\":[%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]", name,
           values[(count * 500 - 1) / 1000], values[(count * 990 - 1) / 1000],
           values[(count * 999 - 1) / 1000]);
}

void report_stream(const stream_t *s) {
    const size_t n = s->rate * s->seconds;
    const uint64_t end = s->start + (s->warmup + s->seconds) * SECOND;
    uint64_t *data = calloc(8 * n, sizeof(*data));
    REQUIRE(data);
    size_t sent = 0, channels = 0, timers = 0, late = 0, early = 0, drained = 0;
    for (size_t i = 0; i < n; ++i) {
        event_t *e = &s->events[i + s->warmup * s->rate];
        data[i] = e->issued - e->scheduled;
        late += data[i] >= SECOND / s->rate;
        if (!e->sent) continue;
        REQUIRE(e->received >= e->issued);
        data[n + sent++] = e->received - e->scheduled;
        if (e->channel_return) {
            REQUIRE(e->matched && e->channel_return >= e->settled && e->settled >= e->matched);
            data[2*n + channels] = e->channel_return - e->matched;
            data[3*n + channels++] = e->channel_return - e->settled;
        }
        if (e->timer_return) {
            REQUIRE(e->deadline && e->fired && e->timer_return >= e->fired);
            if (e->fired < e->deadline || e->timer_return < e->deadline) {
                ++early;
                continue;
            }
            data[4*n + timers] = e->fired - e->deadline;
            data[5*n + timers] = e->timer_return - e->fired;
            data[6*n + timers] = e->timer_return - e->deadline;
            data[7*n + timers++] = e->timer_return - e->scheduled;
        }
        uint64_t completed = s->timer_us ? e->timer_return : e->received;
        if (completed && completed <= end) ++drained;
    }
    printf(",\"offered\":%zu,\"late_period\":%zu,\"channel_rejected\":%zu,"
           "\"channel_samples\":%zu,\"timer_samples\":%zu,\"early\":%zu,"
           "\"completed_in_window\":%zu", n, late, n - sent, channels, timers, early, drained);
    quantiles("producer_ns", data, n);
    quantiles("external_ns", data + n, sent);
    quantiles("channel_internal_ns", data + 2*n, channels);
    quantiles("settlement_resume_ns", data + 3*n, channels);
    quantiles("firing_ns", data + 4*n, timers);
    quantiles("timer_internal_ns", data + 5*n, timers);
    quantiles("timer_resume_ns", data + 6*n, timers);
    quantiles("timer_external_ns", data + 7*n, timers);
    free(data);
}
