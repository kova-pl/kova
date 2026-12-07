#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "keel/runtime/rt_obs_stub.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_sync.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef __APPLE__
#include <dlfcn.h>
#include <mach/mach.h>
#endif

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif

#define CHECK(expr) do { \
    if (!(expr)) { \
        fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expr); \
        abort(); \
    } \
} while (0)

#define ABI_CHECK(name, expr) typedef char check_##name[(expr) ? 1 : -1]
ABI_CHECK(wire_header_size, sizeof(keel_obs_wire_hdr_t) == 32);
ABI_CHECK(wire_request_id_offset, offsetof(keel_obs_wire_hdr_t, request_id) == 16);
ABI_CHECK(wire_crc_offset, offsetof(keel_obs_wire_hdr_t, crc32) == 28);
ABI_CHECK(predicate_instruction_size, sizeof(keel_obs_pred_insn_t) == 16);
ABI_CHECK(predicate_immediate_offset, offsetof(keel_obs_pred_insn_t, imm) == 8);
ABI_CHECK(event_record_size, sizeof(keel_obs_event_rec_t) == 64);
ABI_CHECK(event_fields_offset, offsetof(keel_obs_event_rec_t, fields) == 40);
ABI_CHECK(entity_async_sites_offset, offsetof(keel_obs_entity_snap_t, async_sites) == 52);
ABI_CHECK(entity_async_sites_size, sizeof(((keel_obs_entity_snap_t){0}).async_sites) == 16);
#undef ABI_CHECK

#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))

enum {
    open_prefix = offsetof(keel_obs_open_req_t, plan),
    page_prefix = offsetof(keel_obs_page_t, records),
    default_ttl = 500,
    site = KEEL_OBS_TASK_PARK,
};
static const int64_t sentinel = INT64_C(0x436172644e756d21);

/* Keep the clock counters independent of the lock used for thread handshakes
 * so reading the clock does not serialize the producer and consumer. */
#ifdef _WIN32
typedef HANDLE test_thread_t;
typedef DWORD test_thread_id_t;
typedef DWORD (WINAPI *test_thread_fn)(void *);
#define TEST_THREAD_ENTRY DWORD WINAPI
static SRWLOCK test_lock = SRWLOCK_INIT;
static CONDITION_VARIABLE test_changed = CONDITION_VARIABLE_INIT;

static void lock_test_state(void) { AcquireSRWLockExclusive(&test_lock); }
static void unlock_test_state(void) { ReleaseSRWLockExclusive(&test_lock); }
static void wait_for_state_change(void) {
    CHECK(SleepConditionVariableSRW(&test_changed, &test_lock, INFINITE, 0));
}
static void signal_state_change(void) { WakeConditionVariable(&test_changed); }
static void yield_thread(void) { SwitchToThread(); }
static test_thread_id_t current_thread(void) { return GetCurrentThreadId(); }
static bool same_thread(test_thread_id_t a, test_thread_id_t b) { return a == b; }

static uint64_t load_counter(uint64_t *value) {
    return (uint64_t)InterlockedCompareExchange64((volatile LONG64 *)value, 0, 0);
}

static void add_counter(uint64_t *value, uint64_t amount) {
    InterlockedExchangeAdd64((volatile LONG64 *)value, (LONG64)amount);
}

static test_thread_t start_thread(test_thread_fn fn, void *context) {
    test_thread_t thread = CreateThread(NULL, 0, fn, context, 0, NULL);
    CHECK(thread != NULL);
    return thread;
}

static void join_thread(test_thread_t thread) {
    CHECK(WaitForSingleObject(thread, INFINITE) == WAIT_OBJECT_0);
    CHECK(CloseHandle(thread));
}
#else
typedef pthread_t test_thread_t;
typedef pthread_t test_thread_id_t;
typedef void *(*test_thread_fn)(void *);
#define TEST_THREAD_ENTRY void *
static pthread_mutex_t test_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t test_changed = PTHREAD_COND_INITIALIZER;

static void lock_test_state(void) { CHECK(pthread_mutex_lock(&test_lock) == 0); }
static void unlock_test_state(void) { CHECK(pthread_mutex_unlock(&test_lock) == 0); }
static void wait_for_state_change(void) {
    CHECK(pthread_cond_wait(&test_changed, &test_lock) == 0);
}
static void signal_state_change(void) { CHECK(pthread_cond_signal(&test_changed) == 0); }
static void yield_thread(void) { sched_yield(); }
static test_thread_id_t current_thread(void) { return pthread_self(); }
static bool same_thread(test_thread_id_t a, test_thread_id_t b) { return pthread_equal(a, b); }

static uint64_t load_counter(uint64_t *value) {
    return __atomic_load_n(value, __ATOMIC_RELAXED);
}

static void add_counter(uint64_t *value, uint64_t amount) {
    __atomic_fetch_add(value, amount, __ATOMIC_RELAXED);
}

static test_thread_t start_thread(test_thread_fn fn, void *context) {
    test_thread_t thread;
    CHECK(pthread_create(&thread, NULL, fn, context) == 0);
    return thread;
}

static void join_thread(test_thread_t thread) {
    CHECK(pthread_join(thread, NULL) == 0);
}
#endif

typedef struct {
    uint64_t now;
    uint64_t reads;
    test_thread_id_t paused_thread;
    bool pause_enabled;
    bool thread_registered;
    bool entered;
    bool resume;
} test_clock_t;

static uint64_t read_clock(void *context) {
    test_clock_t *clock = context;
    const uint64_t now = load_counter(&clock->now);
    add_counter(&clock->reads, 1);
    if (clock->pause_enabled) {
        lock_test_state();
        if (clock->thread_registered && same_thread(clock->paused_thread, current_thread())) {
            clock->entered = true;
            signal_state_change();
            while (!clock->resume)
                wait_for_state_change();
        }
        unlock_test_state();
    }
    return now;
}

static uint64_t clock_reads(test_clock_t *clock) {
    return load_counter(&clock->reads);
}

static void advance_clock(test_clock_t *clock, uint64_t ns) {
    add_counter(&clock->now, ns);
}

static keel_obs_config_t config_for(test_clock_t *clock) {
    keel_obs_config_t config = {0};
    for (size_t i = 0; i < KEEL_OBS_TOKEN_BYTES; ++i)
        config.auth.token[i] = (uint8_t)(i + 97);
    for (size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i)
        config.auth.build_id[i] = (uint8_t)(i + 201);
    config.worker_count = 2;
    config.ring_capacity = 8;
    config.attempts_per_worker = 32;
    config.page_units_per_worker = 32;
    config.probe_units = 8;
    config.soft_pressure = 2;
    config.hard_pressure = 4;
    config.max_ttl_ns = 1000;
    config.budget_window_ns = 10;
    config.cooldown_ns = 100;
    config.probe_window_ns = 20;
    config.clock = read_clock;
    config.clock_ctx = clock;
    return config;
}

static keel_obs_stub_t *init_stub(const keel_obs_config_t *config) {
    keel_obs_stub_t *stub = keel_obs_init(config);
    CHECK(stub);
    return stub;
}

typedef struct {
    keel_obs_payload_t body;
    uint32_t len;
    keel_obs_opcode_t op;
} request_t;

static keel_obs_status_t call_request(keel_obs_stub_t *stub, request_t *req) {
    return keel_obs_request(stub, (uint16_t)req->op, &req->body, &req->len);
}

static const keel_obs_pred_insn_t predicate[] = {
    {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0},
    {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0},
};

static request_t open_request(const keel_obs_config_t *cfg, uint64_t key,
                              uint64_t ttl, uint32_t target) {
    request_t req = {.len = open_prefix + sizeof(predicate), .op = KEEL_OBS_OP_OPEN_LEASE};
    req.body.open.auth = cfg->auth;
    memcpy(req.body.open.idempotency_key, &key, sizeof(key));
    req.body.open.ttl_ns = ttl;
    req.body.open.site_id = target;
    req.body.open.count = ARRAY_COUNT(predicate);
    memcpy(req.body.open.plan, predicate, sizeof(predicate));
    return req;
}

static request_t poll_request(const keel_obs_config_t *cfg, uint64_t id,
                              uint32_t worker, uint32_t limit) {
    request_t req = {.len = sizeof(keel_obs_poll_req_t), .op = KEEL_OBS_OP_POLL_RING};
    req.body.poll = (keel_obs_poll_req_t){cfg->auth, id, worker, limit};
    return req;
}

static request_t close_request(const keel_obs_config_t *cfg, uint64_t id) {
    request_t req = {.len = sizeof(keel_obs_close_req_t), .op = KEEL_OBS_OP_CLOSE_LEASE};
    req.body.close = (keel_obs_close_req_t){cfg->auth, id};
    return req;
}

static request_t overview_request(const keel_obs_config_t *cfg) {
    request_t req = {.len = sizeof(keel_obs_auth_t), .op = KEEL_OBS_OP_OVERVIEW};
    req.body.auth = cfg->auth;
    return req;
}

static keel_obs_lease_t open_lease(keel_obs_stub_t *stub, const keel_obs_config_t *cfg,
                                  uint64_t key, uint64_t ttl, uint32_t target) {
    request_t req = open_request(cfg, key, ttl, target);
    CHECK(call_request(stub, &req) == KEEL_OBS_OK);
    CHECK(req.len == sizeof(keel_obs_lease_t));
    return req.body.lease;
}

static keel_obs_event_rec_t event(uint64_t id, int64_t scalar, int64_t private_value,
                                  uint32_t target) {
    return (keel_obs_event_rec_t){
        .entity_id = id,
        .request_tag = 22,
        .generation = 31,
        .site_id = target,
        .fields = {scalar, 42, private_value},
    };
}

static keel_obs_event_rec_t task_event(uint64_t id, int64_t scalar) {
    return event(id, scalar, sentinel, site);
}

#if defined(__APPLE__) || defined(__linux__)
static size_t resident_memory_bytes(void) {
#if defined(__APPLE__)
    task_vm_info_data_t info = {0};
    mach_msg_type_number_t count = TASK_VM_INFO_COUNT;
    if (task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&info, &count) != KERN_SUCCESS)
        return 0;
    return (size_t)info.phys_footprint;
#else
    FILE *file = fopen("/proc/self/statm", "r");
    if (!file)
        return 0;
    unsigned long total = 0, resident = 0;
    const int matched = fscanf(file, "%lu %lu", &total, &resident);
    fclose(file);
    if (matched != 2)
        return 0;
    return (size_t)resident * (size_t)sysconf(_SC_PAGESIZE);
#endif
}
#endif

