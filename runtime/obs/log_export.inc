// Native producer/consumer queue for log payloads. Only scalar anchors can enter SHM.
static keel_obs_log_record_t log_queue[KEEL_LOG_EXPORT_CAPACITY];
static atomic_flag log_queue_claim = ATOMIC_FLAG_INIT;
static _Atomic uint64_t log_sequence;
static _Atomic uint64_t log_dropped;
static unsigned log_head, log_count;

/* The queue lock also protects consumer selection and shutdown. A producer
 * only tries it once. The drain formats and writes after releasing it. */
static bool log_manual_polling;
static bool log_stopping;
static bool log_worker_started;
static keel_os_thread_t log_worker;
#if defined(_WIN32)
static HANDLE log_wake;
#else
static int log_wake[2] = {-1, -1};
static pid_t log_owner_pid;
#endif

static void log_notify(void) {
#if defined(_WIN32)
    if (log_wake) SetEvent(log_wake);
#else
    if (log_wake[1] >= 0) {
        const char ready = 1;
        while (write(log_wake[1], &ready, 1) < 0 && errno == EINTR) {}
    }
#endif
}

static keel_obs_log_record_t log_pop(void) {
    keel_obs_log_record_t record = {0};
    if (log_count) {
        record = log_queue[log_head];
        log_head = (log_head + 1u) % KEEL_LOG_EXPORT_CAPACITY;
        --log_count;
    }
    return record;
}

static void log_claim(void) {
    while (atomic_flag_test_and_set_explicit(&log_queue_claim, memory_order_acquire)) {
#if defined(_WIN32)
        SwitchToThread();
#else
        sched_yield();
#endif
    }
}

static void log_release(void) {
    atomic_flag_clear_explicit(&log_queue_claim, memory_order_release);
}

static char* log_format_text(char* out, const keel_obs_log_text_t* text) {
    static const char hex[] = "0123456789abcdef";
    *out++ = '"';
    const size_t len = text->len < sizeof(text->bytes) ? text->len : sizeof(text->bytes);
    const bool valid_utf8 = keel_utf8_validate(text->bytes, len);
    for (size_t i = 0; i < len; ++i) {
        unsigned byte = text->bytes[i];
        if (byte < 32u || (!valid_utf8 && byte >= 128u)) {
            memcpy(out, "\\u00", 4);
            out += 4;
            *out++ = hex[byte >> 4];
            *out++ = hex[byte & 15u];
        } else {
            if (byte == '"' || byte == '\\') *out++ = '\\';
            *out++ = (char)byte;
        }
    }
    if (text->truncated) {
        memcpy(out, "...", 3);
        out += 3;
    }
    *out++ = '"';
    return out;
}

static void log_write_record(const keel_obs_log_record_t* record) {
    static const char* const levels[] = {"debug", "info", "warn", "error"};
    unsigned severity = record->anchor.severity < 4 ? record->anchor.severity : 3;
    /* Every key, text value and message can have 128 six-byte escapes. */
    char line[17 * (128 * 6 + 8) + 256];
    char* out = line + sprintf(line, "{\"level\":\"%s\",\"msg\":", levels[severity]);
    out = log_format_text(out, &record->message);
    memcpy(out, ",\"fields\":{", 11);
    out += 11;
    bool has_trace_id = false, has_span_id = false;
    unsigned i = 0;
    for (; i < record->field_count && i < 8; ++i) {
        const keel_obs_log_field_t* field = &record->fields[i];
        if (i) *out++ = ',';
        if (field->key_id) out += sprintf(out, "\"%" PRIu32 "\"", field->key_id);
        else {
            out = log_format_text(out, &field->key);
            if (!field->key.truncated) {
                has_trace_id |= field->key.len == sizeof("trace_id") - 1u &&
                    memcmp(field->key.bytes, "trace_id", sizeof("trace_id") - 1u) == 0;
                has_span_id |= field->key.len == sizeof("span_id") - 1u &&
                    memcmp(field->key.bytes, "span_id", sizeof("span_id") - 1u) == 0;
            }
        }
        *out++ = ':';
        if (field->kind == 1) out += sprintf(out, "%" PRId64, field->number);
        else if (field->kind == 2) out += sprintf(out, "%s", field->number ? "true" : "false");
        else out = log_format_text(out, &field->text);
    }
    const keel_obs_log_anchor_t* anchor = &record->anchor;
    if (!has_trace_id && (anchor->trace_id_hi || anchor->trace_id_lo)) {
        if (i++) *out++ = ',';
        out += sprintf(out, "\"trace_id\":\"%016" PRIx64 "%016" PRIx64 "\"",
                       anchor->trace_id_hi, anchor->trace_id_lo);
    }
    if (!has_span_id && anchor->span_id) {
        if (i) *out++ = ',';
        out += sprintf(out, "\"span_id\":\"%016" PRIx64 "\"", anchor->span_id);
    }
    memcpy(out, "}}\n", 3);
    out += 3;
    if (fwrite(line, 1, (size_t)(out - line), stderr) == (size_t)(out - line))
        (void)fflush(stderr);
}

