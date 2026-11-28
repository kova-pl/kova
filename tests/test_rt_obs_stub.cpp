#include "keel/runtime/rt_obs_stub.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <memory>
#include <thread>
#include <vector>

#ifdef __APPLE__
#include <mach/mach.h>
#endif

#ifndef _WIN32
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

#define CHECK(expr) do { \
    if (!(expr)) { \
        std::fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expr); \
        std::abort(); \
    } \
} while (false)

namespace {

constexpr auto open_prefix = offsetof(keel_obs_open_req_t, plan);
constexpr auto page_prefix = offsetof(keel_obs_page_t, records);
constexpr std::uint32_t site = KEEL_OBS_TASK_PARK;
constexpr std::int64_t sentinel = 0x436172644e756d21;

#if defined(__APPLE__) || defined(__linux__)
std::size_t resident_memory_bytes() {
#if defined(__APPLE__)
    task_vm_info_data_t info{};
    mach_msg_type_number_t count = TASK_VM_INFO_COUNT;
    if (task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&info, &count) != KERN_SUCCESS)
        return 0;
    return static_cast<std::size_t>(info.phys_footprint);
#else
    std::FILE *file = std::fopen("/proc/self/statm", "r");
    if (!file)
        return 0;
    unsigned long total = 0, resident = 0;
    const int matched = std::fscanf(file, "%lu %lu", &total, &resident);
    std::fclose(file);
    if (matched != 2)
        return 0;
    return static_cast<std::size_t>(resident) *
           static_cast<std::size_t>(sysconf(_SC_PAGESIZE));
#endif
}
#endif

constexpr std::array<keel_obs_pred_insn_t, 2> predicate{{
    {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0},
    {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0},
}};

struct Clock {
    std::atomic<std::uint64_t> now{1000};
    std::atomic<std::uint64_t> reads{0};
    std::atomic<bool> entered{false};
    std::atomic<bool> resume{false};
    static inline thread_local bool pause = false;

    static std::uint64_t read(void *context) {
        auto &clock = *static_cast<Clock *>(context);
        const auto now = clock.now.load(std::memory_order_relaxed);
        clock.reads.fetch_add(1, std::memory_order_relaxed);
        if (pause) {
            clock.entered.store(true);
            clock.entered.notify_one();
            clock.resume.wait(false);
        }
        return now;
    }

    void advance(std::uint64_t ns) { now.fetch_add(ns); }
};

keel_obs_config_t config_for(Clock &clock) {
    keel_obs_config_t config{};
    for (std::size_t i = 0; i < KEEL_OBS_TOKEN_BYTES; ++i)
        config.auth.token[i] = static_cast<std::uint8_t>(i + 97);
    for (std::size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i)
        config.auth.build_id[i] = static_cast<std::uint8_t>(i + 201);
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
    config.clock = Clock::read;
    config.clock_ctx = &clock;
    return config;
}

using Stub = std::unique_ptr<keel_obs_stub_t, decltype(&keel_obs_destroy)>;

Stub init(const keel_obs_config_t &config) {
    Stub stub(keel_obs_init(&config), keel_obs_destroy);
    CHECK(stub);
    return stub;
}

struct Request {
    keel_obs_payload_t body{};
    std::uint32_t len;
    keel_obs_opcode_t op;

    keel_obs_status_t call(const Stub &stub) {
        return keel_obs_request(stub.get(), op, &body, &len);
    }
};

Request open_request(const keel_obs_config_t &cfg, std::uint64_t key,
                     std::uint64_t ttl = 500, std::uint32_t target = site) {
    Request req{{}, open_prefix + sizeof(predicate), KEEL_OBS_OP_OPEN_LEASE};
    req.body.open.auth = cfg.auth;
    std::memcpy(req.body.open.idempotency_key, &key, sizeof(key));
    req.body.open.ttl_ns = ttl;
    req.body.open.site_id = target;
    req.body.open.count = predicate.size();
    std::copy(predicate.begin(), predicate.end(), req.body.open.plan);
    return req;
}

Request poll_request(const keel_obs_config_t &cfg, std::uint64_t id,
                     std::uint32_t worker = 0, std::uint32_t limit = KEEL_OBS_PAGE_MAX) {
    Request req{{}, sizeof(keel_obs_poll_req_t), KEEL_OBS_OP_POLL_RING};
    req.body.poll = {cfg.auth, id, worker, limit};
    return req;
}

Request close_request(const keel_obs_config_t &cfg, std::uint64_t id) {
    Request req{{}, sizeof(keel_obs_close_req_t), KEEL_OBS_OP_CLOSE_LEASE};
    req.body.close = {cfg.auth, id};
    return req;
}

Request overview_request(const keel_obs_config_t &cfg) {
    Request req{{}, sizeof(keel_obs_auth_t), KEEL_OBS_OP_OVERVIEW};
    req.body.auth = cfg.auth;
    return req;
}