static void wire_abi_and_crc(void) {
    const keel_obs_wire_hdr_t header = {
        KEEL_OBS_WIRE_MAGIC, KEEL_OBS_WIRE_VERSION, KEEL_OBS_OP_POLL_RING,
        9, 0, UINT64_C(0x0102030405060708), 0, 0xdeadbeefu,
    };
    CHECK(keel_obs_wire_crc32(&header, "123456789") == 0x8c463d9du);
    const uint8_t prefix[] = {0x4b, 0x4f, 0x42, 0x53, 1, 0, 7, 0};
    CHECK(memcmp(&header, prefix, sizeof(prefix)) == 0);
    for (uint32_t i = 0; i < KEEL_OBS_TIER0_COUNT; ++i) {
        const keel_obs_tier0_site_t *anchor = &keel_obs_tier0_sites[i];
        CHECK(anchor->site_id == i + 1 && anchor->event_kind == i + 1);
        CHECK((anchor->allowed_field_mask & ~anchor->sensitive_mask) != 0);
        CHECK((anchor->sensitive_mask & 4) != 0);
    }
}

static void valid_predicates(void) {
    const struct {
        keel_obs_pred_opcode_t op;
        int64_t a;
        int64_t b;
        bool result;
    } cases[] = {
        {KEEL_OBS_PRED_EQ, 1, 1, true}, {KEEL_OBS_PRED_EQ, 1, 2, false},
        {KEEL_OBS_PRED_NE, -1, 1, true}, {KEEL_OBS_PRED_NE, 1, 1, false},
        {KEEL_OBS_PRED_LT, -1, 0, true}, {KEEL_OBS_PRED_LT, 0, 0, false},
        {KEEL_OBS_PRED_LE, 1, 1, true}, {KEEL_OBS_PRED_LE, 2, 1, false},
        {KEEL_OBS_PRED_GT, 0, -1, true}, {KEEL_OBS_PRED_GT, 0, 0, false},
        {KEEL_OBS_PRED_GE, 1, 1, true}, {KEEL_OBS_PRED_GE, 1, 2, false},
        {KEEL_OBS_PRED_AND, 1, 2, true}, {KEEL_OBS_PRED_AND, 0, 2, false},
        {KEEL_OBS_PRED_OR, 0, 2, true}, {KEEL_OBS_PRED_OR, 0, 0, false},
        {KEEL_OBS_PRED_NOT, 0, 2, true}, {KEEL_OBS_PRED_NOT, 1, 0, false},
        {KEEL_OBS_PRED_BITAND, 1, 3, true}, {KEEL_OBS_PRED_BITAND, 1, 2, false},
    };
    for (size_t i = 0; i < ARRAY_COUNT(cases); ++i) {
        keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX] = {
            [0] = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0},
            [1] = {KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, cases[i].b},
            [2] = {(uint8_t)cases[i].op, 2, 0, 1, 0, 0},
            [KEEL_OBS_PRED_MAX - 1] = {KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0},
        };
        const keel_obs_scalars_t scalars = {{cases[i].a, 0, sentinel}};
        CHECK(keel_obs_pred_verify(plan, ARRAY_COUNT(plan), 1, 0));
        CHECK(keel_obs_pred_eval(plan, ARRAY_COUNT(plan), scalars) == cases[i].result);
    }
}

static uint32_t next_random(uint32_t *rng) {
    *rng ^= *rng << 13;
    *rng ^= *rng >> 17;
    *rng ^= *rng << 5;
    return *rng;
}

static void malformed_predicates(void) {
    uint32_t rng = 0x6e2b0d9du;
    for (uint32_t iteration = 0; iteration < 100000; ++iteration) {
        keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX] = {0};
        uint32_t count = 4 + next_random(&rng) % (KEEL_OBS_PRED_MAX - 3);
        for (uint32_t i = 0; i < count - 1; ++i) {
            const uint8_t dst = (uint8_t)(next_random(&rng) % 14);
            plan[i] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_CONST_I64, dst, 0, 0, 0,
                                             next_random(&rng)};
        }
        plan[0].dst = 0;
        plan[count - 1] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0};
        keel_obs_pred_insn_t *insn = &plan[1 + next_random(&rng) % (count - 2)];
        const keel_obs_pred_insn_t *input = plan;
        switch (iteration % 12) {
        case 0: *insn = (keel_obs_pred_insn_t){KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 2, 0}; break;
        case 1: *insn = (keel_obs_pred_insn_t){KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 1, 0}; break;
        case 2: insn->op = (uint8_t)(14 + next_random(&rng) % 242); break;
        case 3: insn->dst = (uint8_t)(16 + next_random(&rng) % 240); break;
        case 4: insn->src1 = (uint8_t)(16 + next_random(&rng) % 240); break;
        case 5: count = 33 + next_random(&rng) % 0xffff0000u; break;
        case 6: plan[count - 1].op = KEEL_OBS_PRED_CONST_I64; break;
        case 7: *insn = (keel_obs_pred_insn_t){KEEL_OBS_PRED_NOT, 0, 15, 0, 0, 0}; break;
        case 8: *insn = (keel_obs_pred_insn_t){KEEL_OBS_PRED_EQ, 0, 0, 15, 0, 0}; break;
        case 9: insn->op = KEEL_OBS_PRED_RET; break;
        case 10:
            *insn = (keel_obs_pred_insn_t){
                KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 3 + next_random(&rng) % 100, 0,
            };
            break;
        case 11:
            if (next_random(&rng) & 1)
                input = NULL;
            else
                count = 0;
            break;
        }
        CHECK(!keel_obs_pred_verify(input, count, 5, 4));
    }
}

static bool contains_bytes(const void *buffer, size_t len, const void *token, size_t token_len) {
    const unsigned char *bytes = buffer;
    for (size_t i = 0; i + token_len <= len; ++i) {
        if (memcmp(bytes + i, token, token_len) == 0)
            return true;
    }
    return false;
}

static void sensitive_fields_are_double_blind(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.ring_capacity = 512;
    cfg.attempts_per_worker = 600;
    cfg.page_units_per_worker = 600;
    enum { expected_hits = 256 };
    keel_obs_event_rec_t baseline[expected_hits];
    const int64_t private_values[] = {sentinel, -sentinel};
    for (size_t value_index = 0; value_index < ARRAY_COUNT(private_values); ++value_index) {
        const int64_t private_value = private_values[value_index];
        keel_obs_stub_t *stub = init_stub(&cfg);
        request_t denied = open_request(&cfg, 1, default_ttl, KEEL_OBS_ISOLATE_FAULT);
        denied.body.open.plan[0].field_idx = 1;
        CHECK(call_request(stub, &denied) == KEEL_OBS_BAD_REQUEST);
        denied = open_request(&cfg, 1, default_ttl, KEEL_OBS_ISOLATE_FAULT);
        denied.body.open.plan[0].field_idx = 2;
        CHECK(call_request(stub, &denied) == KEEL_OBS_BAD_REQUEST);

        const keel_obs_lease_t lease = open_lease(stub, &cfg, 1, default_ttl, KEEL_OBS_ISOLATE_FAULT);
        uint32_t hits = 0;
        for (uint32_t i = 0; i < 512; ++i) {
            keel_obs_event_rec_t rec = event(i, i % 2, private_value, KEEL_OBS_ISOLATE_FAULT);
            rec.fields[1] = private_value;
            const keel_obs_emit_result_t result = keel_obs_emit(stub, 0, rec);
            CHECK(result == (i % 2 ? KEEL_OBS_EMIT_RECORDED : KEEL_OBS_EMIT_FILTERED));
            hits += result == KEEL_OBS_EMIT_RECORDED;
        }
        CHECK(hits == expected_hits);

        keel_obs_event_rec_t actual[expected_hits];
        for (uint32_t i = 0; i < hits; i += KEEL_OBS_PAGE_MAX) {
            request_t poll = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
            CHECK(call_request(stub, &poll) == (i + KEEL_OBS_PAGE_MAX == hits
                                                  ? KEEL_OBS_OK : KEEL_OBS_PARTIAL));
            const keel_obs_page_t *page = &poll.body.page;
            CHECK(page->count == KEEL_OBS_PAGE_MAX && page->dropped == 0);
            for (uint32_t j = 0; j < page->count; ++j) {
                const keel_obs_event_rec_t *rec = &page->records[j];
                CHECK(rec->fields[0] == 1 && rec->fields[1] == 0 && rec->fields[2] == 0);
                CHECK(rec->entity_id == 2 * (i + j) + 1);
                actual[i + j] = *rec;
            }
            CHECK(!contains_bytes(page, poll.len, &private_value, sizeof(private_value)));
        }
        if (value_index == 0)
            memcpy(baseline, actual, sizeof(baseline));
        else
            CHECK(memcmp(actual, baseline, hits * sizeof(actual[0])) == 0);
        keel_obs_destroy(stub);
    }
}

static void miss_storm_and_pool(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    keel_obs_config_t missing_auth = cfg;
    memset(missing_auth.auth.build_id, 0, sizeof(missing_auth.auth.build_id));
    CHECK(!keel_obs_init(&missing_auth));
    missing_auth = cfg;
    memset(missing_auth.auth.token, 0, sizeof(missing_auth.auth.token));
    CHECK(!keel_obs_init(&missing_auth));
    cfg.pool_bytes = 1024;
    CHECK(!keel_obs_init(&cfg));
    cfg.pool_bytes = KEEL_OBS_MAX_POOL_BYTES + 1;
    CHECK(!keel_obs_init(&cfg));
    cfg.pool_bytes = 64 * 1024;
    cfg.ring_capacity = 1u << 31;
    CHECK(!keel_obs_init(&cfg));
    cfg.ring_capacity = 8;
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t lease = open_lease(stub, &cfg, 11, default_ttl, site);
    const uint64_t reads = clock_reads(&clock);
    for (uint32_t worker = 0; worker < cfg.worker_count; ++worker) {
        for (uint32_t i = 0; i < 100000; ++i) {
            CHECK(keel_obs_emit(stub, worker, task_event(i, 0)) ==
                  (i < cfg.attempts_per_worker ? KEEL_OBS_EMIT_FILTERED
                                               : KEEL_OBS_EMIT_THROTTLED));
        }
    }
    CHECK(clock_reads(&clock) == reads + cfg.worker_count * cfg.attempts_per_worker);
    request_t poll = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &poll) == KEEL_OBS_OK);
    CHECK(poll.len == page_prefix && poll.body.page.count == 0 && poll.body.page.dropped == 0);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_DEGRADED);
    CHECK(keel_obs_emit(stub, 0, task_event(1, 1)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(keel_obs_health(stub, cfg.soft_pressure) == KEEL_OBS_OPEN);
    keel_obs_destroy(stub);
}

static void drop_newest_and_page_budget(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.ring_capacity = 4;
    cfg.attempts_per_worker = 8;
    cfg.page_units_per_worker = 5;
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t lease = open_lease(stub, &cfg, 21, default_ttl, site);
    for (uint32_t i = 0; i < 8; ++i)
        CHECK(keel_obs_emit(stub, 0, task_event(i, 1)) ==
              (i < 4 ? KEEL_OBS_EMIT_RECORDED : KEEL_OBS_EMIT_DROPPED));
    CHECK(keel_obs_emit(stub, 0, task_event(8, 1)) == KEEL_OBS_EMIT_THROTTLED);

    request_t first = poll_request(&cfg, lease.lease_id, 0, 2);
    CHECK(call_request(stub, &first) == KEEL_OBS_PARTIAL);
    CHECK(first.len == page_prefix + 2 * sizeof(keel_obs_event_rec_t));
    CHECK(first.body.page.count == 2 && first.body.page.dropped == 4);
    CHECK(first.body.page.records[0].entity_id == 0 && first.body.page.records[1].entity_id == 1);

    request_t second = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &second) == KEEL_OBS_PARTIAL);
    CHECK(second.body.page.count == 1 && second.body.page.records[0].entity_id == 2);
    request_t exhausted = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &exhausted) == KEEL_OBS_PARTIAL && exhausted.len == 0);

    for (uint32_t i = 0; i < cfg.page_units_per_worker; ++i) {
        request_t empty = poll_request(&cfg, lease.lease_id, 1, KEEL_OBS_PAGE_MAX);
        CHECK(call_request(stub, &empty) == KEEL_OBS_OK);
        CHECK(empty.len == page_prefix && empty.body.page.count == 0);
    }
    request_t no_units = poll_request(&cfg, lease.lease_id, 1, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &no_units) == KEEL_OBS_PARTIAL && no_units.len == 0);
    keel_obs_destroy(stub);
}

