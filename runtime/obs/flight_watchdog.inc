// Linux PAL. All file reads and getrusage calls run on the watchdog thread.
static bool flight_read_cgroup_path(char* out, size_t cap) {
    FILE* file = fopen("/proc/self/cgroup", "re");
    if (!file) return false;
    char line[1024];
    bool found = false;
    while (fgets(line, sizeof(line), file)) {
        if (strncmp(line, "0::/", 4) != 0) continue;
        char* end = strchr(line, '\n');
        if (!end) break;
        *end = '\0';
        int n = snprintf(out, cap, "/sys/fs/cgroup%s", line + 3);
        found = n > 0 && (size_t)n < cap;
        break;
    }
    fclose(file);
    return found;
}

static bool flight_read_cgroup_file(const char* group, const char* name, char* out, size_t cap) {
    char path[1200];
    int n = snprintf(path, sizeof(path), "%s/%s", group, name);
    if (n < 0 || (size_t)n >= sizeof(path)) return false;
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return false;
    ssize_t used = read(fd, out, cap - 1u);
    close(fd);
    if (used <= 0) return false;
    out[used] = '\0';
    return true;
}

static bool flight_parse_limit(const char* text, int64_t* limit) {
    if (strcmp(text, "max") == 0) {
        *limit = -1;
        return true;
    }
    char* end;
    errno = 0;
    long long value = strtoll(text, &end, 10);
    if (end == text || *end || errno || value < 0) return false;
    *limit = value;
    return true;
}

static bool flight_read_psi(const char* group, const char* name, const char* key, uint32_t* bps) {
    char buf[512];
    if (!flight_read_cgroup_file(group, name, buf, sizeof(buf))) return false;
    size_t key_len = strlen(key);
    for (const char* line = buf; line; ) {
        if (strncmp(line, key, key_len) == 0) {
            unsigned whole, fraction;
            if (sscanf(line + key_len, " avg10=%u.%2u", &whole, &fraction) != 2 ||
                whole > 100 || fraction > 99) return false;
            *bps = whole * 100u + fraction;
            return true;
        }
        const char* end = strchr(line, '\n');
        line = end ? end + 1 : NULL;
    }
    return false;
}

static uint64_t flight_usage_delta(long current, long previous) {
    return current >= previous && previous >= 0 ? (uint64_t)(current - previous) : 0u;
}