keel_obs_lease_t open(const Stub &stub, const keel_obs_config_t &cfg, std::uint64_t key,
                      std::uint64_t ttl = 500, std::uint32_t target = site) {
    auto req = open_request(cfg, key, ttl, target);
    CHECK(req.call(stub) == KEEL_OBS_OK);
    CHECK(req.len == sizeof(keel_obs_lease_t));
    return req.body.lease;
}

keel_obs_event_rec_t event(std::uint64_t id, std::int64_t scalar = 1,
                           std::int64_t private_value = sentinel, std::uint32_t target = site) {
    keel_obs_event_rec_t rec{};
    rec.entity_id = id;
    rec.request_tag = 22;
    rec.generation = 31;
    rec.site_id = target;
    rec.fields[0] = scalar;
    rec.fields[1] = 42;
    rec.fields[2] = private_value;
    return rec;
}

void wire_abi_and_crc() {
    static_assert(sizeof(keel_obs_wire_hdr_t) == 32);
    static_assert(offsetof(keel_obs_wire_hdr_t, request_id) == 16);
    static_assert(offsetof(keel_obs_wire_hdr_t, crc32) == 28);
    static_assert(sizeof(keel_obs_pred_insn_t) == 16);
    static_assert(offsetof(keel_obs_pred_insn_t, imm) == 8);
    static_assert(sizeof(keel_obs_event_rec_t) == 64);
    static_assert(offsetof(keel_obs_event_rec_t, fields) == 40);
    static_assert(offsetof(keel_obs_entity_snap_t, async_sites) == 52);
    static_assert(sizeof(keel_obs_entity_snap_t{}.async_sites) == 16);
    const keel_obs_wire_hdr_t header{
        KEEL_OBS_WIRE_MAGIC, KEEL_OBS_WIRE_VERSION, KEEL_OBS_OP_POLL_RING,
        9, 0, 0x0102030405060708u, 0, 0xdeadbeefu,
    };
    CHECK(keel_obs_wire_crc32(&header, "123456789") == 0x8c463d9du);
    const std::array<std::uint8_t, 8> prefix{0x4b, 0x4f, 0x42, 0x53, 1, 0, 7, 0};
    CHECK(std::memcmp(&header, prefix.data(), prefix.size()) == 0);
    for (std::uint32_t i = 0; i < KEEL_OBS_TIER0_COUNT; ++i) {
        const auto &anchor = keel_obs_tier0_sites[i];
        CHECK(anchor.site_id == i + 1 && anchor.event_kind == i + 1);
        CHECK((anchor.allowed_field_mask & ~anchor.sensitive_mask) != 0);
        CHECK((anchor.sensitive_mask & 4) != 0);
    }
}

void valid_predicates() {
    struct Case {
        keel_obs_pred_opcode_t op;
        std::int64_t a;
        std::int64_t b;
        bool result;
    };
    constexpr Case cases[] = {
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
    for (const auto &test : cases) {
        std::array<keel_obs_pred_insn_t, KEEL_OBS_PRED_MAX> plan{};
        plan[0] = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0};
        plan[1] = {KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, test.b};
        plan[2] = {static_cast<std::uint8_t>(test.op), 2, 0, 1, 0, 0};
        plan.back() = {KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0};
        CHECK(keel_obs_pred_verify(plan.data(), plan.size(), 1, 0));
        CHECK(keel_obs_pred_eval(plan.data(), plan.size(), {{test.a, 0, sentinel}}) == test.result);
    }
}

void malformed_predicates() {
    std::uint32_t rng = 0x6e2b0d9du;
    const auto next = [&] {
        rng ^= rng << 13;
        rng ^= rng >> 17;
        rng ^= rng << 5;
        return rng;
    };
    for (std::uint32_t iteration = 0; iteration < 100'000; ++iteration) {
        std::array<keel_obs_pred_insn_t, KEEL_OBS_PRED_MAX> plan{};
        std::uint32_t count = 4 + next() % (KEEL_OBS_PRED_MAX - 3);
        for (std::uint32_t i = 0; i < count - 1; ++i)
            plan[i] = {KEEL_OBS_PRED_CONST_I64, static_cast<std::uint8_t>(next() % 14),
                       0, 0, 0, next()};
        plan[0].dst = 0;
        plan[count - 1] = {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0};
        auto &insn = plan[1 + next() % (count - 2)];
        auto *input = plan.data();
        switch (iteration % 12) {
        case 0: insn = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 2, 0}; break;
        case 1: insn = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 1, 0}; break;
        case 2: insn.op = static_cast<std::uint8_t>(14 + next() % 242); break;
        case 3: insn.dst = static_cast<std::uint8_t>(16 + next() % 240); break;
        case 4: insn.src1 = static_cast<std::uint8_t>(16 + next() % 240); break;
        case 5: count = 33 + next() % 0xffff0000u; break;
        case 6: plan[count - 1].op = KEEL_OBS_PRED_CONST_I64; break;
        case 7: insn = {KEEL_OBS_PRED_NOT, 0, 15, 0, 0, 0}; break;
        case 8: insn = {KEEL_OBS_PRED_EQ, 0, 0, 15, 0, 0}; break;
        case 9: insn.op = KEEL_OBS_PRED_RET; break;
        case 10: insn = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 3 + next() % 100, 0}; break;
        case 11: if (next() & 1) input = nullptr; else count = 0; break;
        }
        CHECK(!keel_obs_pred_verify(input, count, 0b101, 0b100));
    }
}