static void breaker_transitions(void) {
    test_clock_t clock = {.now = 1000};
    const keel_obs_config_t cfg = config_for(&clock);
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t initial = open_lease(stub, &cfg, 31, default_ttl, site);
    CHECK(keel_obs_health(stub, cfg.soft_pressure) == KEEL_OBS_DEGRADED);
    request_t degraded = open_request(&cfg, 32, default_ttl, site);
    CHECK(call_request(stub, &degraded) == KEEL_OBS_DENIED);
    CHECK(keel_obs_health(stub, cfg.soft_pressure) == KEEL_OBS_OPEN);
    request_t details = overview_request(&cfg);
    CHECK(call_request(stub, &details) == KEEL_OBS_OK);
    CHECK(details.body.overview.disabled_gen == 1);
    CHECK(details.body.overview.cooldown_until_ns == 1100);
    CHECK(details.body.overview.breaker_state == KEEL_OBS_OPEN);
    request_t retired = poll_request(&cfg, initial.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &retired) == KEEL_OBS_EXPIRED);

    advance_clock(&clock, cfg.cooldown_ns - 1);
    for (uint32_t key = 31; key <= 33; ++key) {
        request_t during = open_request(&cfg, key, default_ttl, site);
        CHECK(call_request(stub, &during) == KEEL_OBS_BREAKER_OPEN);
    }
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_OPEN);
    advance_clock(&clock, 1);
    request_t still_open = open_request(&cfg, 32, default_ttl, site);
    CHECK(call_request(stub, &still_open) == KEEL_OBS_BREAKER_OPEN);
    CHECK(keel_obs_health(stub, cfg.soft_pressure) == KEEL_OBS_OPEN);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_HALF_OPEN);
    const keel_obs_lease_t probe = open_lease(stub, &cfg, 32, default_ttl, site);
    CHECK(probe.expires_mono_ns == 1100 + cfg.probe_window_ns);
    CHECK(keel_obs_emit(stub, 1, task_event(99, 1)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(keel_obs_emit(stub, 0, task_event(1, 1)) == KEEL_OBS_EMIT_RECORDED);
    request_t another_probe = open_request(&cfg, 33, default_ttl, site);
    CHECK(call_request(stub, &another_probe) == KEEL_OBS_DENIED);
    advance_clock(&clock, cfg.probe_window_ns - 1);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_HALF_OPEN);
    advance_clock(&clock, 1);
    keel_obs_worker_tick(stub, 0);
    request_t after_probe = open_request(&cfg, 33, default_ttl, site);
    CHECK(call_request(stub, &after_probe) == KEEL_OBS_DENIED);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_CLOSED);

    CHECK(keel_obs_health(stub, cfg.hard_pressure) == KEEL_OBS_OPEN);
    advance_clock(&clock, cfg.cooldown_ns);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_HALF_OPEN);
    open_lease(stub, &cfg, 33, default_ttl, site);
    for (uint32_t i = 0; i < cfg.probe_units / 2; ++i)
        CHECK(keel_obs_emit(stub, 0, task_event(i, 0)) == KEEL_OBS_EMIT_FILTERED);
    CHECK(keel_obs_emit(stub, 0, task_event(44, 0)) == KEEL_OBS_EMIT_THROTTLED);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_OPEN);
    details = overview_request(&cfg);
    CHECK(call_request(stub, &details) == KEEL_OBS_OK);
    CHECK(details.body.overview.disabled_gen == 3);
    CHECK(details.body.overview.cooldown_until_ns == clock.now + cfg.cooldown_ns);
    keel_obs_destroy(stub);
}

static void lease_ttl_and_rate_limit(void) {
    test_clock_t clock = {.now = 1000};
    const keel_obs_config_t cfg = config_for(&clock);
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t original = open_lease(stub, &cfg, 41, 50, site);
    advance_clock(&clock, 49);
    const keel_obs_lease_t retry = open_lease(stub, &cfg, 41, 999, site);
    CHECK(retry.lease_id == original.lease_id && retry.expires_mono_ns == 1050);
    CHECK(keel_obs_emit(stub, 1, task_event(1, 1)) == KEEL_OBS_EMIT_RECORDED);
    advance_clock(&clock, 1);
    keel_obs_worker_tick(stub, 0);
    const uint64_t reads = clock_reads(&clock);
    CHECK(keel_obs_emit(stub, 1, task_event(2, 1)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(clock_reads(&clock) == reads);
    request_t stale = open_request(&cfg, 41, 999, site);
    CHECK(call_request(stub, &stale) == KEEL_OBS_EXPIRED);
    CHECK(stale.len == sizeof(keel_obs_lease_t) && stale.body.lease.lease_id == original.lease_id);
    CHECK(stale.body.lease.expires_mono_ns == original.expires_mono_ns);

    const keel_obs_lease_t fresh = open_lease(stub, &cfg, 42, default_ttl, site);
    request_t poll = poll_request(&cfg, fresh.lease_id, 1, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &poll) == KEEL_OBS_OK && poll.body.page.count == 0);
    request_t close = close_request(&cfg, fresh.lease_id);
    CHECK(call_request(stub, &close) == KEEL_OBS_OK);
    request_t churn = open_request(&cfg, 43, default_ttl, site);
    CHECK(call_request(stub, &churn) == KEEL_OBS_DENIED);
    advance_clock(&clock, cfg.budget_window_ns);
    CHECK(open_lease(stub, &cfg, 43, default_ttl, site).lease_id == fresh.lease_id + 1);

    clock.now = UINT64_MAX;
    request_t failed_clock = open_request(&cfg, 44, default_ttl, site);
    CHECK(call_request(stub, &failed_clock) == KEEL_OBS_UNAVAILABLE);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_OPEN);
    keel_obs_destroy(stub);
}

static void finite_idempotency_history(void) {
    test_clock_t clock = {.now = 1000};
    const keel_obs_config_t cfg = config_for(&clock);
    keel_obs_stub_t *stub = init_stub(&cfg);
    for (uint32_t i = 1; i <= KEEL_OBS_MAX_LEASE_KEYS; ++i) {
        const keel_obs_lease_t lease = open_lease(stub, &cfg, i, default_ttl, site);
        CHECK(lease.lease_id == i);
        request_t close = close_request(&cfg, lease.lease_id);
        CHECK(call_request(stub, &close) == KEEL_OBS_OK);
        advance_clock(&clock, cfg.budget_window_ns);
    }
    request_t full = open_request(&cfg, KEEL_OBS_MAX_LEASE_KEYS + 1, default_ttl, site);
    CHECK(call_request(stub, &full) == KEEL_OBS_DENIED);
    request_t old = open_request(&cfg, 1, default_ttl, site);
    CHECK(call_request(stub, &old) == KEEL_OBS_EXPIRED);
    CHECK(old.body.lease.lease_id == 1 && old.body.lease.expires_mono_ns == 1500);
    keel_obs_destroy(stub);
}

typedef struct {
    keel_obs_stub_t *stub;
    uint32_t attempts;
    bool done;
} ring_producer_t;

static TEST_THREAD_ENTRY produce_ring(void *context) {
    ring_producer_t *producer = context;
    for (uint32_t i = 1; i <= producer->attempts; ++i) {
        const keel_obs_emit_result_t result = keel_obs_emit(producer->stub, 0, task_event(i, 1));
        CHECK(result == KEEL_OBS_EMIT_RECORDED || result == KEEL_OBS_EMIT_DROPPED);
    }
    lock_test_state();
    producer->done = true;
    unlock_test_state();
    return 0;
}

static void concurrent_ring(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.attempts_per_worker = 150000;
    cfg.page_units_per_worker = 1000000;
    cfg.ring_capacity = 32;
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t lease = open_lease(stub, &cfg, 51, default_ttl, site);
    ring_producer_t producer = {.stub = stub, .attempts = cfg.attempts_per_worker};
    test_thread_t thread = start_thread(produce_ring, &producer);

    uint64_t last = 0;
    uint32_t seen = 0;
    for (;;) {
        lock_test_state();
        const bool finished = producer.done;
        unlock_test_state();
        request_t poll = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
        const keel_obs_status_t status = call_request(stub, &poll);
        CHECK(status == KEEL_OBS_OK || status == KEEL_OBS_PARTIAL);
        CHECK(poll.len >= page_prefix);
        const keel_obs_page_t *page = &poll.body.page;
        for (uint32_t j = 0; j < page->count; ++j) {
            const keel_obs_event_rec_t *rec = &page->records[j];
            CHECK(rec->entity_id > last && rec->worker_id == 0 && rec->site_id == site);
            CHECK(rec->generation == 31 && rec->request_tag == 22 && rec->event_kind == site);
            CHECK(rec->fields[0] == 1 && rec->fields[1] == 42 && rec->fields[2] == 0);
            last = rec->entity_id;
        }
        seen += page->count;
        if (page->count == 0) {
            if (finished) {
                CHECK(seen > 0 && seen + page->dropped == cfg.attempts_per_worker);
                break;
            }
            yield_thread();
        }
    }
    join_thread(thread);
    keel_obs_destroy(stub);
}

typedef struct {
    keel_obs_stub_t *stub;
    test_clock_t *clock;
} paused_producer_t;

static TEST_THREAD_ENTRY produce_in_flight(void *context) {
    paused_producer_t *producer = context;
    lock_test_state();
    producer->clock->paused_thread = current_thread();
    producer->clock->thread_registered = true;
    unlock_test_state();
    CHECK(keel_obs_emit(producer->stub, 0, task_event(222, 1)) == KEEL_OBS_EMIT_RECORDED);
    return 0;
}

