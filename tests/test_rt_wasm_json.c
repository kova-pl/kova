#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

const char* keel_json_format_f64(double value, int64_t address);

int main(void) {
    const struct { double input; const char* expected; } cases[] = {
        {NAN, "nan"}, {-NAN, "nan"}, {INFINITY, "inf"}, {-INFINITY, "-inf"},
        {-0.0, "-0"}, {42.5, "42.5"},
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        char buffer[32];
        const char* result = keel_json_format_f64(cases[i].input, (int64_t)(uintptr_t)buffer);
        if (result != buffer || strcmp(result, cases[i].expected) != 0) {
            fprintf(stderr, "expected %s, got %s\n", cases[i].expected, result);
            return 1;
        }
    }
    return 0;
}