void sensitive_fields_are_double_blind() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.ring_capacity = 512;
    cfg.attempts_per_worker = 600;
    cfg.page_units_per_worker = 600;
    std::vector<keel_obs_event_rec_t> baseline;
    for (const auto private_value : {sentinel, -sentinel}) {
        auto stub = init(cfg);
        auto denied = open_request(cfg, 1, 500, KEEL_OBS_ISOLATE_FAULT);
        denied.body.open.plan[0].field_idx = 1;
        CHECK(denied.call(stub) == KEEL_OBS_BAD_REQUEST);
        denied = open_request(cfg, 1, 500, KEEL_OBS_ISOLATE_FAULT);
        denied.body.open.plan[0].field_idx = 2;
        CHECK(denied.call(stub) == KEEL_OBS_BAD_REQUEST);

        const auto lease = open(stub, cfg, 1, 500, KEEL_OBS_ISOLATE_FAULT);
        std::uint32_t hits = 0;
        for (std::uint32_t i = 0; i < 512; ++i) {
            auto rec = event(i, i % 2, private_value, KEEL_OBS_ISOLATE_FAULT);
            rec.fields[1] = private_value;
            auto result = keel_obs_emit(stub.get(), 0, rec);
            CHECK(result == (i % 2 ? KEEL_OBS_EMIT_RECORDED : KEEL_OBS_EMIT_FILTERED));
            hits += result == KEEL_OBS_EMIT_RECORDED;
        }
        CHECK(hits == 256);

        std::vector<keel_obs_event_rec_t> actual;
        for (std::uint32_t i = 0; i < hits; i += KEEL_OBS_PAGE_MAX) {
            auto poll = poll_request(cfg, lease.lease_id);
            CHECK(poll.call(stub) == (i + KEEL_OBS_PAGE_MAX == hits
                                        ? KEEL_OBS_OK : KEEL_OBS_PARTIAL));
            const auto &page = poll.body.page;
            CHECK(page.count == KEEL_OBS_PAGE_MAX && page.dropped == 0);
            for (std::uint32_t j = 0; j < page.count; ++j) {
                const auto &rec = page.records[j];
                CHECK(rec.fields[0] == 1 && rec.fields[1] == 0 && rec.fields[2] == 0);
                CHECK(rec.entity_id == 2 * (i + j) + 1);
                actual.push_back(rec);
            }
            auto *token = reinterpret_cast<const unsigned char *>(&private_value);
            auto *bytes = reinterpret_cast<const unsigned char *>(&page);
            CHECK(std::search(bytes, bytes + poll.len, token, token + sizeof(private_value))
                  == bytes + poll.len);
        }
        if (baseline.empty())
            baseline.swap(actual);
        else
            CHECK(std::memcmp(actual.data(), baseline.data(), hits * sizeof(actual[0])) == 0);
    }
}

