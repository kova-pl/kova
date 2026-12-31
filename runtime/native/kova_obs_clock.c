#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <time.h>
#else
#include <windows.h>
#endif
#include "kova_obs_internal.h"
#include <string.h>

static bool translate(const ClockDomainCalibration *c, uint64_t mono, uint64_t *unix_ns) {
    if (!c || !mono || !c->anchor_mono_ns || !c->anchor_unix_ns || !unix_ns) return false;
    if (mono >= c->anchor_mono_ns) {
        uint64_t delta = mono - c->anchor_mono_ns;
        if (delta > UINT64_MAX - c->anchor_unix_ns) return false;
        *unix_ns = c->anchor_unix_ns + delta;
    } else {
        uint64_t delta = c->anchor_mono_ns - mono;
        if (delta > c->anchor_unix_ns) return false;
        *unix_ns = c->anchor_unix_ns - delta;
    }
    return true;
}

bool kova_obs_clock_convert(const ClockDomainCalibration *c, uint64_t generation, uint64_t mono,
                            uint64_t *unix_ns, uint64_t *uncertainty) {
    uint64_t value;
    if (!uncertainty || !unix_ns || !translate(c, mono, &value) || generation != c->discontinuity_gen)
        return false;
    uint64_t distance = mono > c->anchor_mono_ns ? mono - c->anchor_mono_ns : c->anchor_mono_ns - mono;
    if (distance > UINT64_C(10000000000)) return false;
    uint64_t drift = (distance + 9999) / 10000;
    if (drift > UINT64_MAX - c->uncertainty_ns) return false;
    *uncertainty = c->uncertainty_ns + drift;
    *unix_ns = value;
    return true;
}

bool obs_clock_step(const ClockDomainCalibration *old, const ClockDomainCalibration *sample) {
    uint64_t predicted;
    if (sample->anchor_mono_ns < old->anchor_mono_ns ||
        !translate(old, sample->anchor_mono_ns, &predicted)) return true;
    uint64_t actual = sample->anchor_unix_ns;
    uint64_t diff = actual > predicted ? actual - predicted : predicted - actual;
    if (sample->uncertainty_ns > UINT64_MAX / 8 ||
        old->uncertainty_ns > UINT64_MAX / 8 - sample->uncertainty_ns) return false;
    return diff > 100000000 && diff > 8 * (old->uncertainty_ns + sample->uncertainty_ns);
}

ClockDomainCalibration obs_calibrate(void) {
    ClockDomainCalibration best = {0};
    uint64_t resolution = 100;
#ifndef _WIN32
    struct timespec res;
    if (!clock_getres(CLOCK_REALTIME, &res))
        resolution = (uint64_t)res.tv_sec * 1000000000 + res.tv_nsec;
#endif
    for (unsigned i = 0; i < 5; ++i) {
        uint64_t m0 = kova_obs_mono_ns();
#ifdef _WIN32
        FILETIME ft;
        GetSystemTimePreciseAsFileTime(&ft);
        uint64_t wall = ((((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime) - 116444736000000000ull) * 100;
#else
        struct timespec ts;
        if (clock_gettime(CLOCK_REALTIME, &ts) || ts.tv_sec < 0) continue;
        uint64_t wall = (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
#endif
        uint64_t m1 = kova_obs_mono_ns();
        if (!m0 || m1 < m0 || !wall) continue;
        uint64_t u = (m1 - m0 + 1) / 2 + resolution;
        if (!best.anchor_mono_ns || u < best.uncertainty_ns)
            best = (ClockDomainCalibration){m0 + (m1 - m0)/2, wall, u, 0};
    }
    return best;
}

// Only the collector appends. Persistence reads a separate cut-time copy.
void obs_clock_update(void) {
    uint64_t now = kova_obs_mono_ns();
    if (now >= obs.last_sample && now - obs.last_sample < 1000000000) return;
    obs.last_sample = now;
    ClockDomainCalibration c = obs_calibrate();
    if (!c.anchor_mono_ns) return;
    if (obs.samples) {
        ClockDomainCalibration *old = &obs.history[obs.samples-1];
        c.discontinuity_gen = old->discontinuity_gen + obs_clock_step(old, &c);
    }
    if (obs.samples == 64) {
        memmove(obs.history, obs.history+1, 63 * sizeof(c));
        --obs.samples;
    }
    obs.history[obs.samples++] = c;
}
