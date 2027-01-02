#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <time.h>
#else
#include <windows.h>
#endif
#include <kova/runtime/kova_obs_v3.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

static uint64_t export_now_ns(bool wall) {
#ifdef _WIN32
    if (wall) {
        FILETIME ft;
        GetSystemTimePreciseAsFileTime(&ft);
        uint64_t t = ((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime;
        if (t < 116444736000000000ull) return 0;
        t -= 116444736000000000ull;
        return t <= UINT64_MAX / 100 ? t * 100 : 0;
    }
    LARGE_INTEGER counter, frequency;
    if (!QueryPerformanceCounter(&counter) || !QueryPerformanceFrequency(&frequency) ||
        counter.QuadPart < 0 || frequency.QuadPart <= 0) return 0;
    uint64_t ticks = (uint64_t)counter.QuadPart, hz = (uint64_t)frequency.QuadPart;
    uint64_t seconds = ticks / hz;
    uint64_t ns = (uint64_t)((long double)(ticks % hz) * 1000000000 / hz);
#else
    struct timespec ts;
    if (clock_gettime(wall ? CLOCK_REALTIME : CLOCK_MONOTONIC, &ts) || ts.tv_sec < 0) return 0;
    uint64_t seconds = (uint64_t)ts.tv_sec, ns = (uint64_t)ts.tv_nsec;
#endif
    return seconds <= (UINT64_MAX - ns) / 1000000000 ? seconds * 1000000000 + ns : 0;
}

static bool export_translate(const ClockDomainCalibration *c, uint64_t mono, uint64_t *unix_ns) {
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

static bool export_clock_convert(const ClockDomainCalibration *c, uint64_t generation, uint64_t mono,
                                 uint64_t *unix_ns, uint64_t *uncertainty) {
    uint64_t value;
    if (!uncertainty || !unix_ns || !export_translate(c, mono, &value) ||
        generation != c->discontinuity_gen) return false;
    uint64_t distance = mono > c->anchor_mono_ns ? mono - c->anchor_mono_ns : c->anchor_mono_ns - mono;
    if (distance > UINT64_C(10000000000)) return false;
    uint64_t drift = (distance + 9999) / 10000;
    if (drift > UINT64_MAX - c->uncertainty_ns) return false;
    *uncertainty = c->uncertainty_ns + drift;
    *unix_ns = value;
    return true;
}

static bool export_clock_step(const ClockDomainCalibration *old, const ClockDomainCalibration *sample) {
    uint64_t predicted;
    if (sample->anchor_mono_ns < old->anchor_mono_ns ||
        !export_translate(old, sample->anchor_mono_ns, &predicted)) return true;
    uint64_t actual = sample->anchor_unix_ns;
    uint64_t diff = actual > predicted ? actual - predicted : predicted - actual;
    if (sample->uncertainty_ns > UINT64_MAX / 8 ||
        old->uncertainty_ns > UINT64_MAX / 8 - sample->uncertainty_ns) return false;
    return diff > 100000000 && diff > 8 * (old->uncertainty_ns + sample->uncertainty_ns);
}

static ClockDomainCalibration export_calibrate(void) {
    ClockDomainCalibration best = {0};
    uint64_t resolution = 100;
#ifndef _WIN32
    struct timespec res;
    if (!clock_getres(CLOCK_REALTIME, &res))
        resolution = (uint64_t)res.tv_sec * 1000000000 + res.tv_nsec;
#endif
    for (unsigned i = 0; i < 5; ++i) {
        uint64_t m0 = export_now_ns(false);
        uint64_t wall = export_now_ns(true);
        uint64_t m1 = export_now_ns(false);
        if (!m0 || m1 < m0 || !wall) continue;
        uint64_t u = (m1 - m0 + 1) / 2 + resolution;
        if (!best.anchor_mono_ns || u < best.uncertainty_ns)
            best = (ClockDomainCalibration){m0 + (m1 - m0) / 2, wall, u, 0};
    }
    return best;
}

// Sink-local state: calibration followed by the first trusted tick of
// this generation. Pure helper so `--obs=off` builds never need the collector pool.
void kova_obs_export_clock_refresh(uintptr_t address) {
    uint64_t *words = (uint64_t *)address;
    ClockDomainCalibration previous;
    memcpy(&previous, words, sizeof(previous));
    ClockDomainCalibration sample = export_calibrate();
    if (!previous.anchor_mono_ns || !sample.anchor_mono_ns || export_clock_step(&previous, &sample)) {
        words[4] = sample.anchor_mono_ns;
        sample.discontinuity_gen = previous.discontinuity_gen + 1;
    } else sample.discontinuity_gen = previous.discontinuity_gen;
    memcpy(words, &sample, sizeof(sample));
}

uint64_t kova_obs_export_clock_unix(uintptr_t address, uint64_t mono) {
    const uint64_t *words = (const uint64_t *)address;
    ClockDomainCalibration c;
    memcpy(&c, words, sizeof(c));
    uint64_t value, uncertainty;
    if (mono < words[4] || !export_clock_convert(&c, c.discontinuity_gen, mono, &value, &uncertainty))
        return 0;
    return value;
}
