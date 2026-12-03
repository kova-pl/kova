#include "keel/obs/obs_client.hpp"
#include "keel/runtime/rt_stackless.h"
#include "keel/sema/json.hpp"
#include "../src/driver/lint_tool.hpp"

#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <map>
#include <random>
#include <semaphore>
#include <thread>
#include <vector>

#ifndef _WIN32
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#endif

#ifdef __APPLE__
#include <malloc/malloc.h>
#elif defined(KEEL_TEST_WRAP_CALLOC)
extern "C" void* __real_calloc(std::size_t count, std::size_t size);
#endif

#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_CALLOC)
static thread_local bool record_calloc_size = false;
static thread_local std::size_t last_calloc_size = 0;
static thread_local std::size_t fail_calloc_size = 0;
static thread_local bool calloc_failed = false;

#ifdef __APPLE__
extern "C" void* calloc(std::size_t count, std::size_t size) {
#else
extern "C" void* __wrap_calloc(std::size_t count, std::size_t size) {
#endif
    if (record_calloc_size) last_calloc_size = count * size;
    if (fail_calloc_size && count * size == fail_calloc_size) {
        fail_calloc_size = 0;
        calloc_failed = true;
        return nullptr;
    }
#ifdef __APPLE__
    return malloc_zone_calloc(malloc_default_zone(), count, size);
#else
    return __real_calloc(count, size);
#endif
}
#endif

namespace {

using namespace keel::obs;
using keel::sema::Json;
using keel::sema::JsonReader;
using namespace std::chrono_literals;
using Clock = std::chrono::steady_clock;
using Bytes = std::span<const std::byte>;

void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

template<class Predicate>
void wait_for(Predicate done, const char* message) {
    const auto deadline = Clock::now() + 20s;
    while (!done()) {
        check(Clock::now() < deadline, message);
        std::this_thread::sleep_for(100us);
    }
}

struct TempDirectory {
    std::filesystem::path path;

    TempDirectory() {
#ifdef _WIN32
        const auto base = std::filesystem::temp_directory_path();
#else
        const auto base = std::filesystem::path("/tmp");
#endif
        std::random_device random;
        for (int attempt = 0; attempt < 10; ++attempt) {
            path = base / ("keel-obs-test-" + std::to_string(random()));
            if (std::filesystem::create_directory(path)) return;
        }
        check(false, "could not create temporary test directory");
    }

    ~TempDirectory() { std::filesystem::remove_all(path); }
};

template<class T>
T le(Bytes input, std::size_t at) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < sizeof(T); ++i) {
        value |= std::to_integer<std::uint64_t>(input[at + i]) << (i * 8);
    }
    return static_cast<T>(value);
}

template<class T>
void put(std::span<std::byte> out, std::size_t at, T value) {
    for (std::size_t i = 0; i < sizeof(T); ++i) out[at + i] = std::byte(value >> (i * 8));
}

Json inspect(const Response& response, std::size_t cap) {
    check(response.tokens_used == response.json.size() && response.tokens_used <= cap,
          "serialized response exceeded its token budget");
    check(!response.json.empty(), "response did not contain its JSON envelope");
    auto json = JsonReader(response.json).read();
    check(json.at("schema_version").number<unsigned>() == 1, "schema version missing");
    check(!json.at("build_id").text().empty() && !json.at("status").text().empty(),
          "build identity or status missing");
    check(json.at("budget").at("tokenizer_id").text() == "byte_bounded", "wrong tokenizer");
    check(json.at("budget").at("bytes_used").number<std::size_t>() == response.json.size() &&
          json.at("budget").at("tokens_used").number<std::size_t>() == response.json.size(),
          "envelope was excluded from accounting");
    return json;
}

void test_wire() {
    std::array<std::byte, max_frame> storage{};
    const std::array payload{std::byte{'a'}, std::byte{'b'}, std::byte{'c'}};
    const auto count = encode_frame({Opcode::causal_slice, 0x01020304, 0x1122334455667788,
                                     Status::partial, payload}, storage);
    check(count == 35, "incorrect wire header length");
    check(std::memcmp(storage.data(), "KOBS", 4) == 0 &&
          le<std::uint16_t>(storage, 4) == 1 && le<std::uint16_t>(storage, 6) == 5 &&
          le<std::uint32_t>(storage, 8) == 3 && le<std::uint32_t>(storage, 12) == 0x01020304 &&
          le<std::uint64_t>(storage, 16) == 0x1122334455667788 &&
          le<std::uint32_t>(storage, 24) == 1 && le<std::uint32_t>(storage, 28) == 0x1334fe29,
          "KeelObsWire golden frame or IEEE CRC mismatch");
    const auto frame = decode_frame(Bytes(storage).first(*count));
    check(frame && frame->status == Status::partial && frame->payload.size() == payload.size(),
          "golden frame did not decode");
    check(!decode_frame(Bytes(storage).first(*count - 1)), "truncated frame admitted");
    check(!decode_frame(Bytes(storage).first(*count + 1)), "frame trailing byte admitted");
    storage[*count - 1] ^= std::byte{1};
    check(!decode_frame(Bytes(storage).first(*count)), "corrupt payload CRC admitted");
    std::vector<std::byte> max(max_payload + 1);
    check(!encode_frame({Opcode::overview, 0, 1, Status::ok, max}, storage),
          "oversized frame admitted");
    check(encode_frame({Opcode::overview, 0, 1, Status::ok, Bytes(max).first(max_payload)},
                       storage) == max_frame && decode_frame(storage),
          "maximum legal payload rejected");
}

constexpr std::uint64_t parked_request_tag = 120;

struct Parked {
    keel_carrier_waker_t waker{};
    std::uint32_t site = 0;
    std::atomic<unsigned>* entered = nullptr;
};

void park_task(void* arg) {
    auto& task = *static_cast<Parked*>(arg);
    task.waker = keel_coro_arm_waker();
    check(task.waker.target != nullptr, "waker allocation failed");
    std::array<keel_async_frame_hdr_t, 6> frames{};
    for (std::size_t i = 0; i < frames.size(); ++i) {
        frames[i].suspend_point = static_cast<std::uint32_t>(100 + i);
        if (i + 1 < frames.size()) frames[i].parent = &frames[i + 1];
    }
    keel_sched_obs_note_wait(KEEL_OBS_WAIT_LOCK, 987, 4, task.site, parked_request_tag, frames.data());
    task.entered->fetch_add(1, std::memory_order_release);
    check(keel_coro_park_with_waker(task.waker, 0), "parked task lost wake");
    keel_coro_disarm_waker(task.waker);
    // The test owns the caller's waker reference.
}