static void in_flight_plan_reuse(void) {
    test_clock_t clock = {.now = 1000, .pause_enabled = true};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.ring_capacity = 32768;
    keel_obs_stub_t *stub = init_stub(&cfg);
    CHECK(keel_obs_emit(stub, 0, task_event(111, 1)) == KEEL_OBS_EMIT_INACTIVE);
    keel_obs_worker_tick(stub, 0);
    CHECK(clock_reads(&clock) == 0);
    const keel_obs_lease_t old = open_lease(stub, &cfg, 61, default_ttl, site);
    paused_producer_t producer = {.stub = stub, .clock = &clock};
    test_thread_t thread = start_thread(produce_in_flight, &producer);
    lock_test_state();
    while (!clock.entered)
        wait_for_state_change();
    unlock_test_state();

    request_t close = close_request(&cfg, old.lease_id);
    CHECK(call_request(stub, &close) == KEEL_OBS_OK);
    request_t blocked = open_request(&cfg, 62, default_ttl, site);
    advance_clock(&clock, cfg.budget_window_ns);
    CHECK(call_request(stub, &blocked) == KEEL_OBS_UNAVAILABLE);
    lock_test_state();
    clock.resume = true;
    signal_state_change();
    unlock_test_state();
    join_thread(thread);
    clock.pause_enabled = false;
    const uint64_t reads = clock_reads(&clock);
    CHECK(keel_obs_emit(stub, 0, task_event(333, 1)) == KEEL_OBS_EMIT_INACTIVE);
    keel_obs_worker_tick(stub, 0);
    CHECK(clock_reads(&clock) == reads);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_CLOSED);

    const keel_obs_lease_t fresh = open_lease(stub, &cfg, 62, default_ttl, site);
    CHECK(fresh.lease_id == old.lease_id + 1);
    request_t page = poll_request(&cfg, fresh.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &page) == KEEL_OBS_OK && page.body.page.count == 0);
    CHECK(keel_obs_emit(stub, 1, task_event(444, 1)) == KEEL_OBS_EMIT_RECORDED);
    page = poll_request(&cfg, fresh.lease_id, 1, KEEL_OBS_PAGE_MAX);
    CHECK(call_request(stub, &page) == KEEL_OBS_OK && page.body.page.count == 1);
    CHECK(page.body.page.records[0].entity_id == 444);
    keel_obs_destroy(stub);
}

#if defined(__APPLE__) || defined(__linux__)
static void ring_reservation_and_release(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.worker_count = 32;
    cfg.ring_capacity = 2048;
    const size_t slack = 1024 * 1024;
    const size_t ring_bytes = cfg.worker_count * cfg.ring_capacity * sizeof(keel_obs_event_rec_t);

    const size_t before = resident_memory_bytes();
    keel_obs_stub_t *stub = init_stub(&cfg);
    const size_t idle = resident_memory_bytes();
    CHECK(idle <= before + slack);

    const keel_obs_lease_t lease = open_lease(stub, &cfg, 63, default_ttl, site);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
    request_t close = close_request(&cfg, lease.lease_id);
    CHECK(call_request(stub, &close) == KEEL_OBS_OK);
    CHECK(resident_memory_bytes() <= idle + slack);

    advance_clock(&clock, cfg.budget_window_ns);
    const keel_obs_lease_t reused = open_lease(stub, &cfg, 64, default_ttl, site);
    CHECK(reused.lease_id == lease.lease_id + 1);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
    keel_obs_destroy(stub);
}

static void expired_lease_reclaimed_by_health(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.worker_count = 32;
    cfg.ring_capacity = 2048;
    const size_t slack = 1024 * 1024;
    const size_t ring_bytes = cfg.worker_count * cfg.ring_capacity * sizeof(keel_obs_event_rec_t);

    keel_obs_stub_t *stub = init_stub(&cfg);
    const size_t idle = resident_memory_bytes();
    const keel_obs_lease_t lease = open_lease(stub, &cfg, 71, 500, site);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);

    // No worker events or client requests may run before the health sample.
    advance_clock(&clock, 500);
    CHECK(keel_obs_health(stub, 0) == KEEL_OBS_CLOSED);
    CHECK(resident_memory_bytes() <= idle + slack);

    advance_clock(&clock, cfg.budget_window_ns);
    const keel_obs_lease_t fresh = open_lease(stub, &cfg, 72, default_ttl, site);
    CHECK(fresh.lease_id == lease.lease_id + 1);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
    keel_obs_destroy(stub);
}
#endif

#ifndef _WIN32
typedef struct {
    char directory[32];
    char path[sizeof(((struct sockaddr_un *)0)->sun_path)];
    keel_obs_stub_t *stub;
    int listener;
} test_socket_t;

static test_socket_t init_test_socket(const keel_obs_config_t *cfg) {
    test_socket_t server = {.directory = "/tmp/keel-obs-test.XXXXXXXX", .stub = init_stub(cfg)};
    CHECK(mkdtemp(server.directory));
    CHECK(snprintf(server.path, sizeof(server.path), "%s/control.sock", server.directory) > 0);
    server.listener = keel_obs_listen(server.stub, server.path);
    CHECK(server.listener >= 0);
    struct stat info = {0};
    CHECK(lstat(server.path, &info) == 0 && S_ISSOCK(info.st_mode));
    CHECK((info.st_mode & 0777) == 0600);
    return server;
}

static void destroy_test_socket(test_socket_t *server) {
    keel_obs_destroy(server->stub);
    CHECK(access(server->path, F_OK) != 0);
    CHECK(rmdir(server->directory) == 0);
}

static int connect_client(const test_socket_t *server) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    CHECK(fd >= 0);
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    memcpy(address.sun_path, server->path, strlen(server->path) + 1);
    CHECK(connect(fd, (const struct sockaddr *)&address, sizeof(address)) == 0);
    return fd;
}

static int serve(const test_socket_t *server) {
    struct pollfd ready = {server->listener, POLLIN, 0};
    CHECK(poll(&ready, 1, 2000) == 1);
    return keel_obs_serve_once(server->stub);
}

static keel_obs_wire_hdr_t make_header(const request_t *req) {
    keel_obs_wire_hdr_t hdr = {
        KEEL_OBS_WIRE_MAGIC, KEEL_OBS_WIRE_VERSION, (uint16_t)req->op,
        req->len, 0, UINT64_C(0x2fabc77c210), 0, 0,
    };
    hdr.crc32 = keel_obs_wire_crc32(&hdr, &req->body);
    return hdr;
}

static void send_request(int fd, const keel_obs_wire_hdr_t *hdr, const request_t *req) {
    CHECK(write(fd, hdr, 5) == 5);
    const unsigned char *tail = (const unsigned char *)hdr + 5;
    CHECK(write(fd, tail, sizeof(*hdr) - 5) == (ssize_t)(sizeof(*hdr) - 5));
    if (req->len)
        CHECK(write(fd, &req->body, req->len) == (ssize_t)req->len);
}

static keel_obs_status_t receive_reply(int fd, const keel_obs_wire_hdr_t *request,
                                       request_t *req) {
    keel_obs_wire_hdr_t hdr = {0};
    CHECK(recv(fd, &hdr, sizeof(hdr), MSG_WAITALL) == (ssize_t)sizeof(hdr));
    CHECK(hdr.magic == KEEL_OBS_WIRE_MAGIC && hdr.version == KEEL_OBS_WIRE_VERSION);
    CHECK(hdr.opcode == request->opcode && hdr.request_id == request->request_id);
    CHECK(hdr.flags == 0 && hdr.payload_len <= sizeof(req->body));
    if (hdr.payload_len)
        CHECK(recv(fd, &req->body, hdr.payload_len, MSG_WAITALL) == (ssize_t)hdr.payload_len);
    CHECK(hdr.crc32 == keel_obs_wire_crc32(&hdr, &req->body));
    char byte;
    CHECK(read(fd, &byte, 1) == 0);
    CHECK(close(fd) == 0);
    req->len = hdr.payload_len;
    return (keel_obs_status_t)hdr.status;
}

static keel_obs_status_t exchange_with_header(const test_socket_t *server, request_t *req,
                                               const keel_obs_wire_hdr_t *hdr) {
    const int fd = connect_client(server);
    send_request(fd, hdr, req);
    CHECK(serve(server) == 0);
    return receive_reply(fd, hdr, req);
}

static keel_obs_status_t exchange(const test_socket_t *server, request_t *req) {
    const keel_obs_wire_hdr_t hdr = make_header(req);
    return exchange_with_header(server, req, &hdr);
}

static void live_socket_round_trip(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    // Exercise CLOCK_MONOTONIC in the socket test. The deterministic TTL
    // boundaries are covered separately by lease_ttl_and_rate_limit.
    cfg.clock = NULL;
    cfg.max_ttl_ns = UINT64_C(2000000000);
    const uint64_t ttl = UINT64_C(1000000000);
    test_socket_t server = init_test_socket(&cfg);
    CHECK(keel_obs_serve_once(server.stub) == -1);

    request_t manifest = {.op = KEEL_OBS_OP_GET_MANIFEST};
    CHECK(exchange(&server, &manifest) == KEEL_OBS_OK);
    CHECK(manifest.len == sizeof(keel_obs_manifest_t));
    CHECK(memcmp(manifest.body.manifest.build_id, cfg.auth.build_id,
                 sizeof(cfg.auth.build_id)) == 0);
    CHECK(memcmp(manifest.body.manifest.sites, keel_obs_tier0_sites,
                 sizeof(keel_obs_tier0_sites)) == 0);

    request_t details = overview_request(&cfg);
    CHECK(exchange(&server, &details) == KEEL_OBS_OK);
    CHECK(details.len == sizeof(keel_obs_overview_t));
    CHECK(details.body.overview.breaker_state == KEEL_OBS_CLOSED);
    CHECK(details.body.overview.worker_count == cfg.worker_count);

    request_t wrong_build = open_request(&cfg, 71, ttl, site);
    wrong_build.body.open.auth.build_id[0] ^= 1;
    CHECK(exchange(&server, &wrong_build) == KEEL_OBS_DENIED && wrong_build.len == 0);
    request_t wrong_token = open_request(&cfg, 71, ttl, site);
    wrong_token.body.open.auth.token[KEEL_OBS_TOKEN_BYTES - 1] ^= 1;
    CHECK(exchange(&server, &wrong_token) == KEEL_OBS_DENIED && wrong_token.len == 0);

    request_t good = open_request(&cfg, 71, ttl, site);
    CHECK(exchange(&server, &good) == KEEL_OBS_OK && good.len == sizeof(keel_obs_lease_t));
    const keel_obs_lease_t lease = good.body.lease;
    request_t retry = open_request(&cfg, 71, ttl * 2, site);
    CHECK(exchange(&server, &retry) == KEEL_OBS_OK);
    CHECK(retry.body.lease.lease_id == lease.lease_id);
    CHECK(retry.body.lease.expires_mono_ns == lease.expires_mono_ns);
    CHECK(keel_obs_emit(server.stub, 0, task_event(123, 1)) == KEEL_OBS_EMIT_RECORDED);
    request_t page = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(exchange(&server, &page) == KEEL_OBS_OK);
    CHECK(page.len == page_prefix + sizeof(keel_obs_event_rec_t));
    CHECK(page.body.page.count == 1 && page.body.page.dropped == 0);
    CHECK(page.body.page.records[0].entity_id == 123 && page.body.page.records[0].fields[2] == 0);

    request_t close = close_request(&cfg, lease.lease_id);
    CHECK(exchange(&server, &close) == KEEL_OBS_OK && close.len == 0);
    request_t stale = poll_request(&cfg, lease.lease_id, 0, KEEL_OBS_PAGE_MAX);
    CHECK(exchange(&server, &stale) == KEEL_OBS_EXPIRED && stale.len == 0);

    request_t malformed = overview_request(&cfg);
    keel_obs_wire_hdr_t hdr = make_header(&malformed);
    hdr.crc32 ^= 1;
    CHECK(exchange_with_header(&server, &malformed, &hdr) == KEEL_OBS_BAD_REQUEST &&
          malformed.len == 0);
    hdr = make_header(&malformed);
    hdr.payload_len = KEEL_OBS_WIRE_MAX_PAYLOAD + 1;
    CHECK(exchange_with_header(&server, &malformed, &hdr) == KEEL_OBS_BAD_REQUEST);
    hdr = make_header(&malformed);
    hdr.flags = 1;
    hdr.crc32 = keel_obs_wire_crc32(&hdr, NULL);
    CHECK(exchange_with_header(&server, &malformed, &hdr) == KEEL_OBS_BAD_REQUEST);
    destroy_test_socket(&server);
}

