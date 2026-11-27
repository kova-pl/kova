#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef BENCH_OBS_DISABLED
#include "keel/runtime/rt_obs_stub.h"
#endif

#ifdef BENCH_OBS_DISABLED

int64_t bench_obs_start(const char* socket_path, const char* build_hex,
                        const char* token_hex, int64_t workers) {
    (void)socket_path;
    (void)build_hex;
    (void)token_hex;
    (void)workers;
    return 0;
}

int64_t bench_obs_event(int64_t worker, int64_t tag) {
    (void)worker;
    (void)tag;
    return 0;
}

void bench_obs_stop(void) {}

#else

static keel_obs_stub_t* stub;
static pthread_t service_thread;
static atomic_bool stopping;
static int service_started;
static uint32_t configured_workers;

static int hex_byte(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
    if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
    return -1;
}

static int decode_hex(const char* text, uint8_t* out, size_t size) {
    if (!text || strlen(text) != size * 2) return -1;
    for (size_t i = 0; i < size; ++i) {
        const int high = hex_byte(text[i * 2]);
        const int low = hex_byte(text[i * 2 + 1]);
        if (high < 0 || low < 0) return -1;
        out[i] = (uint8_t)((high << 4) | low);
    }
    return 0;
}

static void* service(void* unused) {
    (void)unused;
    while (!atomic_load_explicit(&stopping, memory_order_relaxed)) {
        if (keel_obs_serve_once(stub) < 0) {
            struct timespec pause = {0, 1000000};
            nanosleep(&pause, NULL);
        }
    }
    return NULL;
}

int64_t bench_obs_start(const char* socket_path, const char* build_hex,
                        const char* token_hex, int64_t workers) {
    if (!socket_path || workers < 1 || workers > 256) return -1;

    keel_obs_config_t config = {0};
    if (decode_hex(build_hex, config.auth.build_id, KEEL_OBS_BUILD_ID_BYTES) != 0 ||
        decode_hex(token_hex, config.auth.token, KEEL_OBS_TOKEN_BYTES) != 0) {
        return -2;
    }
    config.worker_count = (uint32_t)workers;
    configured_workers = config.worker_count;
    config.ring_capacity = 2048;
    config.attempts_per_worker = 1000000;
    config.page_units_per_worker = 1000000;
    config.probe_units = 64;
    config.soft_pressure = 32;
    config.hard_pressure = 64;
    config.max_ttl_ns = 60000000000ULL;
    config.budget_window_ns = 1000000ULL;
    config.cooldown_ns = 1000000000ULL;
    config.probe_window_ns = 1000000000ULL;

    stub = keel_obs_init(&config);
    if (!stub) return -3;
    if (!*socket_path) return 0;
    if (keel_obs_listen(stub, socket_path) < 0) {
        keel_obs_destroy(stub);
        stub = NULL;
        return -4;
    }

    atomic_store_explicit(&stopping, false, memory_order_relaxed);
    if (pthread_create(&service_thread, NULL, service, NULL) != 0) {
        keel_obs_destroy(stub);
        stub = NULL;
        return -5;
    }
    service_started = 1;
    return 0;
}

int64_t bench_obs_event(int64_t worker, int64_t tag) {
    if (!stub || worker < 0) return -1;
    const uint32_t index = (uint32_t)worker % configured_workers;
    keel_obs_worker_tick(stub, index);
    keel_obs_event_rec_t event = {0};
    event.entity_id = (uint64_t)tag;
    event.request_tag = (uint64_t)tag;
    event.generation = 1;
    event.site_id = KEEL_OBS_IO_COMPLETE;
    event.fields[0] = tag;
    event.fields[1] = worker;
    event.fields[2] = 1;
    return (int64_t)keel_obs_emit(stub, index, event);
}

void bench_obs_stop(void) {
    if (!stub) return;
    atomic_store_explicit(&stopping, true, memory_order_relaxed);
    if (service_started) {
        pthread_join(service_thread, NULL);
        service_started = 0;
    }
    keel_obs_destroy(stub);
    stub = NULL;
}

#endif