void yield_task(void* arg) {
    auto& switches = *static_cast<std::uint32_t*>(arg);
    for (; switches < 1'000'000; ++switches) keel_coro_yield();
}

struct Scan {
    std::vector<keel_obs_entity_snap_t> records;
    std::size_t pages = 0;
};

keel_sched_obs_page_t read_page(keel_sched_obs_worker_t* worker, std::uint32_t epoch, Scan& scan) {
    keel_sched_obs_page_t page{};
    std::array<keel_obs_entity_snap_t, KEEL_OBS_CURSOR_SLOTS> records{};
    wait_for([&] { return keel_sched_obs_poll(worker, &page, records.data(), records.size()); },
             "worker did not publish the next cursor page");
    check(page.epoch == epoch && page.slots_scanned <= 64 && page.count <= page.slots_scanned,
          "cursor tick exceeded the 64-slot limit");
    ++scan.pages;
    scan.records.insert(scan.records.end(), records.begin(), records.begin() + page.count);
    return page;
}

void test_cursor() {
    constexpr unsigned parked_count = 1105;
    std::vector<Parked> tasks(parked_count + 1);
    std::atomic<unsigned> entered = 0;
    auto* scheduler = keel_ws_sched_create(1, parked_count + 2);
    check(scheduler != nullptr, "scheduler allocation failed");
    auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
    for (unsigned index = 0; index < parked_count; ++index) {
        tasks[index].site = 10'000 + index;
        tasks[index].entered = &entered;
        check(keel_ws_sched_spawn(scheduler, park_task, &tasks[index]) == KEEL_SPAWN_OK,
              "parked task admission failed");
    }

    auto sleeping = [&] {
        keel_ws_worker_stats_t stats{};
        return keel_ws_sched_worker_stats(scheduler, 0, &stats) && stats.sleeping;
    };
    wait_for([&] { return entered.load(std::memory_order_acquire) == parked_count && sleeping(); },
             "worker did not suspend every task");
    std::uint32_t switches = 0;
    check(keel_ws_sched_spawn(scheduler, yield_task, &switches) == KEEL_SPAWN_OK, "churn admission failed");
    wait_for([&] { return keel_ws_sched_stats(scheduler).completed_total == 1 && sleeping(); },
             "one million unrelated switches did not finish");
    check(switches == 1'000'000, "switch test performed less work than expected");
    keel_sched_obs_page_t no_page{};
    check(!keel_sched_obs_poll(worker, &no_page, nullptr, 0) &&
          keel_sched_obs_summary(worker, 0, 1, 2).ack_epoch == 0,
          "scheduler published a page while observations were disabled");

    check(keel_ws_sched_obs_query(scheduler, 1), "epoch 1 rejected");
    Scan snapshot;
    while (!read_page(worker, 1, snapshot).complete) {}
    check(snapshot.pages >= 18 && snapshot.records.size() == parked_count,
          "live parked tasks were lost after scheduler churn");
    std::map<std::uint32_t, keel_obs_entity_snap_t> by_site;
    for (const auto& record : snapshot.records) {
        check(record.entity_id && record.generation == 1 && record.wait_kind == KEEL_OBS_WAIT_LOCK &&
              record.wait_target_id == 987 && record.wait_target_gen == 4 &&
              record.async_depth == 4 && record.async_sites[0] == 100 && record.async_sites[3] == 103,
              "suspended value metadata was corrupted");
        check(by_site.emplace(record.last_site_id, record).second, "duplicate parked entity");
    }
    check(!keel_ws_sched_obs_query(scheduler, 1), "epoch reuse accepted");
    check(!keel_sched_obs_poll(worker, &no_page, nullptr, 0), "completed scan emitted extra records");

    // Begin a new scan and hold the first page in the mailbox while a
    // later slot is retired and reused. The replacement is from a new lifetime.
    check(keel_ws_sched_obs_query(scheduler, 2), "epoch 2 rejected");
    wait_for([&] { return keel_sched_obs_summary(worker, 2, 0, 0).ack_epoch == 2 && sleeping(); },
             "worker did not begin the second scan");
    constexpr unsigned replaced = 1000;
    keel_waker_wake(tasks[replaced].waker);
    wait_for([&] { return keel_ws_sched_stats(scheduler).completed_total == 2; }, "old lifetime still active");
    keel_waker_release(tasks[replaced].waker);
    tasks.back().site = 30'000;
    tasks.back().entered = &entered;
    check(keel_ws_sched_spawn(scheduler, park_task, &tasks.back()) == KEEL_SPAWN_OK,
          "replacement lifetime admission failed");
    wait_for([&] { return entered.load(std::memory_order_acquire) == parked_count + 1 && sleeping(); },
             "replacement lifetime did not park");

    Scan during_reuse;
    while (!read_page(worker, 2, during_reuse).complete) {}
    check(during_reuse.records.size() == parked_count - 1, "scan included a reused or retired slot");
    const auto original = by_site.at(10'000 + replaced);
    for (const auto& record : during_reuse.records) {
        check(record.entity_id != original.entity_id, "later page used the wrong slot generation");
    }
    check(keel_ws_sched_obs_query(scheduler, 3), "epoch 3 rejected");
    Scan after_reuse;
    while (!read_page(worker, 3, after_reuse).complete) {}
    bool generation_matched = false;
    for (const auto& record : after_reuse.records) {
        if (record.entity_id == original.entity_id) {
            generation_matched = record.generation == original.generation + 1 &&
                                 record.last_site_id == tasks.back().site;
        }
    }
    check(generation_matched && after_reuse.records.size() == parked_count,
          "next epoch failed to see the replacement generation");
    for (unsigned index = 0; index < tasks.size(); ++index) {
        if (index == replaced) continue;
        keel_waker_wake(tasks[index].waker);
    }
    keel_ws_sched_destroy(scheduler);
    for (unsigned index = 0; index < tasks.size(); ++index) {
        if (index == replaced) continue;
        keel_waker_release(tasks[index].waker);
    }
}

struct Stall {
    std::binary_semaphore entered{0};
    std::binary_semaphore release{0};
};

void stalled_task(void* arg) {
    keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, 0, 0, 1234, 0, nullptr);
    keel_sched_obs_systemstack_call([](void* payload) -> void* {
        auto& stall = *static_cast<Stall*>(payload);
        stall.entered.release();
        stall.release.acquire();
        return nullptr;
    }, arg);
}

