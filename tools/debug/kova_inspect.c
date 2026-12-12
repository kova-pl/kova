// Build on Linux with cc -std=c11 -I runtime/abi/include tools/debug/kova_inspect.c.
#define _GNU_SOURCE
#include "../../runtime/native/flight_recorder.h"

#include <inttypes.h>
#include <stdio.h>

static void print_watchdog(const keel_obs_shm_header_t* hdr) {
    const keel_flight_watchdog_t* wd = keel_flight_watchdog(hdr);
    printf(",\"host_pressure\":");
    bool available = false;
    if (wd->magic == KEEL_FLIGHT_WATCHDOG_MAGIC) {
        const keel_flight_pressure_t* p = &wd->pressure;
        uint64_t seq = atomic_load_explicit(&p->sequence, memory_order_acquire);
        available = atomic_load_explicit(&p->available, memory_order_relaxed);
        const int64_t cpu_quota = atomic_load_explicit(&p->cpu_quota_us, memory_order_relaxed);
        const int64_t cpu_period = atomic_load_explicit(&p->cpu_period_us, memory_order_relaxed);
        const int64_t mem_max = atomic_load_explicit(&p->mem_max_bytes, memory_order_relaxed);
        const uint32_t cpu_some = atomic_load_explicit(&p->cpu_some_bps, memory_order_relaxed);
        const uint32_t io_full = atomic_load_explicit(&p->io_full_bps, memory_order_relaxed);
        const uint64_t nivcsw = atomic_load_explicit(&p->nivcsw_delta, memory_order_relaxed);
        const uint64_t majflt = atomic_load_explicit(&p->majflt_delta, memory_order_relaxed);
        const uint64_t minflt = atomic_load_explicit(&p->minflt_delta, memory_order_relaxed);
        atomic_thread_fence(memory_order_acquire);
        available = available && !(seq & 1u) &&
            seq == atomic_load_explicit(&p->sequence, memory_order_relaxed);
        if (available)
            printf("{\"cpu_quota_us\":%" PRId64 ",\"cpu_period_us\":%" PRId64
                   ",\"mem_max_bytes\":%" PRId64 ",\"cpu_some_bps\":%" PRIu32
                   ",\"io_full_bps\":%" PRIu32 ",\"nivcsw_delta\":%" PRIu64
                   ",\"majflt_delta\":%" PRIu64 ",\"minflt_delta\":%" PRIu64 "}",
                    cpu_quota, cpu_period, mem_max, cpu_some, io_full, nivcsw, majflt, minflt);
    }
    if (!available) printf("\"unavailable\"");

    printf(",\"carriers\":[");
    bool first = true;
    unsigned gaps = 0;
    if (wd->magic == KEEL_FLIGHT_WATCHDOG_MAGIC) {
        for (unsigned i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i) {
            const keel_flight_carrier_state_t* state = &wd->carriers[i];
            if (!atomic_load_explicit(&state->registered, memory_order_acquire)) continue;
            keel_heartbeat_snapshot_t hb;
            uint64_t seq;
            if (!keel_flight_read_heartbeat(hdr, i, &hb, &seq)) {
                ++gaps;
                continue;
            }
            uint64_t sample = atomic_load_explicit(&state->watchdog_sample, memory_order_acquire);
            printf("%s{\"carrier_id\":%u,\"running_since_mono_ns\":%" PRIu64
                   ",\"site_id\":%" PRIu32 ",\"in_systemstack\":%s,\"async_sites\":[%"
                   PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 "],\"watchdog_state\":",
                   first ? "" : ",", i, hb.since, hb.site, hb.systemstack ? "true" : "false",
                   hb.sites[0], hb.sites[1], hb.sites[2], hb.sites[3]);
            if ((sample >> 3) == seq) printf("%u", (unsigned)(sample & 7u));
            else printf("null");
            printf("}");
            first = false;
        }
    }
    printf("],\"unreadable_carriers\":%u", gaps);
}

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
    printf("],\"unreadable_events\":%u", gaps);
    print_watchdog(hdr);
    printf("}\n");
    munmap((void*)hdr, bytes);
    return 0;
}