void miss_storm_and_pool() {
    Clock clock;
    auto cfg = config_for(clock);
    auto missing_auth = cfg;
    std::memset(missing_auth.auth.build_id, 0, sizeof(missing_auth.auth.build_id));
    CHECK(!keel_obs_init(&missing_auth));
    missing_auth = cfg;
    std::memset(missing_auth.auth.token, 0, sizeof(missing_auth.auth.token));
    CHECK(!keel_obs_init(&missing_auth));
    cfg.pool_bytes = 1024;
    CHECK(!keel_obs_init(&cfg));
    cfg.pool_bytes = KEEL_OBS_MAX_POOL_BYTES + 1;
    CHECK(!keel_obs_init(&cfg));
    cfg.pool_bytes = 64 * 1024;
    cfg.ring_capacity = 1u << 31;
    CHECK(!keel_obs_init(&cfg));
    cfg.ring_capacity = 8;
    auto stub = init(cfg);
    const auto lease = open(stub, cfg, 11);
    const auto reads = clock.reads.load();
    for (std::uint32_t worker = 0; worker < cfg.worker_count; ++worker) {
        for (std::uint32_t i = 0; i < 100'000; ++i) {
            CHECK(keel_obs_emit(stub.get(), worker, event(i, 0)) ==
                  (i < cfg.attempts_per_worker ? KEEL_OBS_EMIT_FILTERED
                                               : KEEL_OBS_EMIT_THROTTLED));
        }
    }
    CHECK(clock.reads == reads + cfg.worker_count * cfg.attempts_per_worker);
    auto poll = poll_request(cfg, lease.lease_id);
    CHECK(poll.call(stub) == KEEL_OBS_OK);
    CHECK(poll.len == page_prefix && poll.body.page.count == 0 && poll.body.page.dropped == 0);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_DEGRADED);
    CHECK(keel_obs_emit(stub.get(), 0, event(1)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(keel_obs_health(stub.get(), cfg.soft_pressure) == KEEL_OBS_OPEN);
}

void drop_newest_and_page_budget() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.ring_capacity = 4;
    cfg.attempts_per_worker = 8;
    cfg.page_units_per_worker = 5;
    auto stub = init(cfg);
    const auto lease = open(stub, cfg, 21);
    for (std::uint32_t i = 0; i < 8; ++i)
        CHECK(keel_obs_emit(stub.get(), 0, event(i)) ==
              (i < 4 ? KEEL_OBS_EMIT_RECORDED : KEEL_OBS_EMIT_DROPPED));
    CHECK(keel_obs_emit(stub.get(), 0, event(8)) == KEEL_OBS_EMIT_THROTTLED);

    auto first = poll_request(cfg, lease.lease_id, 0, 2);
    CHECK(first.call(stub) == KEEL_OBS_PARTIAL);
    CHECK(first.len == page_prefix + 2 * sizeof(keel_obs_event_rec_t));
    CHECK(first.body.page.count == 2 && first.body.page.dropped == 4);
    CHECK(first.body.page.records[0].entity_id == 0 && first.body.page.records[1].entity_id == 1);

    auto second = poll_request(cfg, lease.lease_id);
    CHECK(second.call(stub) == KEEL_OBS_PARTIAL);
    CHECK(second.body.page.count == 1 && second.body.page.records[0].entity_id == 2);
    auto exhausted = poll_request(cfg, lease.lease_id);
    CHECK(exhausted.call(stub) == KEEL_OBS_PARTIAL && exhausted.len == 0);

    for (std::uint32_t i = 0; i < cfg.page_units_per_worker; ++i) {
        auto empty = poll_request(cfg, lease.lease_id, 1);
        CHECK(empty.call(stub) == KEEL_OBS_OK);
        CHECK(empty.len == page_prefix && empty.body.page.count == 0);
    }
    auto no_units = poll_request(cfg, lease.lease_id, 1);
    CHECK(no_units.call(stub) == KEEL_OBS_PARTIAL && no_units.len == 0);
}

void breaker_transitions() {
    Clock clock;
    const auto cfg = config_for(clock);
    auto stub = init(cfg);
    const auto initial = open(stub, cfg, 31);
    CHECK(keel_obs_health(stub.get(), cfg.soft_pressure) == KEEL_OBS_DEGRADED);
    auto degraded = open_request(cfg, 32);
    CHECK(degraded.call(stub) == KEEL_OBS_DENIED);
    CHECK(keel_obs_health(stub.get(), cfg.soft_pressure) == KEEL_OBS_OPEN);
    auto details = overview_request(cfg);
    CHECK(details.call(stub) == KEEL_OBS_OK);
    CHECK(details.body.overview.disabled_gen == 1);
    CHECK(details.body.overview.cooldown_until_ns == 1100);
    CHECK(details.body.overview.breaker_state == KEEL_OBS_OPEN);
    auto retired = poll_request(cfg, initial.lease_id);
    CHECK(retired.call(stub) == KEEL_OBS_EXPIRED);

    clock.advance(cfg.cooldown_ns - 1);
    for (auto key : {31u, 32u, 33u}) {
        auto during = open_request(cfg, key);
        CHECK(during.call(stub) == KEEL_OBS_BREAKER_OPEN);
    }
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_OPEN);
    clock.advance(1);
    auto still_open = open_request(cfg, 32);
    CHECK(still_open.call(stub) == KEEL_OBS_BREAKER_OPEN);
    CHECK(keel_obs_health(stub.get(), cfg.soft_pressure) == KEEL_OBS_OPEN);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_HALF_OPEN);
    const auto probe = open(stub, cfg, 32);
    CHECK(probe.expires_mono_ns == 1100 + cfg.probe_window_ns);
    CHECK(keel_obs_emit(stub.get(), 1, event(99)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(keel_obs_emit(stub.get(), 0, event(1)) == KEEL_OBS_EMIT_RECORDED);
    auto another_probe = open_request(cfg, 33);
    CHECK(another_probe.call(stub) == KEEL_OBS_DENIED);
    clock.advance(cfg.probe_window_ns - 1);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_HALF_OPEN);
    clock.advance(1);
    keel_obs_worker_tick(stub.get(), 0);
    auto after_probe = open_request(cfg, 33);
    CHECK(after_probe.call(stub) == KEEL_OBS_DENIED);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_CLOSED);

    CHECK(keel_obs_health(stub.get(), cfg.hard_pressure) == KEEL_OBS_OPEN);
    clock.advance(cfg.cooldown_ns);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_HALF_OPEN);
    open(stub, cfg, 33);
    for (std::uint32_t i = 0; i < cfg.probe_units / 2; ++i)
        CHECK(keel_obs_emit(stub.get(), 0, event(i, 0)) == KEEL_OBS_EMIT_FILTERED);
    CHECK(keel_obs_emit(stub.get(), 0, event(44, 0)) == KEEL_OBS_EMIT_THROTTLED);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_OPEN);
    details = overview_request(cfg);
    CHECK(details.call(stub) == KEEL_OBS_OK);
    CHECK(details.body.overview.disabled_gen == 3);
    CHECK(details.body.overview.cooldown_until_ns == clock.now + cfg.cooldown_ns);
}