void test_stale_worker() {
    Stall stall;
    auto* scheduler = keel_ws_sched_create(1, 1);
    check(scheduler != nullptr, "stale-worker scheduler allocation failed");
    auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
    check(keel_ws_sched_spawn(scheduler, stalled_task, &stall) == KEEL_SPAWN_OK,
          "stalled task admission failed");
    check(stall.entered.try_acquire_for(5s), "worker did not enter native callback");
    check(keel_ws_sched_obs_query(scheduler, 1), "stalled query rejected");
    const auto before = keel_sched_obs_summary(worker, 1, 100, 99);
    const auto after = keel_sched_obs_summary(worker, 1, 100, 100);
    check(!before.stale && after.stale && after.ack_epoch == 0 && after.in_systemstack &&
          after.last_site_id == 1234 && after.running_since_mono_ns > 0,
          "stalled worker did not report its atomic summary after the deadline");
    keel_sched_obs_page_t page{};
    check(!keel_sched_obs_poll(worker, &page, nullptr, 0), "stalled worker published live stack data");
    stall.release.release();
    Scan scan;
    check(read_page(worker, 1, scan).complete && !keel_sched_obs_summary(worker, 1, 100, 100).stale,
          "recovered worker did not acknowledge the epoch");
    keel_ws_sched_destroy(scheduler);
}

constexpr std::uint64_t tag = 81;
constexpr std::uint64_t lease_id = 37;
constexpr std::array<PredicateInstruction, 2> instructions{{
    {2, 0, 0, 0, 0, 1}, {13, 0, 0, 0, 0, 0}
}};
constexpr std::array<std::byte, 16> key{std::byte{42}};

Credentials fixture_credentials() {
    Credentials credentials{};
    credentials.build_id[0] = std::byte{0x4b};
    credentials.token[0] = std::byte{0x18};
    return credentials;
}

std::uint64_t monotonic_ns() {
#ifdef _WIN32
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count();
#else
    timespec ts{};
    check(::clock_gettime(CLOCK_MONOTONIC, &ts) == 0, "cannot read monotonic clock");
    return std::uint64_t(ts.tv_sec) * 1'000'000'000 + ts.tv_nsec;
#endif
}

// These fixtures have one worker and one tracked parked task. Wait for each
// request's cursor page so the assertions do not depend on the runtime's 10 ms
// collection budget. Each fixture has a single control reader.
struct ParkedSnapshot {
    keel_ws_sched_t* scheduler;
    std::uint32_t epoch = 0;

    static keel_obs_status_t capture(void* ctx, std::uint16_t opcode, std::uint64_t entity_or_tag,
        std::uint32_t generation, const std::uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES],
        std::uint8_t* out, std::uint32_t* length) {
        auto& fixture = *static_cast<ParkedSnapshot*>(ctx);
        Evidence evidence;
        constexpr char hex[] = "0123456789abcdef";
        for (std::size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) {
            evidence.build_id += hex[build_id[i] >> 4];
            evidence.build_id += hex[build_id[i] & 15];
        }

        evidence.start_mono_ns = monotonic_ns();
        const auto epoch = ++fixture.epoch;
        check(keel_ws_sched_obs_query(fixture.scheduler, epoch), "fixture snapshot query rejected");
        auto* worker = keel_ws_sched_obs_worker(fixture.scheduler, 0);
        Scan scan;
        const auto page = read_page(worker, epoch, scan);
        check(page.complete && scan.records.size() == 1, "expected one tracked task in the fixture snapshot");
        const auto& record = scan.records.front();
        const bool causal = opcode == KEEL_OBS_OP_CAUSAL_SLICE;
        // park_task registers the same known tag for every task in these fixtures.
        if (opcode == KEEL_OBS_OP_OVERVIEW || (causal && entity_or_tag == parked_request_tag) ||
            (opcode == KEEL_OBS_OP_DRILL_DOWN && record.entity_id == entity_or_tag && record.generation == generation)) {
            evidence.entities.push_back(record);
        }
        const auto summary = keel_sched_obs_summary(worker, epoch, 0, 0);
        evidence.shards.push_back({0, summary.ack_epoch, summary.running_since_mono_ns, summary.last_site_id,
                                   summary.in_systemstack, summary.stale, summary.missed_slots != 0});
        evidence.end_mono_ns = monotonic_ns();
        const auto size = encode_evidence(evidence, {reinterpret_cast<std::byte*>(out), KEEL_OBS_SNAPSHOT_CAP});
        check(size.has_value(), "could not encode fixture snapshot");
        *length = static_cast<std::uint32_t>(*size);
        return causal || summary.missed_slots ? KEEL_OBS_PARTIAL : KEEL_OBS_OK;
    }
};

Event event(std::uint64_t time, std::uint64_t entity, std::uint64_t request,
            EventKind kind, std::uint64_t peer, std::uint64_t gen, std::uint64_t interval = 0) {
    return {time, entity, request, 1, 4, 0, static_cast<std::uint16_t>(kind), 0, {peer, gen, interval}};
}

class Peer final : public Transport {
public:
    explicit Peer(std::filesystem::path audit) : audit_(std::move(audit)) {
        evidence.build_id = "4b" + std::string(62, '0');
        evidence.start_mono_ns = 100;
        evidence.end_mono_ns = 10'000;
        evidence.dropped = 1;
        evidence.shards = {{0, 3, 0, 0, false, false}, {1, 2, 88, 1234, true, true}};
        for (std::uint32_t index = 0; index < 16; ++index) {
            keel_obs_entity_snap_t record{};
            record.entity_id = 555 + index;
            record.since_mono_ns = 120 + index;
            record.generation = 7;
            record.last_site_id = 8;
            record.entity_kind = KEEL_OBS_ENTITY_TASK;
            record.wait_kind = KEEL_OBS_WAIT_LOCK;
            record.wait_target_id = 987;
            record.wait_target_gen = 4;
            record.epoch = 3;
            record.async_depth = 4;
            record.async_sites[0] = 7;
            record.async_sites[1] = 8;
            record.async_sites[2] = 9;
            record.async_sites[3] = 10;
            evidence.entities.push_back(record);
        }
        evidence.events = {
            event(104, 101, tag, EventKind::handoff, 102, 4),
            event(109, 102, tag, EventKind::scope_child, 103, 3),
            event(105, 201,   2, EventKind::lock_acquire, 400, 1, 11),
            event(130, 201,   2, EventKind::lock_release, 400, 1, 11),
            event(110, 202, tag, EventKind::lock_wait_begin, 400, 1, 12),
            event(140, 202, tag, EventKind::lock_wait_end, 400, 1, 12),
            event(106, 211,   2, EventKind::lock_acquire, 400, 2, 21),
            event(130, 211,   2, EventKind::lock_release, 400, 2, 21),
            event(112, 301, tag, EventKind::io_submit, 619, 1),
            event(120, 302, tag, EventKind::io_complete, 619, 1),
            event(115, 311, tag, EventKind::io_submit, 620, 1),
            event(124, 312, tag, EventKind::io_complete, 620, 2),
            event(113, 999,  90, static_cast<EventKind>(22), 101, 1),
        };
    }