static void socket_peer_policy_and_cooldown(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    {
        test_socket_t allowed = init_test_socket(&cfg);
        CHECK(keel_obs_health(allowed.stub, cfg.hard_pressure) == KEEL_OBS_OPEN);
        for (uint32_t key = 81; key <= 82; ++key) {
            const pid_t child = fork();
            CHECK(child >= 0);
            if (child == 0) {
                int fd = connect_client(&allowed);
                request_t req = open_request(&cfg, key, default_ttl, site);
                const keel_obs_wire_hdr_t hdr = make_header(&req);
                send_request(fd, &hdr, &req);
                CHECK(receive_reply(fd, &hdr, &req) == KEEL_OBS_BREAKER_OPEN);
                _exit(0);
            }
            CHECK(serve(&allowed) == 0);
            int status;
            CHECK(waitpid(child, &status, 0) == child);
            CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
        }
        destroy_test_socket(&allowed);
    }
    cfg.peer_uid_configured = true;
    cfg.peer_uid = (uint32_t)geteuid() ^ 1u;
    test_socket_t denied = init_test_socket(&cfg);
    // The same client can connect through the 0600 pathname, but the kernel
    // UID differs from trusted policy. The server closes before reading a frame.
    int fd = connect_client(&denied);
    CHECK(serve(&denied) == -1);
    char byte;
    CHECK(read(fd, &byte, 1) == 0);
    CHECK(close(fd) == 0);
    destroy_test_socket(&denied);
}

static TEST_THREAD_ENTRY serve_stub_in_thread(void *context) {
    CHECK(serve(context) == 0);
    return NULL;
}

static void uds_client_round_trip_and_paths(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = init_test_socket(&cfg);
    const int dir = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    CHECK(dir >= 0);
    keel_obs_uds_identity_t identity;
    CHECK(keel_obs_uds_identify(dir, "control.sock", &identity));

    request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    keel_obs_wire_hdr_t hdr = make_header(&req);
    unsigned char tx[sizeof(hdr) + 1];
    unsigned char rx[sizeof(hdr) + sizeof(keel_obs_manifest_t) + 1];
    memcpy(tx + 1, &hdr, sizeof(hdr));
    const test_thread_t thread = start_thread(serve_stub_in_thread, &server);
    CHECK(keel_obs_uds_exchange(dir, "control.sock", &identity, 2000,
                                tx + 1, sizeof(hdr), rx + 1, sizeof(rx) - 1) == sizeof(rx) - 1);
    join_thread(thread);
    keel_obs_wire_hdr_t reply;
    memcpy(&reply, rx + 1, sizeof(reply));
    CHECK(reply.status == KEEL_OBS_OK && reply.payload_len == sizeof(keel_obs_manifest_t));
    const unsigned char *manifest = rx + 1 + sizeof(reply);
    CHECK(memcmp(manifest + offsetof(keel_obs_manifest_t, build_id),
                 cfg.auth.build_id, sizeof(cfg.auth.build_id)) == 0);

    char long_name[256];
    memset(long_name, 'x', sizeof(long_name) - 1);
    long_name[sizeof(long_name) - 1] = '\0';
    CHECK(symlinkat("control.sock", dir, "link.sock") == 0);
    const int file = openat(dir, "file.sock", O_WRONLY | O_CREAT | O_EXCL, 0600);
    CHECK(file >= 0);
    const char *invalid[] = {NULL, "", ".", "..", "control.sock/", "./control.sock",
                             "sub\\control.sock", server.path, long_name, "link.sock", "file.sock"};
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i)
        CHECK(keel_obs_uds_exchange(dir, invalid[i], &identity, 2000,
                                    &hdr, sizeof(hdr), rx, sizeof(rx)) == 0);
    CHECK(!keel_obs_uds_identify(file, "control.sock", &identity));
    CHECK(!keel_obs_uds_identify(AT_FDCWD, "control.sock", &identity));
    CHECK(fchmod(dir, 0770) == 0);
    CHECK(!keel_obs_uds_identify(dir, "control.sock", &identity));
    CHECK(fchmod(dir, 0700) == 0);
    CHECK(fchmodat(dir, "control.sock", 0660, 0) == 0);
    CHECK(!keel_obs_uds_identify(dir, "control.sock", &identity));
    CHECK(fchmodat(dir, "control.sock", 0600, 0) == 0);

    keel_obs_uds_identity_t wrong = identity;
    wrong.inode ^= 1;
    CHECK(keel_obs_uds_exchange(dir, "control.sock", &wrong, 2000,
                                &hdr, sizeof(hdr), rx, sizeof(rx)) == 0);
    CHECK(keel_obs_uds_exchange(dir, "control.sock", &identity, 0,
                                &hdr, sizeof(hdr), rx, sizeof(rx)) == 0);
    hdr.crc32 ^= 1;
    CHECK(keel_obs_uds_exchange(dir, "control.sock", &identity, 2000,
                                &hdr, sizeof(hdr), rx, sizeof(rx)) == 0);
    struct pollfd pending = {server.listener, POLLIN, 0};
    CHECK(poll(&pending, 1, 0) == 0);
    CHECK(close(file) == 0);
    CHECK(unlinkat(dir, "file.sock", 0) == 0);
    CHECK(unlinkat(dir, "link.sock", 0) == 0);
    CHECK(close(dir) == 0);
    destroy_test_socket(&server);
}

#ifdef __linux__
static void uds_client_linux_basename_limit(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = {.directory = "/tmp/XXXXXX", .stub = init_stub(&cfg)};
    CHECK(mkdtemp(server.directory));
    const int dir = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    CHECK(dir >= 0);
    const int prefix_length = snprintf(NULL, 0, "/proc/self/fd/%d/", dir);
    CHECK(prefix_length > 0 && (size_t)prefix_length < sizeof(server.path) - 1);
    const size_t max_name = sizeof(server.path) - (size_t)prefix_length - 1;
    char long_name[96];
    memset(long_name, 'x', sizeof(long_name) - 1);
    long_name[sizeof(long_name) - 1] = '\0';
    CHECK(max_name < strlen(long_name));
    char name[sizeof(long_name)];
    memcpy(name, long_name, max_name);
    name[max_name] = '\0';
    const int path_length = snprintf(server.path, sizeof(server.path), "%s/%s",
                                     server.directory, name);
    CHECK(path_length > 0 && (size_t)path_length < sizeof(server.path));
    server.listener = keel_obs_listen(server.stub, server.path);
    CHECK(server.listener >= 0);

    keel_obs_uds_identity_t identity;
    CHECK(keel_obs_uds_identify(dir, name, &identity));
    const request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    const keel_obs_wire_hdr_t hdr = make_header(&req);
    unsigned char reply[sizeof(hdr) + sizeof(keel_obs_manifest_t)];
    const test_thread_t thread = start_thread(serve_stub_in_thread, &server);
    CHECK(keel_obs_uds_exchange(dir, name, &identity, 2000,
                                &hdr, sizeof(hdr), reply, sizeof(reply)) == sizeof(reply));
    join_thread(thread);

    CHECK(renameat(dir, name, dir, long_name) == 0);
    CHECK(!keel_obs_uds_identify(dir, long_name, &identity));
    CHECK(keel_obs_uds_exchange(dir, long_name, &identity, 2000,
                                &hdr, sizeof(hdr), reply, sizeof(reply)) == 0);
    CHECK(renameat(dir, long_name, dir, name) == 0);
    CHECK(close(dir) == 0);
    destroy_test_socket(&server);
}
#endif

#ifdef __APPLE__
static void unexpected_connector_fork(void) {
    _exit(73);
}

static void uds_client_independent_of_child_handling(void) {
    const pid_t child = fork();
    CHECK(child >= 0);
    if (child == 0) {
        struct sigaction ignore_children = {.sa_handler = SIG_IGN, .sa_flags = SA_NOCLDWAIT};
        CHECK(sigemptyset(&ignore_children.sa_mask) == 0);
        CHECK(sigaction(SIGCHLD, &ignore_children, NULL) == 0);
        CHECK(pthread_atfork(unexpected_connector_fork, NULL, NULL) == 0);
        uds_client_round_trip_and_paths();
        _exit(0);
    }
    int status;
    CHECK(waitpid(child, &status, 0) == child);
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
}
#endif

typedef enum {
    UDS_OVERSIZED, UDS_SMALL_BUFFER, UDS_BAD_CRC, UDS_WRONG_REQUEST, UDS_MOVED, UDS_SILENT
} uds_reply_case_t;

typedef struct {
    int listener;
    int directory;
    uds_reply_case_t kind;
} uds_reply_test_t;