void lease_ttl_and_rate_limit() {
    Clock clock;
    const auto cfg = config_for(clock);
    auto stub = init(cfg);
    const auto original = open(stub, cfg, 41, 50);
    clock.advance(49);
    const auto retry = open(stub, cfg, 41, 999);
    CHECK(retry.lease_id == original.lease_id && retry.expires_mono_ns == 1050);
    CHECK(keel_obs_emit(stub.get(), 1, event(1)) == KEEL_OBS_EMIT_RECORDED);
    clock.advance(1);
    keel_obs_worker_tick(stub.get(), 0);
    const auto reads = clock.reads.load();
    CHECK(keel_obs_emit(stub.get(), 1, event(2)) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(clock.reads.load() == reads);
    auto stale = open_request(cfg, 41, 999);
    CHECK(stale.call(stub) == KEEL_OBS_EXPIRED);
    CHECK(stale.len == sizeof(keel_obs_lease_t) && stale.body.lease.lease_id == original.lease_id);
    CHECK(stale.body.lease.expires_mono_ns == original.expires_mono_ns);

    const auto fresh = open(stub, cfg, 42);
    auto poll = poll_request(cfg, fresh.lease_id, 1);
    CHECK(poll.call(stub) == KEEL_OBS_OK && poll.body.page.count == 0);
    auto close = close_request(cfg, fresh.lease_id);
    CHECK(close.call(stub) == KEEL_OBS_OK);
    auto churn = open_request(cfg, 43);
    CHECK(churn.call(stub) == KEEL_OBS_DENIED);
    clock.advance(cfg.budget_window_ns);
    CHECK(open(stub, cfg, 43).lease_id == fresh.lease_id + 1);

    clock.now = std::numeric_limits<std::uint64_t>::max();
    auto failed_clock = open_request(cfg, 44);
    CHECK(failed_clock.call(stub) == KEEL_OBS_UNAVAILABLE);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_OPEN);
}

void finite_idempotency_history() {
    Clock clock;
    const auto cfg = config_for(clock);
    auto stub = init(cfg);
    for (std::uint32_t i = 1; i <= KEEL_OBS_MAX_LEASE_KEYS; ++i) {
        const auto lease = open(stub, cfg, i);
        CHECK(lease.lease_id == i);
        auto close = close_request(cfg, lease.lease_id);
        CHECK(close.call(stub) == KEEL_OBS_OK);
        clock.advance(cfg.budget_window_ns);
    }
    auto full = open_request(cfg, KEEL_OBS_MAX_LEASE_KEYS + 1);
    CHECK(full.call(stub) == KEEL_OBS_DENIED);
    auto old = open_request(cfg, 1);
    CHECK(old.call(stub) == KEEL_OBS_EXPIRED);
    CHECK(old.body.lease.lease_id == 1 && old.body.lease.expires_mono_ns == 1500);
}

void concurrent_ring() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.attempts_per_worker = 150'000;
    cfg.page_units_per_worker = 1'000'000;
    cfg.ring_capacity = 32;
    auto stub = init(cfg);
    const auto lease = open(stub, cfg, 51);
    std::atomic<bool> done{false};
    std::thread producer([&] {
        for (std::uint32_t i = 1; i <= cfg.attempts_per_worker; ++i) {
            auto result = keel_obs_emit(stub.get(), 0, event(i));
            CHECK(result == KEEL_OBS_EMIT_RECORDED || result == KEEL_OBS_EMIT_DROPPED);
        }
        done.store(true);
    });

    std::uint64_t last = 0;
    std::uint32_t seen = 0;
    for (;;) {
        const bool finished = done.load();
        auto poll = poll_request(cfg, lease.lease_id);
        const auto status = poll.call(stub);
        CHECK(status == KEEL_OBS_OK || status == KEEL_OBS_PARTIAL);
        CHECK(poll.len >= page_prefix);
        const auto &page = poll.body.page;
        for (std::uint32_t j = 0; j < page.count; ++j) {
            const auto &rec = page.records[j];
            CHECK(rec.entity_id > last && rec.worker_id == 0 && rec.site_id == site);
            CHECK(rec.generation == 31 && rec.request_tag == 22 && rec.event_kind == site);
            CHECK(rec.fields[0] == 1 && rec.fields[1] == 42 && rec.fields[2] == 0);
            last = rec.entity_id;
        }
        seen += page.count;
        if (page.count == 0) {
            if (finished) {
                CHECK(seen > 0 && seen + page.dropped == cfg.attempts_per_worker);
                break;
            }
            std::this_thread::yield();
        }
    }
    producer.join();
}