    Evidence evidence;
    std::size_t calls = 0;
    std::size_t opens = 0;
    std::size_t closes = 0;
    std::optional<std::uint64_t> lease_deadline;
    bool expire_on_reply = false;
    bool raw_stub = false;
    ParkedSnapshot* scheduler_snapshot = nullptr;
    bool wrong_request_id = false;
    std::uint32_t poll_count = 0;
    std::uint32_t fail_poll_at = 0;
    std::uint32_t corrupt_poll_at = 0;

    std::optional<std::size_t> exchange(Bytes request, std::span<std::byte> reply) override {
        ++calls;
        const auto frame = decode_frame(request);
        check(frame && frame->flags == 0 && frame->status == Status::ok, "client sent malformed frame");
        const auto args = frame->payload;
        const auto credentials = fixture_credentials();
        check(args.size() >= 64 && std::memcmp(args.data(), credentials.build_id.data(), 32) == 0 &&
              std::memcmp(args.data() + 32, credentials.token.data(), 32) == 0, "wrong wire auth");
        std::array<std::byte, max_payload> payload{};
        std::size_t size = 0;
        Status status = Status::ok;
        auto sample = evidence;
        switch (frame->opcode) {
            case Opcode::overview:
                check(args.size() == 64, "bad overview request size");
                if (scheduler_snapshot) {
                    std::uint32_t length = 0;
                    status = static_cast<Status>(ParkedSnapshot::capture(scheduler_snapshot, KEEL_OBS_OP_OVERVIEW,
                        0, 0, reinterpret_cast<const std::uint8_t*>(credentials.build_id.data()),
                        reinterpret_cast<std::uint8_t*>(payload.data()), &length));
                    size = length;
                    break;
                }
                if (raw_stub) {
                    put(std::span(payload), 20, std::uint32_t(1));
                    size = 24;
                    break;
                }
                sample.events.clear();
                size = encode_evidence(sample, payload).value();
                break;
            case Opcode::open_lease: {
                ++opens;
                std::ifstream audit(audit_);
                std::string line;
                std::size_t lines = 0;
                while (std::getline(audit, line)) {
                    ++lines;
                    const auto record = JsonReader(line).read();
                    check(record.at("action").text() == "open_lease" &&
                          record.at("idempotency_key").text() == "2a" + std::string(30, '0'),
                          "pre-lease audit was not immutable JSONL");
                }
                check(lines >= opens, "lease request arrived before its audit record");
                check(args.size() == 128 && args[64] == key[0] &&
                      le<std::uint64_t>(args, 80) > 0 && le<std::uint32_t>(args, 88) == 10 &&
                      le<std::uint32_t>(args, 92) == 2 && args[96] == std::byte{2} &&
                      args[112] == std::byte{13}, "OpenLease payload disagrees with stub");
                put(std::span(payload), 0, lease_id);
                if (!lease_deadline) lease_deadline = monotonic_ns() + le<std::uint64_t>(args, 80);
                put(std::span(payload), 8, expire_on_reply ? monotonic_ns() : *lease_deadline);
                size = 16;
                break;
            }
            case Opcode::drill_down:
                check(args.size() == 84 && le<std::uint64_t>(args, 64) == lease_id &&
                      le<std::uint64_t>(args, 72) == 555 && le<std::uint32_t>(args, 80) > 0,
                      "wrong drill-down identity on wire");
                if (raw_stub) {
                    status = Status::unavailable;
                    break;
                }
                sample.entities.resize(1);
                sample.events.clear();
                size = encode_evidence(sample, payload).value();
                break;
            case Opcode::causal_slice:
                check(args.size() == 80 && le<std::uint64_t>(args, 64) == lease_id &&
                      le<std::uint64_t>(args, 72) == tag, "bad causal request");
                if (raw_stub) {
                    status = Status::unavailable;
                    break;
                }
                sample.entities.clear();
                size = encode_evidence(sample, payload).value();
                break;
            case Opcode::poll_ring:
                check(raw_stub && args.size() == 80 && le<std::uint64_t>(args, 64) == lease_id &&
                      le<std::uint32_t>(args, 72) == 0 && le<std::uint32_t>(args, 76) == 16,
                      "bad runtime ring poll");
                ++poll_count;
                if (poll_count == fail_poll_at) return std::nullopt;
                put(std::span(payload), 4, std::uint32_t(3));
                size = 8;
                status = Status::partial;
                if (poll_count == 1 || poll_count == corrupt_poll_at) {
                    put(std::span(payload), 0, std::uint32_t(2));
                    put(std::span(payload), 8, std::uint64_t(100));
                    put(std::span(payload), 16, std::uint64_t(202));
                    put(std::span(payload), 24, tag);
                    put(std::span(payload), 32, std::uint32_t(1));
                    put(std::span(payload), 72, std::uint64_t(101));
                    put(std::span(payload), 80, std::uint64_t(203));
                    put(std::span(payload), 88, tag + 1);
                    put(std::span(payload), 96, std::uint32_t(1));
                    if (poll_count == corrupt_poll_at) put(std::span(payload), 104, std::uint32_t(1));
                    size += 2 * 64;
                }
                break;
            case Opcode::close_lease:
                ++closes;
                check(args.size() == 72 && le<std::uint64_t>(args, 64) == lease_id,
                      "bad CloseLease payload");
                break;
            default:
                check(false, "unexpected opcode");
        }
        const auto flags = frame->opcode == Opcode::open_lease
            ? (opens == 1 ? KEEL_OBS_WIRE_LEASE_FRESH : KEEL_OBS_WIRE_LEASE_REPLAYED) : 0;
        return encode_frame({frame->opcode, flags, frame->request_id + wrong_request_id, status,
                             Bytes(payload).first(size)}, reply);
    }
private:
    std::filesystem::path audit_;
};