static TEST_THREAD_ENTRY serve_test_reply(void *context) {
    const uds_reply_test_t *test = context;
    struct pollfd ready = {test->listener, POLLIN, 0};
    CHECK(poll(&ready, 1, 3000) == 1);
    const int peer = accept(test->listener, NULL, NULL);
    CHECK(peer >= 0);
    // Darwin can inherit O_NONBLOCK from the listener. Wait for the client's request.
    CHECK(fcntl(peer, F_SETFL, 0) == 0);
    const struct timeval timeout = {3, 0};
    CHECK(setsockopt(peer, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0);
    keel_obs_wire_hdr_t hdr;
    CHECK(recv(peer, &hdr, sizeof(hdr), MSG_WAITALL) == (ssize_t)sizeof(hdr));
    CHECK(hdr.opcode == KEEL_OBS_OP_GET_MANIFEST && hdr.payload_len == 0);
    if (test->kind == UDS_SILENT) {
        char extra;
        CHECK(recv(peer, &extra, 1, 0) == 0);
    } else {
        const char payload[] = "ok";
        hdr.payload_len = sizeof(payload);
        if (test->kind == UDS_WRONG_REQUEST)
            ++hdr.request_id;
        hdr.crc32 = keel_obs_wire_crc32(&hdr, payload);
        if (test->kind == UDS_BAD_CRC)
            hdr.crc32 ^= 1;
        if (test->kind == UDS_OVERSIZED)
            hdr.payload_len = KEEL_OBS_WIRE_MAX_PAYLOAD + 1;
        if (test->kind == UDS_MOVED)
            CHECK(renameat(test->directory, "control.sock", test->directory, "moved.sock") == 0);
        unsigned char frame[sizeof(hdr) + sizeof(payload)];
        memcpy(frame, &hdr, sizeof(hdr));
        memcpy(frame + sizeof(hdr), payload, sizeof(payload));
        CHECK(write(peer, frame, sizeof(frame)) == (ssize_t)sizeof(frame));
    }
    CHECK(close(peer) == 0);
    return NULL;
}

static void uds_client_rejects_bad_replies(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = init_test_socket(&cfg);
    const int dir = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    CHECK(dir >= 0);
    keel_obs_uds_identity_t identity;
    CHECK(keel_obs_uds_identify(dir, "control.sock", &identity));
    const request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    const keel_obs_wire_hdr_t hdr = make_header(&req);
    for (uds_reply_case_t kind = UDS_OVERSIZED; kind <= UDS_SILENT; ++kind) {
        uds_reply_test_t test = {server.listener, dir, kind};
        const test_thread_t thread = start_thread(serve_test_reply, &test);
        unsigned char rx[sizeof(hdr) + KEEL_OBS_WIRE_MAX_PAYLOAD + 1];
        unsigned char *payload = rx + sizeof(hdr);
        *payload = 0xa5;
        const size_t capacity = kind == UDS_SMALL_BUFFER ? sizeof(hdr) + 1 : sizeof(rx);
        const uint32_t timeout = kind == UDS_SILENT ? 500 : 2000;
        CHECK(keel_obs_uds_exchange(dir, "control.sock", &identity, timeout,
                                    &hdr, sizeof(hdr), rx, capacity) == 0);
        if (kind == UDS_OVERSIZED || kind == UDS_SMALL_BUFFER)
            CHECK(*payload == 0xa5);
        join_thread(thread);
        if (kind == UDS_MOVED)
            CHECK(renameat(dir, "moved.sock", dir, "control.sock") == 0);
    }
    CHECK(close(dir) == 0);
    destroy_test_socket(&server);
}

typedef struct {
    int directory;
    keel_obs_uds_identity_t identity;
    keel_obs_wire_hdr_t request;
} uds_cancel_test_t;

static void *exchange_until_canceled(void *context) {
    const uds_cancel_test_t *test = context;
    keel_obs_wire_hdr_t reply;
    keel_obs_uds_exchange(test->directory, "control.sock", &test->identity, 5000,
                          &test->request, sizeof(test->request), &reply, sizeof(reply));
    return NULL;
}

static void cancel_exchange_thread(pthread_t thread) {
    void *result;
    CHECK(pthread_cancel(thread) == 0);
    CHECK(pthread_join(thread, &result) == 0);
    CHECK(result == PTHREAD_CANCELED);
}

static void uds_client_cancellation_closes_socket(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = init_test_socket(&cfg);
    const request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    uds_cancel_test_t test = {
        .directory = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC),
        .request = make_header(&req),
    };
    CHECK(keel_obs_uds_identify(test.directory, "control.sock", &test.identity));
    const pthread_t thread = start_thread(exchange_until_canceled, &test);
    struct pollfd ready = {server.listener, POLLIN, 0};
    CHECK(poll(&ready, 1, 3000) == 1);
    const int peer = accept(server.listener, NULL, NULL);
    CHECK(peer >= 0);
    CHECK(fcntl(peer, F_SETFL, 0) == 0);
    const struct timeval timeout = {3, 0};
    CHECK(setsockopt(peer, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0);
    keel_obs_wire_hdr_t request;
    CHECK(recv(peer, &request, sizeof(request), MSG_WAITALL) == (ssize_t)sizeof(request));
    CHECK(request.request_id == test.request.request_id);
    cancel_exchange_thread(thread);
    char extra;
    CHECK(recv(peer, &extra, 1, MSG_DONTWAIT) == 0);
    CHECK(close(peer) == 0);
    CHECK(close(test.directory) == 0);
    destroy_test_socket(&server);
}

#ifdef __APPLE__
static bool delay_uds_write_ready;
static bool stall_uds_connector;
static int uds_connector_reader = -1;

/* Override poll in the static runtime to control the two wait boundaries. */
int poll(struct pollfd *fds, nfds_t count, int timeout) {
    int (*system_poll)(struct pollfd *, nfds_t, int);
    void *symbol = dlsym(RTLD_NEXT, "poll");
    CHECK(symbol && sizeof(system_poll) == sizeof(symbol));
    memcpy(&system_poll, &symbol, sizeof(system_poll));
    if (stall_uds_connector && count == 1 && fds[0].events == POLLIN) {
        struct stat info;
        CHECK(fstat(fds[0].fd, &info) == 0 && S_ISFIFO(info.st_mode));
        lock_test_state();
        uds_connector_reader = fds[0].fd;
        signal_state_change();
        unlock_test_state();
        return system_poll(NULL, 0, timeout);
    }
    const int ready = system_poll(fds, count, timeout);
    if (delay_uds_write_ready && ready > 0 && count == 1 && fds[0].events == POLLOUT) {
        delay_uds_write_ready = false;
        CHECK(system_poll(NULL, 0, timeout + 5) == 0);
    }
    return ready;
}

static void uds_client_cancellation_closes_connector_reader(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = init_test_socket(&cfg);
    const request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    uds_cancel_test_t test = {
        .directory = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC),
        .request = make_header(&req),
    };
    CHECK(keel_obs_uds_identify(test.directory, "control.sock", &test.identity));
    stall_uds_connector = true;
    const pthread_t thread = start_thread(exchange_until_canceled, &test);
    struct timespec wait_until;
    CHECK(clock_gettime(CLOCK_REALTIME, &wait_until) == 0);
    wait_until.tv_sec += 6;
    lock_test_state();
    while (uds_connector_reader < 0)
        CHECK(pthread_cond_timedwait(&test_changed, &test_lock, &wait_until) == 0);
    unlock_test_state();
    cancel_exchange_thread(thread);
    stall_uds_connector = false;
    CHECK(fcntl(uds_connector_reader, F_GETFD) < 0 && errno == EBADF);
    CHECK(close(test.directory) == 0);
    destroy_test_socket(&server);
}

static void uds_client_rejects_late_write_readiness(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    test_socket_t server = init_test_socket(&cfg);
    const int dir = open(server.directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    keel_obs_uds_identity_t identity;
    CHECK(keel_obs_uds_identify(dir, "control.sock", &identity));
    const request_t req = {.op = KEEL_OBS_OP_GET_MANIFEST};
    const keel_obs_wire_hdr_t request = make_header(&req);
    keel_obs_wire_hdr_t reply;
    delay_uds_write_ready = true;
    CHECK(keel_obs_uds_exchange(dir, "control.sock", &identity, 500,
                                &request, sizeof(request), &reply, sizeof(reply)) == 0);
    CHECK(!delay_uds_write_ready);
    const int peer = accept(server.listener, NULL, NULL);
    CHECK(peer >= 0);
    char extra;
    CHECK(recv(peer, &extra, 1, MSG_DONTWAIT) == 0);
    CHECK(close(peer) == 0);
    CHECK(close(dir) == 0);
    destroy_test_socket(&server);
}
#endif

static void check_audit_contents(const char *path, const char *expected) {
    const int fd = open(path, O_RDONLY | O_CLOEXEC);
    CHECK(fd >= 0);
    char actual[128];
    const ssize_t length = read(fd, actual, sizeof(actual));
    CHECK(length == (ssize_t)strlen(expected));
    CHECK(memcmp(actual, expected, (size_t)length) == 0);
    CHECK(close(fd) == 0);
}

static void append_torn_audit_tail(const char *path) {
    const int fd = open(path, O_WRONLY | O_APPEND | O_CLOEXEC);
    CHECK(fd >= 0);
    char data[4200];
    memset(data, 'x', sizeof(data));
    CHECK(write(fd, data, sizeof(data)) == (ssize_t)sizeof(data));
    CHECK(close(fd) == 0);
}

#ifdef __APPLE__
static bool lower_audit_limit_after_query;
static rlim_t lowered_audit_limit;
static bool fail_audit_directory_sync;
static bool audit_file_synced;

int fsync(int fd) {
    int (*system_fsync)(int);
    void *symbol = dlsym(RTLD_NEXT, "fsync");
    CHECK(symbol && sizeof(system_fsync) == sizeof(symbol));
    memcpy(&system_fsync, &symbol, sizeof(system_fsync));
    if (fail_audit_directory_sync) {
        struct stat info;
        CHECK(fstat(fd, &info) == 0);
        if (S_ISDIR(info.st_mode)) {
            CHECK(audit_file_synced);
            fail_audit_directory_sync = false;
            errno = EIO;
            return -1;
        }
        CHECK(S_ISREG(info.st_mode));
        const int result = system_fsync(fd);
        audit_file_synced = result == 0;
        return result;
    }
    return system_fsync(fd);
}

static volatile sig_atomic_t audit_file_limit_signaled;

static void audit_file_limit_handler(int signo) {
    (void)signo;
    audit_file_limit_signaled = 1;
}

/* The runtime is linked statically. Return the old limit to its precheck
 * while making the following file operation see the new limit. */
int getrlimit(int resource, struct rlimit *limit) {
    int (*system_getrlimit)(int, struct rlimit *);
    void *symbol = dlsym(RTLD_NEXT, "getrlimit");
    CHECK(symbol && sizeof(system_getrlimit) == sizeof(symbol));
    memcpy(&system_getrlimit, &symbol, sizeof(system_getrlimit));
    const int result = system_getrlimit(resource, limit);
    if (result == 0 && resource == RLIMIT_FSIZE && lower_audit_limit_after_query) {
        int cancel_state;
        CHECK(pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) == 0);
        CHECK(cancel_state == PTHREAD_CANCEL_DISABLE);
        lower_audit_limit_after_query = false;
        struct rlimit lowered = *limit;
        lowered.rlim_cur = lowered_audit_limit;
        CHECK(setrlimit(RLIMIT_FSIZE, &lowered) == 0);
    }
    return result;
}
#endif

typedef struct {
    const char *path;
    const char *record;
    size_t length;
} audit_append_test_t;

#ifdef __APPLE__
static const char *audit_fork_path;

static void append_audit_from_fork_prepare(void) {
    const char record[] = "{\"from_fork_prepare\":true}\n";
    CHECK(keel_obs_audit_append(audit_fork_path, record, sizeof(record) - 1));
}

static void *append_audit_with_fork_prepare(void *context) {
    const audit_append_test_t *test = context;
    CHECK(keel_obs_audit_append(test->path, test->record, test->length));
    return NULL;
}
#endif