static void flight_sample_pressure(keel_flight_pressure_t* pressure, struct rusage* previous,
                                   bool* have_previous) {
    char group[1100], buf[128], quota[32], memory[32];
    int64_t cpu_quota = -1, mem_max = -1;
    long long cpu_period = -1;
    uint32_t cpu_some = 0, cpu_full = 0, io_full = 0;
    const bool have_group = flight_read_cgroup_path(group, sizeof(group));
    const bool have_cpu_some = have_group && flight_read_psi(group, "cpu.pressure", "some", &cpu_some);
    if (have_group) (void)flight_read_psi(group, "cpu.pressure", "full", &cpu_full);
    bool available = have_cpu_some &&
        flight_read_cgroup_file(group, "cpu.max", buf, sizeof(buf)) &&
        sscanf(buf, "%31s %lld", quota, &cpu_period) == 2 && cpu_period > 0 &&
        flight_parse_limit(quota, &cpu_quota) &&
        flight_read_cgroup_file(group, "memory.max", buf, sizeof(buf)) &&
        sscanf(buf, "%31s", memory) == 1 && flight_parse_limit(memory, &mem_max) &&
        flight_read_psi(group, "io.pressure", "full", &io_full);
    struct rusage usage;
    bool have_usage = getrusage(RUSAGE_SELF, &usage) == 0;
    uint64_t nivcsw = 0, majflt = 0, minflt = 0;
    if (have_usage && *have_previous) {
        nivcsw = flight_usage_delta(usage.ru_nivcsw, previous->ru_nivcsw);
        majflt = flight_usage_delta(usage.ru_majflt, previous->ru_majflt);
        minflt = flight_usage_delta(usage.ru_minflt, previous->ru_minflt);
    }
    if (have_usage) *previous = usage;
    *have_previous = have_usage;

    uint64_t seq = atomic_load_explicit(&pressure->sequence, memory_order_relaxed);
    atomic_store_explicit(&pressure->sequence, seq + 1u, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    atomic_store_explicit(&pressure->cpu_quota_us, cpu_quota, memory_order_relaxed);
    atomic_store_explicit(&pressure->cpu_period_us, (int64_t)cpu_period, memory_order_relaxed);
    atomic_store_explicit(&pressure->mem_max_bytes, mem_max, memory_order_relaxed);
    atomic_store_explicit(&pressure->nivcsw_delta, nivcsw, memory_order_relaxed);
    atomic_store_explicit(&pressure->majflt_delta, majflt, memory_order_relaxed);
    atomic_store_explicit(&pressure->minflt_delta, minflt, memory_order_relaxed);
    atomic_store_explicit(&pressure->cpu_some_bps, cpu_some, memory_order_relaxed);
    atomic_store_explicit(&pressure->cpu_full_bps, cpu_full, memory_order_relaxed);
    atomic_store_explicit(&pressure->io_full_bps, io_full, memory_order_relaxed);
    atomic_store_explicit(&pressure->available, available && have_usage, memory_order_relaxed);
    atomic_store_explicit(&pressure->sequence, seq + 2u, memory_order_release);
}

static unsigned flight_classify(keel_heartbeat_snapshot_t hb, uint64_t now, uint64_t last_tick,
                                const keel_flight_pressure_t* pressure) {
    // Require at least 25% CPU PSI avg10 before attributing a stall to host pressure.
    const uint32_t preemption_threshold_bps = 2500u;
    if (now > last_tick && now - last_tick > 50000000u) return 4u;
    if (!hb.active) return 0u;
    if (!hb.since || now <= hb.since || now - hb.since < 5000000u) return 1u;
    if (atomic_load_explicit(&pressure->cpu_some_bps, memory_order_relaxed) >= preemption_threshold_bps ||
        atomic_load_explicit(&pressure->cpu_full_bps, memory_order_relaxed) >= preemption_threshold_bps) return 3u;
    return 2u;
}

static pthread_t flight_watchdog_thread;
static int flight_watchdog_wake = -1;
static _Atomic bool flight_watchdog_stopping;

static void* flight_watchdog_main(void* arg) {
    keel_obs_shm_header_t* hdr = arg;
    keel_flight_watchdog_t* watchdog = (void*)((char*)hdr + sizeof(*hdr));
    struct rusage previous = {0};
    bool have_previous = false;
    uint64_t last_tick = flight_monotonic_now();
    uint64_t last_sample = 0;
    struct pollfd wake = {.fd = flight_watchdog_wake, .events = POLLIN};
    while (!atomic_load_explicit(&flight_watchdog_stopping, memory_order_acquire)) {
        int ready = poll(&wake, 1, 8);
        if (ready < 0 && errno == EINTR) continue;
        if (ready != 0) break;
        if (atomic_load_explicit(&flight_watchdog_stopping, memory_order_acquire)) break;
        uint64_t now = flight_monotonic_now();
        for (unsigned i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i) {
            keel_heartbeat_snapshot_t hb;
            uint64_t seq;
            if (keel_flight_read_heartbeat(hdr, i, &hb, &seq)) {
                keel_flight_carrier_state_t* state = &watchdog->carriers[i];
                unsigned classification = flight_classify(hb, now, last_tick, &watchdog->pressure);
                atomic_store_explicit(&state->watchdog_sample, (seq << 3) | classification,
                                      memory_order_release);
            }
        }
        last_tick = now;
        if (now - last_sample >= 500000000u) {
            flight_sample_pressure(&watchdog->pressure, &previous, &have_previous);
            last_sample = now;
        }
    }
    return NULL;
}

static void flight_start_watchdog(keel_obs_shm_header_t* hdr) {
    flight_watchdog_wake = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    if (flight_watchdog_wake < 0) return;
    atomic_store_explicit(&flight_watchdog_stopping, false, memory_order_relaxed);
    if (pthread_create(&flight_watchdog_thread, NULL, flight_watchdog_main, hdr) != 0) {
        close(flight_watchdog_wake);
        flight_watchdog_wake = -1;
    }
}

static void flight_stop_watchdog(void) {
    if (flight_watchdog_wake < 0) return;
    atomic_store_explicit(&flight_watchdog_stopping, true, memory_order_release);
    while (eventfd_write(flight_watchdog_wake, 1) != 0 && errno == EINTR) {}
    pthread_join(flight_watchdog_thread, NULL);
    close(flight_watchdog_wake);
    flight_watchdog_wake = -1;
}

keel_carrier_heartbeat_128b_t* keel_obs_flight_attach(keel_flight_carrier_state_t** out) {
    keel_obs_flight_start();
    pthread_mutex_lock(&flight_lock);
    keel_obs_shm_header_t* hdr = process_flight.hdr;
    if (!hdr) {
        pthread_mutex_unlock(&flight_lock);
        return NULL;
    }
    keel_flight_watchdog_t* watchdog = (void*)((char*)hdr + sizeof(*hdr));
    for (unsigned i = 0; i < KEEL_OBS_MAX_CARRIERS; ++i) {
        keel_flight_carrier_state_t* state = &watchdog->carriers[i];
        uint32_t free_slot = 0;
        if (atomic_compare_exchange_strong_explicit(&state->registered, &free_slot, 2u,
                                                    memory_order_acq_rel, memory_order_relaxed)) {
            keel_carrier_heartbeat_128b_t* slot = &hdr->carriers[i];
            atomic_fetch_add_explicit(&state->sequence, 2u, memory_order_relaxed);
            atomic_store_explicit(&slot->last_site_id, 0u, memory_order_relaxed);
            atomic_store_explicit(&slot->running_since_mono_ns, 0u, memory_order_relaxed);
            atomic_store_explicit(&slot->active_state, 0u, memory_order_relaxed);
            atomic_store_explicit(&slot->in_systemstack, 0u, memory_order_relaxed);
            for (unsigned j = 0; j < 4; ++j)
                atomic_store_explicit(&slot->async_sites[j], 0u, memory_order_relaxed);
            *out = state;
            ++flight_heartbeat_users;
            atomic_store_explicit(&state->registered, 1u, memory_order_release);
            pthread_mutex_unlock(&flight_lock);
            return slot;
        }
    }
    pthread_mutex_unlock(&flight_lock);
    return NULL;
}

void keel_obs_flight_detach(keel_flight_carrier_state_t* state) {
    pthread_mutex_lock(&flight_lock);
    atomic_store_explicit(&state->registered, 0u, memory_order_release);
    if (--flight_heartbeat_users == 0 && flight_retired_mapping) {
        munmap(flight_retired_mapping, flight_retired_bytes);
        flight_retired_mapping = NULL;
    }
    pthread_mutex_unlock(&flight_lock);
}
