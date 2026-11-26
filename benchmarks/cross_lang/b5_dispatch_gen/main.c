#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

enum { iterations = 5000000 };
typedef uint64_t (*Step)(uint64_t, uint64_t);

static uint64_t advance(uint64_t value, uint64_t index, uint64_t salt) {
    return ((value ^ (value >> 7)) * 33 + index + salt) & 0x7fffffff;
}
static uint64_t low(uint64_t value, uint64_t index) { return advance(value, index, 19); }
static uint64_t high(uint64_t value, uint64_t index) { return advance(value, index, 43); }

__attribute__((noinline))
static uint64_t dynamic(Step step, uint64_t seed) {
    uint64_t acc = seed;
    for (uint64_t i = 0; i < iterations; ++i) acc = step(acc, i);
    return acc;
}

static uint64_t direct(uint64_t seed) {
    uint64_t acc = seed;
    if (seed % 2 == 0) {
        for (uint64_t i = 0; i < iterations; ++i) acc = low(acc, i);
    } else {
        for (uint64_t i = 0; i < iterations; ++i) acc = high(acc, i);
    }
    return acc;
}

typedef struct { uint64_t cursor; } Indices;
static bool next(Indices *indices, uint64_t *out) {
    if (indices->cursor == iterations) return false;
    *out = indices->cursor++;
    return true;
}

static uint64_t generated(uint64_t seed, uint64_t salt) {
    uint64_t acc = seed, i;
    Indices indices = {0};
    while (next(&indices, &i)) acc = advance(acc, i, salt);
    return acc;
}

static uint64_t plain(uint64_t seed, uint64_t salt) {
    uint64_t acc = seed, i = 0;
    while (i < iterations) {
        acc = advance(acc, i, salt);
        ++i;
    }
    return acc;
}

static uint64_t now(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }

static void emit(const char *name, uint64_t start, uint64_t value) {
    printf("%s %" PRIu64 " %" PRIu64 "\n", name, now()-start, value);
}

int main(void) {
    const int input = getchar();
    if (input == EOF) return 1;
    const uint64_t seed = (uint64_t)input;
    const uint64_t salt = seed % 2 == 0 ? 19 : 43;
    uint64_t start = now(), value = dynamic(seed % 2 == 0 ? low : high, seed);
    emit("dynamic", start, value);
    start = now();
    const uint64_t d = direct(seed);
    emit("direct", start, d);
    start = now();
    const uint64_t g = generated(seed, salt);
    emit("generator", start, g);
    start = now();
    const uint64_t p = plain(seed, salt);
    emit("plain", start, p);
    return value != d || d != g || g != p;
}