static void log_drain(void* arg) {
    (void)arg;
#if !defined(_WIN32)
    sigset_t blocked;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGPIPE);
    pthread_sigmask(SIG_BLOCK, &blocked, NULL);
#endif
    for (;;) {
        log_claim();
        keel_obs_log_record_t record = {0};
        if (!log_manual_polling) record = log_pop();
        bool stopping = log_stopping;
        log_release();
        if (record.anchor.log_seq) {
            log_write_record(&record);
        } else if (stopping) {
            break;
        } else {
#if defined(_WIN32)
            if (WaitForSingleObject(log_wake, INFINITE) != WAIT_OBJECT_0) break;
#else
            struct pollfd ready = {.fd = log_wake[0], .events = POLLIN};
            int result = poll(&ready, 1, -1);
            if (result < 0 && errno == EINTR) continue;
            if (result <= 0 || !(ready.revents & POLLIN)) break;
            char notifications[64];
            ssize_t consumed = read(log_wake[0], notifications, sizeof(notifications));
            if (consumed < 0 && errno == EINTR) continue;
            if (consumed <= 0) break;
#endif
        }
    }
}

static void log_shutdown(void) {
#if !defined(_WIN32)
    if (log_owner_pid != getpid()) return;
#endif
    log_claim();
    log_stopping = true;
    log_notify();
    log_release();
    if (log_worker_started) keel_os_thread_join(log_worker);
    else log_drain(NULL);
#if defined(_WIN32)
    if (log_wake) CloseHandle(log_wake);
#else
    if (log_wake[0] >= 0) close(log_wake[0]);
    if (log_wake[1] >= 0) close(log_wake[1]);
#endif
}

#if defined(_MSC_VER) && !defined(__clang__)
static void __cdecl log_init(void);
#pragma section(".CRT$XCU", read)
__declspec(allocate(".CRT$XCU")) void (__cdecl* const keel_log_initializer)(void) = log_init;
#else
__attribute__((constructor))
#endif
static void log_init(void) {
#if !defined(_WIN32)
    log_owner_pid = getpid();
#endif
    if (atexit(log_shutdown) != 0) return;
#if defined(_WIN32)
    log_wake = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (!log_wake) return;
#else
    if (pipe(log_wake) != 0) return;
    if (fcntl(log_wake[0], F_SETFD, FD_CLOEXEC) == -1 ||
        fcntl(log_wake[1], F_SETFD, FD_CLOEXEC) == -1 ||
        fcntl(log_wake[1], F_SETFL, O_NONBLOCK) == -1) {
        close(log_wake[0]);
        close(log_wake[1]);
        log_wake[0] = log_wake[1] = -1;
        return;
    }
#endif
    log_worker_started = keel_os_thread_start(&log_worker, log_drain, NULL);
}

keel_obs_log_submit_t keel_obs_log_submit(keel_obs_log_record_t record, uint32_t limit) {
    keel_obs_log_anchor_t* anchor = &record.anchor;
    const keel_task_envelope_64b_t* task = keel_obs_task_envelope_current();
    if (task->trace_id_hi || task->trace_id_lo || task->span_id) {
        anchor->trace_id_hi = task->trace_id_hi;
        anchor->trace_id_lo = task->trace_id_lo;
        anchor->span_id = task->span_id;
    }
    if (!anchor->site_id) {
        const keel_carrier_heartbeat_128b_t* heartbeat = keel_carrier_hb128_current();
        anchor->site_id = atomic_load_explicit(&heartbeat->last_site_id, memory_order_relaxed);
    }
    anchor->task_id_gen = keel_carrier_current_owner_id();
    anchor->mono_ns = keel_monotonic_now_ns();

    uint32_t depth = 0;
    const bool claimed = !atomic_flag_test_and_set_explicit(&log_queue_claim, memory_order_acquire);
    anchor->log_seq = atomic_fetch_add_explicit(&log_sequence, 1u, memory_order_relaxed) + 1u;
    if (claimed) {
        if (!log_stopping && log_count < limit && log_count < KEEL_LOG_EXPORT_CAPACITY) {
            log_queue[(log_head + log_count) % KEEL_LOG_EXPORT_CAPACITY] = record;
            depth = ++log_count;
            if (depth == 1 && !log_manual_polling) log_notify();
        }
        log_release();
    }
    if (!depth) atomic_fetch_add_explicit(&log_dropped, 1u, memory_order_relaxed);
#if defined(__linux__)
    if (anchor->severity >= 2u) keel_obs_flight_log_anchor(anchor);
#endif
    return (keel_obs_log_submit_t){.anchor = *anchor, .depth = depth};
}

void keel_obs_log_set_manual_polling(bool manual) {
    log_claim();
    log_manual_polling = manual;
    if (!manual && log_count && !log_stopping) log_notify();
    log_release();
}

keel_obs_log_record_t keel_obs_log_poll(void) {
    if (atomic_flag_test_and_set_explicit(&log_queue_claim, memory_order_acquire))
        return (keel_obs_log_record_t){0};
    log_manual_polling = true;
    keel_obs_log_record_t record = log_pop();
    log_release();
    return record;
}

uint64_t keel_obs_log_dropped(void) {
    return atomic_load_explicit(&log_dropped, memory_order_relaxed);
}