void in_flight_plan_reuse() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.ring_capacity = 32768;
    auto stub = init(cfg);
    CHECK(keel_obs_emit(stub.get(), 0, event(111)) == KEEL_OBS_EMIT_INACTIVE);
    keel_obs_worker_tick(stub.get(), 0);
    CHECK(clock.reads.load() == 0);
    const auto old = open(stub, cfg, 61);
    std::thread producer([&] {
        Clock::pause = true;
        CHECK(keel_obs_emit(stub.get(), 0, event(222)) == KEEL_OBS_EMIT_RECORDED);
    });
    clock.entered.wait(false);
    auto close = close_request(cfg, old.lease_id);
    CHECK(close.call(stub) == KEEL_OBS_OK);
    auto blocked = open_request(cfg, 62);
    clock.advance(cfg.budget_window_ns);
    CHECK(blocked.call(stub) == KEEL_OBS_UNAVAILABLE);
    clock.resume.store(true);
    clock.resume.notify_one();
    producer.join();
    const auto reads = clock.reads.load();
    CHECK(keel_obs_emit(stub.get(), 0, event(333)) == KEEL_OBS_EMIT_INACTIVE);
    keel_obs_worker_tick(stub.get(), 0);
    CHECK(clock.reads.load() == reads);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_CLOSED);

    const auto fresh = open(stub, cfg, 62);
    CHECK(fresh.lease_id == old.lease_id + 1);
    auto page = poll_request(cfg, fresh.lease_id);
    CHECK(page.call(stub) == KEEL_OBS_OK && page.body.page.count == 0);
    CHECK(keel_obs_emit(stub.get(), 1, event(444)) == KEEL_OBS_EMIT_RECORDED);
    page = poll_request(cfg, fresh.lease_id, 1);
    CHECK(page.call(stub) == KEEL_OBS_OK && page.body.page.count == 1);
    CHECK(page.body.page.records[0].entity_id == 444);
}

#if defined(__APPLE__) || defined(__linux__)
void ring_reservation_and_release() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.worker_count = 32;
    cfg.ring_capacity = 2048;
    constexpr std::size_t slack = 1024 * 1024;
    const auto ring_bytes = cfg.worker_count * cfg.ring_capacity * sizeof(keel_obs_event_rec_t);

    const auto before = resident_memory_bytes();
    auto stub = init(cfg);
    const auto idle = resident_memory_bytes();
    CHECK(idle <= before + slack);

    const auto lease = open(stub, cfg, 63);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
    auto close = close_request(cfg, lease.lease_id);
    CHECK(close.call(stub) == KEEL_OBS_OK);
    CHECK(resident_memory_bytes() <= idle + slack);

    clock.advance(cfg.budget_window_ns);
    const auto reused = open(stub, cfg, 64);
    CHECK(reused.lease_id == lease.lease_id + 1);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
}

void expired_lease_reclaimed_by_health() {
    Clock clock;
    auto cfg = config_for(clock);
    cfg.worker_count = 32;
    cfg.ring_capacity = 2048;
    constexpr std::size_t slack = 1024 * 1024;
    const auto ring_bytes = cfg.worker_count * cfg.ring_capacity * sizeof(keel_obs_event_rec_t);

    auto stub = init(cfg);
    const auto idle = resident_memory_bytes();
    const auto lease = open(stub, cfg, 71, 500);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);

    // No worker events or client requests may run before the health sample.
    clock.advance(500);
    CHECK(keel_obs_health(stub.get(), 0) == KEEL_OBS_CLOSED);
    CHECK(resident_memory_bytes() <= idle + slack);

    clock.advance(cfg.budget_window_ns);
    const auto fresh = open(stub, cfg, 72);
    CHECK(fresh.lease_id == lease.lease_id + 1);
    CHECK(resident_memory_bytes() >= idle + ring_bytes - slack);
}
#endif

#ifndef _WIN32
struct TestSocket {
    char directory[32] = "/tmp/keel-obs-test.XXXXXXXX";
    char path[64]{};
    Stub stub;
    int listener;