static void *reject_limited_audit_append(void *context) {
    const audit_append_test_t *test = context;
    CHECK(!keel_obs_audit_append(test->path, test->record, test->length));
    int cancel_state;
    CHECK(pthread_setcancelstate(PTHREAD_CANCEL_ENABLE, &cancel_state) == 0);
    CHECK(cancel_state == PTHREAD_CANCEL_ENABLE);
    sigset_t mask;
    CHECK(pthread_sigmask(SIG_SETMASK, NULL, &mask) == 0);
    CHECK(sigismember(&mask, SIGXFSZ) == 0);
    return NULL;
}

static void audit_append_repair(void) {
    char dir[] = "/tmp/keel-obs-audit.XXXXXXXX";
    CHECK(mkdtemp(dir));
    char path[64], link[64], fifo[64];
    CHECK(snprintf(path, sizeof(path), "%s/log", dir) > 0);
    CHECK(snprintf(link, sizeof(link), "%s/link", dir) > 0);
    CHECK(snprintf(fifo, sizeof(fifo), "%s/fifo", dir) > 0);
    const char first[] = "{\"record\":1}\n";
    const char next[] = "{\"record\":2}\n";
    const char complete[] = "{\"record\":1}\n{\"record\":2}\n";
#ifdef __APPLE__
    fail_audit_directory_sync = true;
    CHECK(!keel_obs_audit_append(path, first, sizeof(first) - 1));
    CHECK(!fail_audit_directory_sync);
    check_audit_contents(path, "");
    CHECK(unlink(path) == 0);

    const pid_t success_child = fork();
    CHECK(success_child >= 0);
    if (success_child == 0) {
        alarm(5);
        struct rlimit limit;
        CHECK(getrlimit(RLIMIT_FSIZE, &limit) == 0);
        limit.rlim_cur = limit.rlim_max;
        CHECK(setrlimit(RLIMIT_FSIZE, &limit) == 0);
        struct sigaction action = {.sa_handler = SIG_DFL};
        CHECK(sigemptyset(&action.sa_mask) == 0);
        CHECK(sigaction(SIGXFSZ, &action, NULL) == 0);
        action.sa_handler = SIG_IGN;
        CHECK(sigaction(SIGCHLD, &action, NULL) == 0);
        audit_fork_path = path;
        CHECK(pthread_atfork(append_audit_from_fork_prepare, NULL, NULL) == 0);
        /* Keep the main thread eligible for the alarm if the append stalls. */
        audit_append_test_t test = {path, first, sizeof(first) - 1};
        join_thread(start_thread(append_audit_with_fork_prepare, &test));
        CHECK(sigaction(SIGXFSZ, NULL, &action) == 0 && action.sa_handler == SIG_DFL);
        _exit(0);
    }
    int success_status;
    CHECK(waitpid(success_child, &success_status, 0) == success_child);
    CHECK(WIFEXITED(success_status) && WEXITSTATUS(success_status) == 0);
#else
    CHECK(keel_obs_audit_append(path, first, sizeof(first) - 1));
#endif
    struct stat info;
    CHECK(stat(path, &info) == 0 && (info.st_mode & 0777) == 0600);
    CHECK(symlink("log", link) == 0);
    CHECK(mkfifo(fifo, 0600) == 0);
    CHECK(!keel_obs_audit_append(link, next, sizeof(next) - 1));
    CHECK(!keel_obs_audit_append(fifo, next, sizeof(next) - 1));
    CHECK(!keel_obs_audit_append(dir, next, sizeof(next) - 1));
    CHECK(!keel_obs_audit_append(path, next, sizeof(next) - 2));
    CHECK(!keel_obs_audit_append(path, complete, sizeof(complete) - 1));
    check_audit_contents(path, first);

    const rlim_t boundary = sizeof(first) - 1;
    const struct {
        rlim_t limit;
        bool torn_tail;
        rlim_t lower_to;
        bool custom_handler;
    } cases[] = {
        {boundary, true, 0, false},
        {boundary + 3, true, 0, false},
#ifdef __linux__
        {boundary - 1, true, 0, false},             /* Shrink even above the limit. */
#endif
#ifdef __APPLE__
        {boundary + 3, false, boundary, false},     /* Reject the append after precheck. */
        {boundary + 3, true, boundary - 1, false},  /* Reject tail repair after precheck. */
        {boundary + 3, false, boundary, true},      /* Preserve the host's handler. */
#endif
    };
    for (size_t i = 0; i < ARRAY_COUNT(cases); ++i) {
        if (cases[i].torn_tail)
            append_torn_audit_tail(path);
        CHECK(stat(path, &info) == 0);
        const off_t initial_size = info.st_size;
        const pid_t child = fork();
        CHECK(child >= 0);
        if (child == 0) {
            struct rlimit limit;
            CHECK(getrlimit(RLIMIT_FSIZE, &limit) == 0);
            limit.rlim_cur = cases[i].limit;
            struct sigaction action = {.sa_handler = SIG_DFL};
#ifdef __APPLE__
            if (cases[i].custom_handler)
                action.sa_handler = audit_file_limit_handler;
#endif
            void (*expected_handler)(int) = action.sa_handler;
            sigset_t file_size_signal;
            CHECK(sigemptyset(&action.sa_mask) == 0);
            CHECK(sigaction(SIGXFSZ, &action, NULL) == 0);
            CHECK(sigemptyset(&file_size_signal) == 0);
            CHECK(sigaddset(&file_size_signal, SIGXFSZ) == 0);
            CHECK(pthread_sigmask(SIG_UNBLOCK, &file_size_signal, NULL) == 0);
            CHECK(setrlimit(RLIMIT_FSIZE, &limit) == 0);
            audit_append_test_t test = {path, next, sizeof(next) - 1};
#ifdef __APPLE__
            if (cases[i].lower_to) {
                lowered_audit_limit = cases[i].lower_to;
                lower_audit_limit_after_query = true;
                /* Keep another thread eligible to receive process-directed SIGXFSZ. */
                join_thread(start_thread(reject_limited_audit_append, &test));
                CHECK(!lower_audit_limit_after_query);
            } else
#endif
                reject_limited_audit_append(&test);
#ifdef __APPLE__
            CHECK(!audit_file_limit_signaled);
#endif
            CHECK(sigaction(SIGXFSZ, NULL, &action) == 0);
            CHECK(action.sa_handler == expected_handler);
            _exit(0);
        }
        int status;
        CHECK(waitpid(child, &status, 0) == child);
        CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
        if (cases[i].lower_to && cases[i].torn_tail) {
            CHECK(stat(path, &info) == 0 && info.st_size == initial_size);
        } else {
            check_audit_contents(path, first);
        }
    }

    append_torn_audit_tail(path);
    CHECK(keel_obs_audit_append(path, next, sizeof(next) - 1));
    check_audit_contents(path, complete);
    CHECK(unlink(fifo) == 0);
    CHECK(unlink(link) == 0);
    CHECK(unlink(path) == 0);
    CHECK(rmdir(dir) == 0);
}

typedef struct {
    sigset_t signals;
    bool ready;
} stop_signal_test_t;

static void *receive_stop_signal(void *context) {
    stop_signal_test_t *test = context;
    CHECK(pthread_sigmask(SIG_UNBLOCK, &test->signals, NULL) == 0);
    lock_test_state();
    test->ready = true;
    signal_state_change();
    unlock_test_state();
    while (!keel_obs_stop_requested())
        yield_thread();
    return NULL;
}

static void stop_signals_set_sticky_flag(void) {
    const int signals[] = {SIGINT, SIGTERM};
    CHECK(!keel_obs_stop_requested());
    for (size_t i = 0; i < ARRAY_COUNT(signals); ++i) {
        const pid_t child = fork();
        CHECK(child >= 0);
        if (child == 0) {
            alarm(5);
            stop_signal_test_t test = {0};
            CHECK(sigemptyset(&test.signals) == 0);
            CHECK(sigaddset(&test.signals, signals[i]) == 0);
            CHECK(pthread_sigmask(SIG_BLOCK, &test.signals, NULL) == 0);
            CHECK(keel_obs_install_stop_signals() == 0);
            CHECK(!keel_obs_stop_requested());
            const pthread_t worker = start_thread(receive_stop_signal, &test);
            lock_test_state();
            while (!test.ready)
                wait_for_state_change();
            unlock_test_state();
            CHECK(kill(getpid(), signals[i]) == 0);
            while (!keel_obs_stop_requested())
                yield_thread();
            join_thread(worker);
            CHECK(keel_obs_install_stop_signals() == 0);
            CHECK(keel_obs_stop_requested());
            _exit(0);
        }
        int status;
        CHECK(waitpid(child, &status, 0) == child);
        CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
        CHECK(!keel_obs_stop_requested());
    }
}
#endif

static keel_obs_status_t request_ring_window(keel_obs_stub_t *stub, keel_obs_poll_req_t args,
                                              keel_obs_read_page_t *page) {
    request_t request = {.len = sizeof(args), .op = KEEL_OBS_OP_POLL_RING};
    request.body.poll = args;
    const uint32_t mode = KEEL_OBS_POLL_WINDOW;
    memcpy(request.body.evidence + request.len, &mode, sizeof(mode));
    request.len += sizeof(mode);
    keel_obs_status_t status = call_request(stub, &request);
    if (status == KEEL_OBS_OK) {
        CHECK(request.len >= KEEL_OBS_READ_PAGE_WIRE_PREFIX);
        memcpy(page, request.body.evidence, KEEL_OBS_READ_PAGE_WIRE_PREFIX);
        CHECK(page->count <= KEEL_OBS_PAGE_MAX);
        const size_t records = page->count * sizeof(page->records[0]);
        CHECK(request.len == KEEL_OBS_READ_PAGE_WIRE_PREFIX + records);
        memcpy(page->records, request.body.evidence + KEEL_OBS_READ_PAGE_WIRE_PREFIX, records);
    }
    return status;
}