#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_CALLOC)
void test_missed_observation_slot() {
    auto* calibration = keel_ws_sched_create(1, 1);
    check(calibration != nullptr, "scheduler calibration setup failed");
    // The first registry block is the last allocation on this spawn path.
    record_calloc_size = true;
    const auto baseline = keel_ws_sched_spawn(calibration, [](void*) {}, nullptr);
    record_calloc_size = false;
    keel_ws_sched_destroy(calibration);
    check(baseline == KEEL_SPAWN_OK && last_calloc_size > 0, "could not identify the registry allocation");

    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    Client client(peer, fixture_credentials(), audit);
    auto* scheduler = keel_ws_sched_create(1, 2);
    check(scheduler != nullptr, "scheduler setup failed");
    auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
    std::atomic<unsigned> entered = 0;
    Parked untracked{.site = 123, .entered = &entered};
    Parked tracked{.site = 456, .entered = &entered};
    fail_calloc_size = last_calloc_size;
    const auto admission = keel_ws_sched_spawn(scheduler, park_task, &untracked);
    check(calloc_failed && admission == KEEL_SPAWN_OK &&
          keel_sched_obs_summary(worker, 0, 0, 0).missed_slots == 1,
          "registry allocation failure rejected admission or was not counted");
    check(keel_ws_sched_spawn(scheduler, park_task, &tracked) == KEEL_SPAWN_OK,
          "scheduler did not recover registry allocation for a later admission");
    wait_for([&] {
        keel_ws_worker_stats_t stats{};
        return entered.load(std::memory_order_acquire) == 2 &&
               keel_ws_sched_worker_stats(scheduler, 0, &stats) && stats.sleeping;
    }, "tasks did not park after registry allocation failure");

    ParkedSnapshot snapshot{scheduler};
    peer.scheduler_snapshot = &snapshot;
    const auto overview = client.overview(2048);
    const auto json = inspect(overview, 2048);
    const auto& missing = json.at("coverage").at("missing").items();
    const auto& candidates = json.at("data").at("candidates").items();
    check(overview.status == Status::partial && missing.size() == 1 &&
          missing.front().text() == "scheduler_snapshot" && candidates.size() == 1 &&
          candidates.front().at("last_site_id").number<unsigned>() == tracked.site,
          "snapshot did not report the missed task or lost the tracked task");
    keel_waker_wake(untracked.waker);
    keel_waker_wake(tracked.waker);
    keel_ws_sched_destroy(scheduler);
    keel_waker_release(untracked.waker);
    keel_waker_release(tracked.waker);

    auto* local = keel_local_sched_create(1);
    check(local != nullptr, "local scheduler setup failed");
    bool ran = false;
    calloc_failed = false;
    fail_calloc_size = last_calloc_size;
    const auto local_admission = keel_local_sched_spawn(local, [](void* arg) {
        keel_coro_yield();
        *static_cast<bool*>(arg) = true;
    }, &ran);
    check(calloc_failed && local_admission == KEEL_SPAWN_OK &&
          keel_sched_obs_summary(keel_local_sched_obs_worker(local), 0, 0, 0).missed_slots == 1,
          "local scheduler rejected or failed to report the untracked task");
    check(keel_local_sched_wait_idle(local, 0) && ran, "untracked local task did not resume after yielding");
    keel_local_sched_destroy(local);
}
#endif