    explicit TestSocket(const keel_obs_config_t &cfg) : stub(init(cfg)) {
        CHECK(mkdtemp(directory));
        CHECK(std::snprintf(path, sizeof(path), "%s/control.sock", directory) > 0);
        listener = keel_obs_listen(stub.get(), path);
        CHECK(listener >= 0);
        struct stat info{};
        CHECK(lstat(path, &info) == 0 && S_ISSOCK(info.st_mode));
        CHECK((info.st_mode & 0777) == 0600);
    }

    ~TestSocket() {
        stub.reset();
        CHECK(access(path, F_OK) != 0);
        CHECK(rmdir(directory) == 0);
    }

    int connect_client() const {
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        CHECK(fd >= 0);
        struct sockaddr_un address{};
        address.sun_family = AF_UNIX;
        std::memcpy(address.sun_path, path, std::strlen(path) + 1);
        CHECK(connect(fd, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) == 0);
        return fd;
    }

    int serve() const {
        struct pollfd ready{listener, POLLIN, 0};
        CHECK(::poll(&ready, 1, 2000) == 1);
        return keel_obs_serve_once(stub.get());
    }
};

keel_obs_wire_hdr_t make_header(const Request &req) {
    keel_obs_wire_hdr_t hdr{
        KEEL_OBS_WIRE_MAGIC, KEEL_OBS_WIRE_VERSION, static_cast<std::uint16_t>(req.op),
        req.len, 0, 0x2fabc77c210u, 0, 0,
    };
    hdr.crc32 = keel_obs_wire_crc32(&hdr, &req.body);
    return hdr;
}

void send_request(int fd, const keel_obs_wire_hdr_t &hdr, const Request &req) {
    CHECK(write(fd, &hdr, 5) == 5);
    auto *tail = reinterpret_cast<const unsigned char *>(&hdr) + 5;
    CHECK(write(fd, tail, sizeof(hdr) - 5) == sizeof(hdr) - 5);
    if (req.len)
        CHECK(write(fd, &req.body, req.len) == req.len);
}

keel_obs_status_t receive_reply(int fd, const keel_obs_wire_hdr_t &request, Request &req) {
    keel_obs_wire_hdr_t hdr{};
    CHECK(recv(fd, &hdr, sizeof(hdr), MSG_WAITALL) == sizeof(hdr));
    CHECK(hdr.magic == KEEL_OBS_WIRE_MAGIC && hdr.version == KEEL_OBS_WIRE_VERSION);
    CHECK(hdr.opcode == request.opcode && hdr.request_id == request.request_id);
    CHECK(hdr.flags == 0 && hdr.payload_len <= sizeof(req.body));
    if (hdr.payload_len)
        CHECK(recv(fd, &req.body, hdr.payload_len, MSG_WAITALL) == hdr.payload_len);
    CHECK(hdr.crc32 == keel_obs_wire_crc32(&hdr, &req.body));
    char byte;
    CHECK(read(fd, &byte, 1) == 0);
    CHECK(close(fd) == 0);
    req.len = hdr.payload_len;
    return static_cast<keel_obs_status_t>(hdr.status);
}

keel_obs_status_t exchange(const TestSocket &socket, Request &req,
                            const keel_obs_wire_hdr_t &hdr) {
    int fd = socket.connect_client();
    send_request(fd, hdr, req);
    CHECK(socket.serve() == 0);
    return receive_reply(fd, hdr, req);
}

keel_obs_status_t exchange(const TestSocket &socket, Request &req) {
    return exchange(socket, req, make_header(req));
}

