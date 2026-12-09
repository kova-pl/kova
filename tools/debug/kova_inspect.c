// Build on Linux with cc -std=c11 -I runtime/abi/include tools/debug/kova_inspect.c.
#define _GNU_SOURCE
#include "../../runtime/obs/flight_recorder.h"

#include <inttypes.h>
#include <stdio.h>

int main(int argc, char** argv) {
    if (argc != 2) {
        fprintf(stderr, "usage: kova_inspect <flight-recorder-file>\n");
        return 2;
    }
    size_t bytes;
    const keel_obs_shm_header_t* hdr = keel_flight_map_readonly(argv[1], &bytes);
    if (!hdr) {
        fprintf(stderr, "flight recorder unavailable or incompatible\n");
        return 1;
    }

    keel_obs_shm_fatal_v1_t fatal;
    bool fatal_ok = keel_flight_read_fatal(hdr, &fatal);
    uint64_t newest = atomic_load_explicit(&hdr->write_cursor, memory_order_acquire);
    uint64_t overwritten = newest > KEEL_OBS_SHM_EVENT_SLOTS ? newest - KEEL_OBS_SHM_EVENT_SLOTS : 0;
    printf("{\"restart_generation\":%" PRIu32 ",\"boot_mono_ns\":%" PRIu64
           ",\"committed\":%" PRIu64 ",\"overwritten\":%" PRIu64 ",\"fatal_status\":\"%s\"",
           hdr->restart_gen, hdr->boot.boot_mono_ns, newest, overwritten,
           !fatal_ok ? "torn" : fatal.valid ? "present" : "empty");
    if (fatal_ok && fatal.valid)
        printf(",\"fatal\":{\"kind\":%" PRIu32 ",\"site_id\":%" PRIu32 "}",
               fatal.trap_kind, fatal.site_id);
    printf(",\"events\":[");
    bool first = true;
    unsigned gaps = 0;
    for (uint64_t cursor = overwritten; cursor < newest; ++cursor) {
        keel_obs_shm_event64_t event;
        if (!keel_flight_read_event(hdr, cursor + 1u, &event)) {
            ++gaps;
            continue;
        }
        printf("%s{\"seq\":%" PRIu64 ",\"kind\":%" PRIu32 ",\"site_id\":%" PRIu32
               ",\"span_id\":%" PRIu64 ",\"arg0\":%" PRIu64 "}",
               first ? "" : ",", event.seq, event.kind, event.site_id, event.span_id, event.arg0);
        first = false;
    }
    printf("],\"unreadable_events\":%u}\n", gaps);
    munmap((void*)hdr, bytes);
    return 0;
}
