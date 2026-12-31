#include "rt053_workloads.h"
#include <string.h>

static unsigned number(const char *s, unsigned max) {
    char *end;
    unsigned long value = strtoul(s, &end, 10);
    REQUIRE(*s && !*end && value <= max);
    return (unsigned)value;
}

int main(int argc, char **argv) {
    unsigned seconds = 5, warmup = 1, rate = 20000, workers = 1, timer_us = 250;
    const char *name = "interactive";
    for (int i = 1; i < argc; ++i) {
        const char *key = argv[i];
        if (!strcmp(key, "--json")) continue;
        REQUIRE(++i < argc);
        if (!strcmp(key, "--workload")) name = argv[i];
        else if (!strcmp(key, "--seconds")) seconds = number(argv[i], MAX_SECONDS);
        else if (!strcmp(key, "--warmup-seconds")) warmup = number(argv[i], MAX_SECONDS);
        else if (!strcmp(key, "--rate")) rate = number(argv[i], 1000000);
        else if (!strcmp(key, "--workers")) workers = number(argv[i], 256);
        else if (!strcmp(key, "--timer-us")) timer_us = number(argv[i], 100000);
        else if (!strcmp(key, "--arrival")) REQUIRE(!strcmp(argv[i], "fixed"));
        else return 2;
    }
    REQUIRE(workers && seconds && rate && timer_us && (seconds + warmup) * rate <= 10000000);
    REQUIRE(!strcmp(name, "interactive") || !strcmp(name, "timer") ||
            !strcmp(name, "groups_1_2_4") || !strcmp(name, "mixed_431") ||
            !strcmp(name, "l0") || !strcmp(name, "l1"));
    workload(name, rate, warmup, seconds, workers, timer_us);
}