void live_socket_round_trip() {
    Clock clock;
    auto cfg = config_for(clock);
    // Exercise CLOCK_MONOTONIC in the socket test. The deterministic TTL
    // boundaries are covered separately by lease_ttl_and_rate_limit.
    cfg.clock = nullptr;
    cfg.max_ttl_ns = 2'000'000'000;
    constexpr std::uint64_t ttl = 1'000'000'000;
    TestSocket socket(cfg);
    CHECK(keel_obs_serve_once(socket.stub.get()) == -1);

    Request manifest{{}, 0, KEEL_OBS_OP_GET_MANIFEST};
    CHECK(exchange(socket, manifest) == KEEL_OBS_OK);
    CHECK(manifest.len == sizeof(keel_obs_manifest_t));
    CHECK(std::memcmp(manifest.body.manifest.build_id, cfg.auth.build_id,
                      sizeof(cfg.auth.build_id)) == 0);
    CHECK(std::memcmp(manifest.body.manifest.sites, keel_obs_tier0_sites,
                      sizeof(keel_obs_tier0_sites)) == 0);

    auto details = overview_request(cfg);
    CHECK(exchange(socket, details) == KEEL_OBS_OK);
    CHECK(details.len == sizeof(keel_obs_overview_t));
    CHECK(details.body.overview.breaker_state == KEEL_OBS_CLOSED);
    CHECK(details.body.overview.worker_count == cfg.worker_count);

    auto wrong_build = open_request(cfg, 71, ttl);
    wrong_build.body.open.auth.build_id[0] ^= 1;
    CHECK(exchange(socket, wrong_build) == KEEL_OBS_DENIED && wrong_build.len == 0);
    auto wrong_token = open_request(cfg, 71, ttl);
    wrong_token.body.open.auth.token[KEEL_OBS_TOKEN_BYTES - 1] ^= 1;
    CHECK(exchange(socket, wrong_token) == KEEL_OBS_DENIED && wrong_token.len == 0);

    auto good = open_request(cfg, 71, ttl);
    CHECK(exchange(socket, good) == KEEL_OBS_OK && good.len == sizeof(keel_obs_lease_t));
    const auto lease = good.body.lease;
    auto retry = open_request(cfg, 71, ttl * 2);
    CHECK(exchange(socket, retry) == KEEL_OBS_OK);
    CHECK(retry.body.lease.lease_id == lease.lease_id);
    CHECK(retry.body.lease.expires_mono_ns == lease.expires_mono_ns);
    CHECK(keel_obs_emit(socket.stub.get(), 0, event(123)) == KEEL_OBS_EMIT_RECORDED);
    auto page = poll_request(cfg, lease.lease_id);
    CHECK(exchange(socket, page) == KEEL_OBS_OK);
    CHECK(page.len == page_prefix + sizeof(keel_obs_event_rec_t));
    CHECK(page.body.page.count == 1 && page.body.page.dropped == 0);
    CHECK(page.body.page.records[0].entity_id == 123 && page.body.page.records[0].fields[2] == 0);

    auto close = close_request(cfg, lease.lease_id);
    CHECK(exchange(socket, close) == KEEL_OBS_OK && close.len == 0);
    auto stale = poll_request(cfg, lease.lease_id);
    CHECK(exchange(socket, stale) == KEEL_OBS_EXPIRED && stale.len == 0);

    auto malformed = overview_request(cfg);
    auto hdr = make_header(malformed);
    hdr.crc32 ^= 1;
    CHECK(exchange(socket, malformed, hdr) == KEEL_OBS_BAD_REQUEST && malformed.len == 0);
    hdr = make_header(malformed);
    hdr.payload_len = KEEL_OBS_WIRE_MAX_PAYLOAD + 1;
    CHECK(exchange(socket, malformed, hdr) == KEEL_OBS_BAD_REQUEST);
    hdr = make_header(malformed);
    hdr.flags = 1;
    hdr.crc32 = keel_obs_wire_crc32(&hdr, nullptr);
    CHECK(exchange(socket, malformed, hdr) == KEEL_OBS_BAD_REQUEST);
}

void socket_peer_policy_and_cooldown() {
    Clock clock;
    auto cfg = config_for(clock);
    {
        TestSocket allowed(cfg);
        CHECK(keel_obs_health(allowed.stub.get(), cfg.hard_pressure) == KEEL_OBS_OPEN);
        for (auto key : {81u, 82u}) {
            const pid_t child = fork();
            CHECK(child >= 0);
            if (child == 0) {
                int fd = allowed.connect_client();
                auto req = open_request(cfg, key);
                auto hdr = make_header(req);
                send_request(fd, hdr, req);
                CHECK(receive_reply(fd, hdr, req) == KEEL_OBS_BREAKER_OPEN);
                _exit(0);
            }
            CHECK(allowed.serve() == 0);
            int status;
            CHECK(waitpid(child, &status, 0) == child);
            CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
        }
    }
    cfg.peer_uid_configured = true;
    cfg.peer_uid = static_cast<std::uint32_t>(geteuid()) ^ 1u;
    TestSocket denied(cfg);
    // The same client can connect through the 0600 pathname, but the kernel
    // UID differs from trusted policy. The server closes before reading a frame.
    int fd = denied.connect_client();
    CHECK(denied.serve() == -1);
    char byte;
    CHECK(read(fd, &byte, 1) == 0);
    CHECK(close(fd) == 0);
}
#endif

} // namespace

int main() {
    const struct {
        const char *name;
        void (*run)();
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
        {"plan reuse while a worker is in flight", in_flight_plan_reuse},
#if defined(__APPLE__) || defined(__linux__)
        {"startup ring reservation and release at lease boundaries", ring_reservation_and_release},
        {"health reclaims expired idle lease rings", expired_lease_reclaimed_by_health},
#endif
#ifndef _WIN32
        {"live 0600 UDS framing and RPCs", live_socket_round_trip},
        {"kernel peer UID and cooldown across peer processes", socket_peer_policy_and_cooldown},
#endif
    };
    for (const auto &test : cases) {
        test.run();
        std::printf("PASS %s\n", test.name);
    }
    std::printf("%zu test groups passed\n", sizeof(cases) / sizeof(cases[0]));
}