static void windowed_ring(void) {
    test_clock_t clock = {.now = 1000};
    keel_obs_config_t cfg = config_for(&clock);
    cfg.ring_capacity = 4;
    cfg.attempts_per_worker = 8;
    cfg.page_units_per_worker = 5;
    keel_obs_stub_t *stub = init_stub(&cfg);
    const keel_obs_lease_t lease = open_lease(stub, &cfg, 21, default_ttl, site);
    for (uint32_t i = 0; i < 6; ++i)
        CHECK(keel_obs_emit(stub, 0, task_event(i, 1)) ==
              (i < 4 ? KEEL_OBS_EMIT_RECORDED : KEEL_OBS_EMIT_DROPPED));

    keel_obs_poll_req_t args = {cfg.auth, lease.lease_id, 0, 2};
    keel_obs_read_page_t page = {0};
    CHECK(request_ring_window(stub, args, &page) == KEEL_OBS_OK);
    CHECK(page.count == 2 && page.records[0].entity_id == 0 && page.records[1].entity_id == 1);
    CHECK(page.window.oldest_readable_seq == 0 && page.window.write_high_water_seq == 4);
    CHECK(page.window.dropped == 2 && page.window.state == KEEL_OBS_READ_MORE);

    CHECK(keel_obs_emit(stub, 0, task_event(6, 1)) == KEEL_OBS_EMIT_RECORDED);
    CHECK(request_ring_window(stub, args, &page) == KEEL_OBS_OK);
    CHECK(page.count == 1 && page.records[0].entity_id == 2);
    CHECK(page.window.oldest_readable_seq == 2 && page.window.write_high_water_seq == 5);
    CHECK(page.window.dropped == 2 && page.window.state == KEEL_OBS_READ_BUDGET_EXHAUSTED);
    CHECK(request_ring_window(stub, args, &page) == KEEL_OBS_OK);
    CHECK(page.count == 0 && page.window.oldest_readable_seq == 3);
    CHECK(page.window.state == KEEL_OBS_READ_BUDGET_EXHAUSTED);

    args.worker_id = 1;
    CHECK(request_ring_window(stub, args, &page) == KEEL_OBS_OK);
    CHECK(page.count == 0 && page.window.oldest_readable_seq == 0);
    CHECK(page.window.write_high_water_seq == 0 && page.window.state == KEEL_OBS_READ_DONE);
    ++args.lease_id;
    CHECK(request_ring_window(stub, args, &page) == KEEL_OBS_EXPIRED);
    CHECK(page.window.state == KEEL_OBS_READ_DONE);
    keel_obs_destroy(stub);
}

void keel_sched_obs_set_resource_wait_hook_for_test(void (*fn)(void *), void *arg);

typedef enum { RESOURCE_LOCK, RESOURCE_SEND, RESOURCE_RECEIVE } wait_resource_t;
typedef struct {
    wait_resource_t resource;
    keel_comutex_t mutex;
    keel_mpmc_chan_t *channel;
    keel_completion_t started, delivered, resumed, finish;
    bool cancel_park, switched;
} resource_wait_t;

static int64_t wait_edge_deadline(void) {
    return (int64_t)keel_monotonic_now_ns() + INT64_C(5000000000);
}

static void resource_switch(void *ctx, keel_switch_stage_t stage) {
    resource_wait_t *test = ctx;
    if (stage == KEEL_SWITCH_AFTER_RETURN) test->switched = true;
    if (stage == KEEL_SWITCH_BEFORE_PARK && !test->cancel_park)
        keel_completion_signal(&test->started);
}

static void resource_wait_hook(void *ctx) {
    resource_wait_t *test = ctx;
    keel_completion_signal(&test->started);
    const int64_t deadline = wait_edge_deadline();
    while (!keel_completion_is_done(&test->delivered)) {
        CHECK((int64_t)keel_monotonic_now_ns() < deadline);
        yield_thread();
    }
}

static void resource_wait_task(void *ctx) {
    resource_wait_t *test = ctx;
    keel_carrier_set_switch_observer(resource_switch, test);
    if (test->cancel_park)
        keel_sched_obs_set_resource_wait_hook_for_test(resource_wait_hook, test);
    if (test->resource == RESOURCE_SEND) {
        CHECK(keel_mpmc_chan_send_wait(test->channel, 42, NULL, 0) == KEEL_WAIT_OK);
    } else if (test->resource == RESOURCE_RECEIVE) {
        int64_t value = 0;
        CHECK(keel_mpmc_chan_recv_wait(test->channel, &value, NULL, 0) == KEEL_WAIT_OK);
        CHECK(value == 42);
    } else {
        CHECK(keel_comutex_lock(&test->mutex, NULL, 0) == KEEL_WAIT_OK);
        keel_comutex_unlock(&test->mutex);
    }
    keel_carrier_set_switch_observer(NULL, NULL);
    CHECK(test->switched == !test->cancel_park);
    keel_completion_signal(&test->resumed);
    CHECK(keel_completion_wait(&test->finish, NULL, 0) == KEEL_WAIT_OK);
}

static keel_obs_entity_snap_t scan_wait(keel_ws_sched_t *sched, uint32_t epoch) {
    keel_sched_obs_worker_t *worker = keel_ws_sched_obs_worker(sched, 0);
    keel_sched_obs_page_t page = {0};
    keel_obs_entity_snap_t record = {0};
    const int64_t deadline = wait_edge_deadline();
    CHECK(keel_ws_sched_obs_query(sched, epoch));
    while (!keel_sched_obs_poll(worker, &page, &record, 1)) {
        CHECK((int64_t)keel_monotonic_now_ns() < deadline);
        yield_thread();
    }
    CHECK(page.epoch == epoch && page.count == 1 && page.complete);
    return record;
}

static void check_no_wait_target(keel_obs_entity_snap_t record) {
    CHECK(record.wait_kind == KEEL_OBS_WAIT_PARKED);
    CHECK(record.wait_target_id == 0 && record.wait_target_gen == 0);
}

static void exercise_resource_wait(wait_resource_t resource, bool cancel_park, bool key_ready) {
    resource_wait_t test = {.resource = resource, .cancel_park = cancel_park};
    keel_completion_init(&test.started);
    keel_completion_init(&test.delivered);
    keel_completion_init(&test.resumed);
    keel_completion_init(&test.finish);
    if (resource == RESOURCE_LOCK) {
        keel_comutex_init(&test.mutex);
        CHECK(keel_comutex_try_lock(&test.mutex));
    } else {
        test.channel = keel_mpmc_chan_create(1);
        CHECK(test.channel);
        if (resource == RESOURCE_SEND) CHECK(keel_mpmc_chan_try_send(test.channel, 1));
    }
    keel_ws_sched_t *sched = keel_ws_sched_create(1, 1);
    CHECK(sched && keel_ws_sched_spawn(sched, resource_wait_task, &test) == KEEL_SPAWN_OK);
    CHECK(keel_completion_wait(&test.started, NULL, wait_edge_deadline()) == KEEL_WAIT_OK);

    uint32_t epoch = 0;
    keel_obs_entity_snap_t first = {0};
    if (!cancel_park) {
        first = scan_wait(sched, ++epoch);
        if (key_ready) {
            const uint16_t kind = test.channel ? 6 : KEEL_OBS_WAIT_LOCK;
            const void *target = test.channel ? (void *)test.channel : (void *)&test.mutex;
            CHECK(first.wait_kind == kind && first.wait_target_id != 0);
            CHECK(first.wait_target_id != (uintptr_t)target);
        } else {
            check_no_wait_target(first);
        }
    }

    if (resource == RESOURCE_SEND) {
        int64_t value = 0;
        CHECK(keel_mpmc_chan_try_recv(test.channel, &value) && value == 1);
    } else if (resource == RESOURCE_RECEIVE) {
        CHECK(keel_mpmc_chan_try_send(test.channel, 42));
    } else {
        keel_comutex_unlock(&test.mutex);
    }
    if (cancel_park) keel_completion_signal(&test.delivered);
    CHECK(keel_completion_wait(&test.resumed, NULL, wait_edge_deadline()) == KEEL_WAIT_OK);
    const keel_obs_entity_snap_t resumed = scan_wait(sched, ++epoch);
    if (!cancel_park)
        CHECK(resumed.entity_id == first.entity_id && resumed.generation == first.generation);
    check_no_wait_target(resumed);
    keel_completion_signal(&test.finish);
    CHECK(keel_ws_sched_wait_idle(sched, wait_edge_deadline()));
    keel_ws_sched_destroy(sched);
    if (test.channel) keel_mpmc_chan_destroy(test.channel);
}

static void resource_wait_edges(void) {
    exercise_resource_wait(RESOURCE_LOCK, false, true);
    exercise_resource_wait(RESOURCE_SEND, false, true);
    exercise_resource_wait(RESOURCE_RECEIVE, false, true);
    exercise_resource_wait(RESOURCE_RECEIVE, true, true);
#ifdef _WIN32
    CHECK(_putenv_s("KEEL_CSPRNG_FAIL_TEST", "1") == 0);
#else
    CHECK(setenv("KEEL_CSPRNG_FAIL_TEST", "1", 1) == 0);
#endif
    exercise_resource_wait(RESOURCE_LOCK, false, false);
#ifdef _WIN32
    CHECK(_putenv_s("KEEL_CSPRNG_FAIL_TEST", "") == 0);
#else
    CHECK(unsetenv("KEEL_CSPRNG_FAIL_TEST") == 0);
#endif
}

int main(void) {
    const struct {
        const char *name;
        void (*run)(void);
    } cases[] = {
        {"wire ABI, golden CRC and 28 Tier-0 sites", wire_abi_and_crc},
        {"all predicate opcodes and 32-op limit", valid_predicates},
        {"100,000 malformed predicate plans", malformed_predicates},
        {"double-blind sensitive fields and ring bytes", sensitive_fields_are_double_blind},
        {"200,000 miss attempts and pool cap", miss_storm_and_pool},
        {"DROP_NEWEST and empty/partial page accounting", drop_newest_and_page_budget},
        {"four breaker states and fixed probe quota", breaker_transitions},
        {"immutable TTL, worker reclamation and reservation rate", lease_ttl_and_rate_limit},
        {"bounded idempotency history", finite_idempotency_history},
        {"150,000 concurrent SPSC attempts", concurrent_ring},
        {"windowed reads report sequences, drops and page budget", windowed_ring},
        {"scheduler publishes and clears opaque resource wait targets", resource_wait_edges},
        {"plan reuse while a worker is in flight", in_flight_plan_reuse},
#if defined(__APPLE__) || defined(__linux__)
        {"startup ring reservation and release at lease boundaries", ring_reservation_and_release},
        {"health reclaims expired idle lease rings", expired_lease_reclaimed_by_health},
#endif
#ifndef _WIN32
        {"audit append repairs tails and honors the SIGXFSZ policy", audit_append_repair},
        {"SIGINT and SIGTERM set the sticky stop flag", stop_signals_set_sticky_flag},
        {"live 0600 UDS framing and RPCs", live_socket_round_trip},
        {"kernel peer UID and cooldown across peer processes", socket_peer_policy_and_cooldown},
        {"client UDS exchange with pinned directory and invalid paths", uds_client_round_trip_and_paths},
#ifdef __linux__
        {"client UDS APIs share the Linux basename limit", uds_client_linux_basename_limit},
#endif
#ifdef __APPLE__
        {"client UDS exchange is independent of host fork hooks and child handling",
         uds_client_independent_of_child_handling},
        {"client UDS cancellation closes the connector reader", uds_client_cancellation_closes_connector_reader},
        {"client UDS refuses late write readiness", uds_client_rejects_late_write_readiness},
#endif
        {"client UDS rejects malformed, moved and stalled replies", uds_client_rejects_bad_replies},
        {"client UDS cancellation closes the stalled socket", uds_client_cancellation_closes_socket},
#endif
    };
    for (size_t i = 0; i < ARRAY_COUNT(cases); ++i) {
        cases[i].run();
        printf("PASS %s\n", cases[i].name);
    }
    printf("%zu test groups passed\n", ARRAY_COUNT(cases));
    return 0;
}