void test_funnel() {
    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    Client client(peer, fixture_credentials(), audit);
    const auto overview = client.overview(8192);
    const auto summary = inspect(overview, 8192);
    const auto& shards = summary.at("coverage").at("shard_epochs").items();
    check(overview.status == Status::partial && shards.size() == 2 &&
          shards[0].at("status").text() == "ok" && shards[1].at("status").text() == "stale" &&
          shards[1].at("running_since").number<unsigned>() == 88 &&
          shards[1].at("last_site").number<unsigned>() == 1234 && shards[1].at("in_systemstack").flag(),
          "overview lacks honest stale-worker coverage");
    check(summary.at("data").at("anomaly_distribution").items().front().at("count").number<unsigned>() == 16,
          "overview did not aggregate anomalies");
    check(summary.at("data").at("candidates").items().size() == 16, "overview candidates missing");
    auto trimmed = client.overview(1150);
    auto compact = inspect(trimmed, 1150);
    check(trimmed.status == Status::partial &&
          compact.at("data").at("candidates").items().size() < 16 &&
          !compact.at("coverage").at("missing").items().empty() &&
          compact.at("data").at("anomaly_distribution").items().size() == 1,
          "overview budget discarded coverage or distribution ahead of samples");

    const auto lease = client.open_lease({10, instructions}, 20'000, key);
    check(lease.status == Status::ok && lease.lease_id == lease_id, "OpenLease failed");
    const auto repeated = client.open_lease({10, instructions}, 30'000, key);
    check(repeated.lease_id == lease_id &&
          inspect(repeated, 2048).at("guardrails").at("ttl_remaining_ms").number<unsigned>() <= 20'000,
          "idempotent lease extended the original TTL");
    const auto detail = client.drill_down(lease_id, 555, 7, 4096);
    const auto entity = inspect(detail, 4096).at("data").at("entity");
    check(entity.at("entity_id").number<unsigned>() == 555 &&
          entity.at("generation").number<unsigned>() == 7 && entity.at("async_sites").items().size() == 4,
          "drill-down did not return one verified entity");
    const auto mismatch = client.drill_down(lease_id, 555, 6, 4096);
    check(mismatch.status == Status::unavailable && mismatch.json.find("entity_generation") != std::string::npos &&
          mismatch.json.find("async_sites") == std::string::npos, "wrong generation escaped validation");

    const auto slice = client.causal_slice(lease_id, tag, 8192);
    const auto data = inspect(slice, 8192).at("data");
    check(data.at("history_gap").flag(), "dropped ring history was hidden");
    const auto& edges = data.at("causal_edges").items();
    check(edges.size() == 4 && edges[0].at("kind").text() == "task_handoff" &&
          edges[1].at("kind").text() == "task_scope" && edges[2].at("kind").text() == "io_token_match" &&
          edges[3].at("kind").text() == "lock_overlap", "causal edge evidence was overclaimed or lost");
    const auto& correlated = data.at("correlated").items();
    bool adjacent = false, mismatch_correlated = false;
    for (const auto& sample : correlated) {
        const auto id = sample.at("entity_id").number<unsigned>();
        adjacent |= id == 999;
        mismatch_correlated |= id == 312;
        check(id != 101 && id != 201 && id != 302, "proven evidence leaked into correlated samples");
    }
    check(adjacent && mismatch_correlated, "time-adjacent evidence was not separated");
    check(client.close_lease(lease_id).status == Status::ok &&
          client.drill_down(lease_id, 555, 7, 4096).status == Status::expired,
          "closed lease could still drill down");
}

void test_budget() {
    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    Client client(peer, fixture_credentials(), audit);
    for (unsigned index = 0; index < 140; ++index) {
        peer.evidence.events.push_back(event(200 + index, 900 + index, 90,
                                             static_cast<EventKind>(10), 0, 0));
    }
    const auto denied = client.overview(15);
    check(denied.status == Status::denied && denied.json.empty() && peer.calls == 0,
          "undersized budget reached the wire or emitted an oversized denial");
    const auto lease = client.open_lease({10, instructions}, 20'000, key);
    check(lease.status == Status::ok, "budget fixture could not lease");

    constexpr std::size_t budget = 8500;
    auto page = client.causal_slice(lease_id, tag, budget);
    check(inspect(page, budget).at("data").at("causal_edges").items().size() == 4 &&
          !page.cursor.empty(), "sample tails displaced critical causal edges");
    const auto first_cursor = page.cursor;
    const auto calls = peer.calls;
    const auto wrong_tag = client.causal_slice(lease_id, tag + 1, budget, first_cursor);
    const auto wrong_lease = client.causal_slice(lease_id + 1, tag, budget, first_cursor);
    check(wrong_tag.status == Status::denied && wrong_lease.status == Status::denied,
          "cursor escaped its original lease or request tag");
    const auto too_small = client.causal_slice(lease_id, tag, 510, first_cursor);
    check(too_small.status == Status::denied && too_small.json.empty(),
          "undersized continuation emitted JSON or consumed its cursor");
    std::size_t total = page.tokens_used;
    std::size_t pages = 1;
    std::size_t samples = inspect(page, budget).at("data").at("correlated").items().size();
    while (!page.cursor.empty()) {
        page = client.causal_slice(lease_id, tag, budget * 100, page.cursor);
        if (page.status == Status::denied) {
            check(page.json.empty(), "exhausted cumulative budget emitted a continuation");
            break;
        }
        const auto json = inspect(page, budget - total);
        check(json.at("coverage").at("window").at("start_mono_ns").number<unsigned>() == 100 &&
              json.at("coverage").at("window").at("end_mono_ns").number<unsigned>() == 10'000,
              "pagination changed the evidence window");
        total += page.tokens_used;
        samples += json.at("data").at("correlated").items().size();
        ++pages;
        check(pages < 8, "pagination continued after exhausting its cap");
    }
    check(pages >= 2 && total <= budget && samples < 140 && peer.calls == calls,
          "pagination bypassed the cumulative budget or fetched a new window");
    check(client.causal_slice(lease_id, tag, budget * 100, first_cursor).status == Status::denied &&
          client.causal_slice(lease_id, tag, budget * 100).status == Status::denied,
          "replayed cursor or restarted slice reset the original budget");
}

void test_smaller_continuation_cap() {
    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    peer.evidence.shards.clear();
    peer.evidence.dropped = 0;
    peer.evidence.events = {event(100, 999, tag, static_cast<EventKind>(10), 0, 0)};
    for (unsigned index = 0; index < 35; ++index) {
        peer.evidence.events.push_back(event(101 + index, 900 + index, tag + 1,
                                             static_cast<EventKind>(10), 0, 0));
    }
    Client client(peer, fixture_credentials(), audit);
    check(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "lease setup failed");
    constexpr std::size_t budget = 10'000;
    const auto first = client.causal_slice(lease_id, tag, budget);
    const auto first_json = inspect(first, budget);
    const auto& rows = first_json.at("data").at("correlated");
    check(rows.items().size() == 32 && !first.cursor.empty(), "fixture did not leave three rows pending");
    const auto row_size = rows.items().front().source.size();
    // Match a two-row terminal response but leave too little room for its cursor.
    const auto two_row_cap = first.tokens_used - 30 * (row_size + 1) - 7;
    const auto second = client.causal_slice(lease_id, tag, two_row_cap, first.cursor);
    const auto second_json = inspect(second, two_row_cap);
    const auto& resumed = second_json.at("data").at("correlated").items();
    check(resumed.size() == 1 && resumed.front().at("entity_id").number<unsigned>() == 932 &&
          !second.cursor.empty(), "smaller continuation cap discarded pending evidence");

    const auto blocked = client.causal_slice(lease_id, tag, two_row_cap - row_size - 1, second.cursor);
    check(blocked.status == Status::denied && blocked.json.empty(), "terminal truncation consumed the cursor");
    const auto last = client.causal_slice(lease_id, tag, budget, second.cursor);
    const auto last_json = inspect(last, budget - first.tokens_used - second.tokens_used);
    const auto& remaining = last_json.at("data").at("correlated").items();
    check(last.cursor.empty() && remaining.size() == 2 &&
          remaining[0].at("entity_id").number<unsigned>() == 933 &&
          remaining[1].at("entity_id").number<unsigned>() == 934,
          "retry lost or repeated rows after an undersized continuation");
}

void test_audit_denial() {
    TempDirectory temp;
    Peer peer(temp.path);
    Client client(peer, fixture_credentials(), temp.path);
    const auto denied = client.open_lease({10, instructions}, 1000, key);
    check(denied.status == Status::denied && peer.opens == 0 && peer.calls == 0 &&
          denied.json.find("audit_log") != std::string::npos, "unwritable audit sink issued a lease");
}

void test_expired_lease_reply() {
    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    Client client(peer, fixture_credentials(), audit);
    check(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "lease setup failed");
    peer.lease_deadline = monotonic_ns() + 2'000'000'000;
    const auto replay = client.open_lease({10, instructions}, 20'000, key);
    check(replay.status == Status::ok &&
          inspect(replay, 2048).at("guardrails").at("ttl_remaining_ms").number<unsigned>() <= 2000,
          "idempotent replay ignored the returned deadline");
    peer.expire_on_reply = true;
    check(client.open_lease({10, instructions}, 20'000, key).status == Status::expired && peer.closes == 0,
          "expired replay closed the remote lease");
    const auto calls = peer.calls;
    check(client.causal_slice(lease_id, tag, 2048).status == Status::expired && peer.calls == calls,
          "expired lease reply left the lease usable");

    const auto fresh_audit = temp.path / "fresh.jsonl";
    Peer fresh_peer(fresh_audit);
    fresh_peer.expire_on_reply = true;
    Client fresh(fresh_peer, fixture_credentials(), fresh_audit);
    check(fresh.open_lease({10, instructions}, 20'000, key).status == Status::expired && fresh_peer.closes == 1,
          "expired fresh admission did not trigger a close");
}

void test_stub_ring_fallback() {
    TempDirectory temp;
    const auto audit = temp.path / "audit.jsonl";
    Peer peer(audit);
    peer.raw_stub = true;
    Client client(peer, fixture_credentials(), audit);
    auto overview = client.overview(2048);
    check(overview.status == Status::partial &&
          inspect(overview, 2048).at("data").at("worker_count").number<unsigned>() == 1,
          "stub overview did not expose the scheduler evidence gap");
    check(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "stub lease failed");
    auto slice = client.causal_slice(lease_id, tag, 2048);
    auto json = inspect(slice, 2048);
    check(slice.status == Status::partial && peer.poll_count == 2 &&
          json.at("data").at("history_gap").flag() &&
          json.at("coverage").at("dropped").number<unsigned>() == 3,
          "stub ring fallback lost or double-counted ring drops");
    peer.wrong_request_id = true;
    check(client.close_lease(lease_id).status == Status::unavailable,
          "client accepted an unrelated response");
}

void test_stub_ring_poll_failure() {
    for (const bool malformed : {false, true}) {
        TempDirectory temp;
        const auto audit = temp.path / "audit.jsonl";
        Peer peer(audit);
        peer.raw_stub = true;
        if (malformed) peer.corrupt_poll_at = 2;
        else peer.fail_poll_at = 2;
        Client client(peer, fixture_credentials(), audit);
        check(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "stub lease failed");
        const auto slice = client.causal_slice(lease_id, tag, 2048);
        const auto json = inspect(slice, 2048);
        const auto& coverage = json.at("coverage");
        const auto& samples = json.at("data").at("correlated").items();
        check(slice.status == Status::partial && peer.poll_count == 2 &&
              coverage.at("missing").items().front().text() == "event_history" &&
              coverage.at("dropped").number<unsigned>() == 3 &&
              coverage.at("window").at("start_mono_ns").number<unsigned>() == 100 &&
              coverage.at("window").at("end_mono_ns").number<unsigned>() == 101 &&
              samples.size() == 1 && samples.front().at("entity_id").number<unsigned>() == 203,
              "ring poll failure lost a validated page or exposed corrupt evidence");
    }
}

#ifndef _WIN32
void test_half_open_lease() {
    TempDirectory temp;
    const auto socket = temp.path / "obs.sock";
    const auto credentials = fixture_credentials();
    constexpr auto probe_window = 500ms;
    keel_obs_config_t config{};
    std::memcpy(config.auth.build_id, credentials.build_id.data(), credentials.build_id.size());
    std::memcpy(config.auth.token, credentials.token.data(), credentials.token.size());
    config.worker_count = 1;
    config.ring_capacity = 16;
    config.attempts_per_worker = 32;
    config.page_units_per_worker = 64;
    config.probe_units = 8;
    config.soft_pressure = 2;
    config.hard_pressure = 4;
    config.max_ttl_ns = 15'000'000'000;
    config.budget_window_ns = 1'000'000;
    config.cooldown_ns = 1'000'000;
    config.probe_window_ns = std::chrono::nanoseconds(probe_window).count();
    std::unique_ptr<keel_obs_stub_t, decltype(&keel_obs_destroy)> stub(keel_obs_init(&config), keel_obs_destroy);
    check(stub && keel_obs_listen(stub.get(), socket.c_str()) >= 0, "half-open UDS setup failed");
    check(keel_obs_health(stub.get(), config.hard_pressure) == KEEL_OBS_OPEN, "breaker did not open");
    wait_for([&] { return keel_obs_health(stub.get(), 0) == KEEL_OBS_HALF_OPEN; }, "breaker did not enter half-open");
    std::jthread server([&](std::stop_token stop) {
        while (!stop.stop_requested()) {
            if (keel_obs_serve_once(stub.get()) != 0) std::this_thread::sleep_for(1ms);
        }
    });

    UnixTransport transport(socket.string());
    Client client(transport, credentials, temp.path / "audit.jsonl");
    const auto lease = client.open_lease({KEEL_OBS_TASK_PARK, instructions}, 10'000, key);
    const auto ttl = inspect(lease, 2048).at("guardrails").at("ttl_remaining_ms").number<unsigned>();
    check(lease.status == Status::ok && ttl > 0 && ttl <= probe_window.count(),
          "client ignored the real stub's half-open deadline");
    const auto expires_by = Clock::now() + probe_window;
    keel_obs_event_rec_t sample{};
    sample.site_id = KEEL_OBS_TASK_PARK;
    sample.generation = 1;
    sample.entity_id = 123;
    sample.request_tag = tag;
    check(keel_obs_emit(stub.get(), 0, sample) == KEEL_OBS_EMIT_RECORDED, "probe did not record an event");
    const auto slice = client.causal_slice(lease.lease_id, tag, 2048);
    const auto json = inspect(slice, 2048);
    check(slice.status == Status::partial &&
          json.at("coverage").at("window").at("start_mono_ns").number<std::uint64_t>() > 0,
          "half-open lease did not populate the ring cache");
    std::this_thread::sleep_until(expires_by);
    check(client.causal_slice(lease.lease_id, tag + 1, 2048).status == Status::expired,
          "cached ring evidence escaped the half-open deadline");
}

void test_uds() {
    TempDirectory temp;
    auto path = (temp.path / "obs.sock").string();
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    check(path.size() < sizeof(addr.sun_path), "test socket path too long");
    std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);
    const auto listener = ::socket(AF_UNIX, SOCK_STREAM, 0);
    check(listener >= 0 && ::bind(listener, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0 &&
          ::listen(listener, 1) == 0, "test UDS bind failed");
    std::thread server([&] {
        const auto fd = ::accept(listener, nullptr, nullptr);
        check(fd >= 0, "test UDS accept failed");
        std::array<std::byte, header_size> request{};
        for (std::size_t pos = 0; pos < request.size();) {
            const auto size = ::recv(fd, request.data() + pos, request.size() - pos, 0);
            check(size > 0, "test UDS request truncated");
            pos += static_cast<std::size_t>(size);
        }
        auto frame = decode_frame(request);
        check(frame && frame->opcode == Opcode::get_manifest, "invalid request on real UDS");
        const std::array payload{std::byte{4}, std::byte{6}};
        std::array<std::byte, header_size + payload.size()> reply{};
        check(encode_frame({frame->opcode, 0, frame->request_id, Status::ok, payload}, reply) == reply.size(),
              "test UDS peer could not encode reply");
        for (const auto& byte : reply) {
            check(::send(fd, &byte, 1, 0) == 1, "test UDS reply write failed");
        }
        ::close(fd);
    });
    UnixTransport transport(path);
    std::array<std::byte, header_size> request{};
    std::array<std::byte, max_frame> reply{};
    check(encode_frame({Opcode::get_manifest, 0, 9, Status::ok, {}}, request) == request.size(),
          "test UDS encoding failed");
    const auto count = transport.exchange(request, reply);
    check(count == header_size + 2, "UDS short transfers lost framing");
    auto frame = decode_frame(Bytes(reply).first(*count));
    check(frame && frame->request_id == 9 && frame->payload.back() == std::byte{6},
          "wrong response from real UDS peer");
    server.join();
    ::close(listener);
}

void test_cli(const char* compiler) {
    TempDirectory directory;
    const auto socket = directory.path / "watch.sock";
    const auto plan = directory.path / "plan.json";
    std::ofstream(plan) << R"({"site_id":12,"instructions":[{"op":2,"dst":0,"imm":1},{"op":13,"src0":0}]})";

    auto* scheduler = keel_ws_sched_create(1, 1);
    check(scheduler != nullptr, "live CLI scheduler allocation failed");
    std::atomic<unsigned> entered = 0;
    Parked task{.site = 456, .entered = &entered};
    check(keel_ws_sched_spawn(scheduler, park_task, &task) == KEEL_SPAWN_OK, "live CLI park admission failed");
    wait_for([&] {
        keel_ws_worker_stats_t stats{};
        return entered.load(std::memory_order_acquire) == 1 && keel_ws_sched_worker_stats(scheduler, 0, &stats) && stats.sleeping;
    }, "live CLI task never parked");
    ParkedSnapshot snapshot{scheduler};
    keel_obs_config_t config{};
    std::memset(config.auth.build_id, 0x44, sizeof(config.auth.build_id));
    std::memset(config.auth.token, 0x11, sizeof(config.auth.token));
    config.worker_count = 1;
    config.ring_capacity = 16;
    config.attempts_per_worker = 32;
    // One lease covers both drill-down and causal-slice.
    config.page_units_per_worker = 2 * (KEEL_OBS_SNAPSHOT_PAGES + KEEL_OBS_PAGE_MAX);
    config.probe_units = 8;
    config.soft_pressure = 2;
    config.hard_pressure = 4;
    config.max_ttl_ns = 15'000'000'000;
    config.budget_window_ns = 1'000'000;
    config.cooldown_ns = 10'000'000;
    config.probe_window_ns = 1'000'000;
    config.snapshot = ParkedSnapshot::capture;
    config.snapshot_ctx = &snapshot;
    auto* stub = keel_obs_init(&config);
    check(stub && keel_obs_listen(stub, socket.c_str()) >= 0, "live CLI UDS setup failed");
    std::jthread server([&](std::stop_token stop) {
        while (!stop.stop_requested()) {
            if (keel_obs_serve_once(stub) != 0) std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
    });

    const auto invoke = [&](std::vector<std::string> args) {
        args.insert(args.begin(), "obs");
        args.insert(args.end(), {"--json", "--target", socket.string(), "--token", std::string(64, '1')});
        const auto reply = keel::driver::detail::run_process(compiler, args);
        if (reply.status != 0) {
            std::fprintf(stderr, "obs %s exited with status %d\n", args[1].c_str(), reply.status);
            check(false, reply.err.empty() ? reply.out.c_str() : reply.err.c_str());
        }
        check(!reply.out.empty(), reply.err.empty() ? "obs CLI returned no JSON" : reply.err.c_str());
        return reply.out;
    };
    const auto overview_text = invoke({"overview"});
    const auto overview = JsonReader(overview_text).read();
    const auto& candidates = overview.at("data").at("candidates").items();
    check(overview.at("status").text() == "ok" && candidates.size() == 1, "missing live entity in overview");
    const auto entity = std::string(candidates.front().at("entity_id").source) + ":" +
        std::string(candidates.front().at("generation").source);
    const auto open_text = invoke({"probe", "open", "--plan", plan.string(), "--idempotency-key", "live-cli", "--ttl", "10s"});
    const auto open = JsonReader(open_text).read();
    const auto lease = std::string(open.at("data").at("lease_id").source);
    check(!lease.empty(), "missing live lease id");
    const auto drill_text = invoke({"drill-down", "--lease", lease, "--entity", entity, "--max-tokens", "2000"});
    const auto drill = JsonReader(drill_text).read();
    const auto& record = drill.at("data").at("entity");
    check(record.at("last_site_id").number<unsigned>() == 456 && record.at("async_sites").items().size() == 4,
          "drill-down lost scheduler cursor fields");
    const auto slice_text = invoke({"causal-slice", "--lease", lease, "--request-tag",
                                    std::to_string(parked_request_tag), "--max-tokens", "2000"});
    const auto slice = JsonReader(slice_text).read();
    const auto& records = slice.at("data").at("entities").items();
    check(records.size() == 1 && records.front().at("entity_id").source == record.at("entity_id").source,
          "causal slice lost the tagged entity");
    check(JsonReader(invoke({"probe", "close", "--lease", lease})).read().at("status").text() == "ok", "live lease close failed");

    server.request_stop();
    server.join();
    keel_obs_destroy(stub);
    keel_waker_wake(task.waker);
    keel_ws_sched_destroy(scheduler);
    keel_waker_release(task.waker);
    std::puts("PASS live keelc obs UDS workflow");
}
#endif

} // namespace

int main([[maybe_unused]] int argc, [[maybe_unused]] char** argv) {
    const std::pair<const char*, void(*)()> tests[] = {
        {"wire framing", test_wire},
        {"scheduler cursor and generation reuse", test_cursor},
        {"stalled worker summary", test_stale_worker},
#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_CALLOC)
        {"scheduler admission with observation allocation failure", test_missed_observation_slot},
#endif
        {"progressive disclosure and causal edges", test_funnel},
        {"complete and cumulative token budget", test_budget},
        {"smaller continuation token cap", test_smaller_continuation_cap},
        {"fail-closed audit", test_audit_denial},
        {"expired lease reply and replay", test_expired_lease_reply},
        {"runtime ring poll fallback", test_stub_ring_fallback},
        {"runtime ring poll failure preserves evidence", test_stub_ring_poll_failure},
#ifndef _WIN32
        {"half-open lease deadline over UDS", test_half_open_lease},
        {"local UDS framing", test_uds},
#endif
    };
    for (const auto& [name, test] : tests) {
        test();
        std::printf("PASS %s\n", name);
    }
    std::size_t total = std::size(tests);
#ifndef _WIN32
    if (argc == 2) {
        test_cli(argv[1]);
        ++total;
    }
#endif
    std::printf("%zu/%zu tests passed\n", total, total);
}
