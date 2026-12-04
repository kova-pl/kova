#!/usr/bin/env python3
"""Black-box migration of tests/test_obs_client_cursor.cpp.

The probe uses the public Client, UnixTransport, scheduler and stub APIs and
emits one JSON object per observation.  Assertions stay in Python so each
scenario, checkpoint and expected value is visible in the migrated suite.
"""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]

PROBE = r'''
#include "keel/obs/obs_client.hpp"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_stackless.h"
#include "keel/runtime/rt_obs_stub.h"
#include "keel/common/json.hpp"
#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <optional>
#include <random>
#include <semaphore>
#include <sstream>
#include <thread>
#include <vector>
#ifndef _WIN32
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif
#ifdef __APPLE__
#include <malloc/malloc.h>
#elif defined(KEEL_TEST_WRAP_CALLOC)
extern "C" void* __real_calloc(std::size_t, std::size_t);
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
if (fail_calloc_size && count * size == fail_calloc_size) { fail_calloc_size = 0; calloc_failed = true; return nullptr; }
#ifdef __APPLE__
return malloc_zone_calloc(malloc_default_zone(), count, size);
#else
return __real_calloc(count, size);
#endif
}
#endif
namespace {
using namespace keel::obs;
using keel::sema::JsonReader;
using Clock = std::chrono::steady_clock;
using Bytes = std::span<const std::byte>;
using namespace std::chrono_literals;
std::string q(std::string_view s) {
std::string o = "\"";
for (char ch : s) {
switch (ch) {
case '"': o += "\\\""; break; case '\\': o += "\\\\"; break;
case '\n': o += "\\n"; break; case '\r': o += "\\r"; break; case '\t': o += "\\t"; break;
default:
if (static_cast<unsigned char>(ch) < 32) {
char e[8]; std::snprintf(e, sizeof e, "\\u%04x", static_cast<unsigned>(ch)); o += e;
} else o += ch;
}
}
return o + "\"";
}
std::string b(bool v) { return v ? "true" : "false"; } const char* sn(Status s) {
switch (s) {
case Status::ok: return "ok"; case Status::partial: return "partial";
case Status::unavailable: return "unavailable"; case Status::denied: return "denied";
case Status::expired: return "expired"; case Status::bad_request: return "bad_request";
case Status::breaker_open: return "breaker_open";
}
return "unknown";
}
std::string resp(const Response& r) {
return "{\"status\":" + q(sn(r.status)) + ",\"json\":" + q(r.json) + ",\"json_bytes\":" + std::to_string(r.json.size()) + ",\"tokens\":" + std::to_string(r.tokens_used) + ",\"cursor\":" + q(r.cursor) + ",\"lease_id\":" + std::to_string(r.lease_id) + "}";
}
std::string inner(std::string_view fields) {
if (fields.size() >= 2 && fields.front() == '{' && fields.back() == '}') return std::string(fields.substr(1, fields.size() - 2));
return std::string(fields);
}
void emit(const char* scenario, const char* checkpoint, std::string fields = {}) {
std::cout << "{\"scenario\":" << q(scenario) << ",\"checkpoint\":" << q(checkpoint) << (fields.empty() ? "" : ",") << inner(fields) << "}\n";
}
void emit_resp(const char* scenario, const char* checkpoint, const Response& r, std::string extra = {}) { emit(scenario, checkpoint, inner(resp(r)) + (extra.empty() ? "" : "," + inner(extra))); } void require(bool ok, const char* message) {
if (!ok) { std::cerr << "FATAL: " << message << '\n'; std::exit(1); }
}
template<class Predicate> void wait_for(Predicate done, const char* message) {
const auto deadline = Clock::now() + 20s;
while (!done()) { require(Clock::now() < deadline, message); std::this_thread::sleep_for(100us); }
}
struct TempDirectory {
std::filesystem::path path;
TempDirectory() {
const auto base = std::filesystem::temp_directory_path();
std::random_device random;
for (int i = 0; i < 10; ++i) {
path = base / ("keel-obs-py-" + std::to_string(random()));
if (std::filesystem::create_directory(path)) return;
}
require(false, "could not create temporary test directory");
}
~TempDirectory() { std::filesystem::remove_all(path); }
};
template<class T> T le(Bytes input, std::size_t at) {
std::uint64_t value = 0;
for (std::size_t i = 0; i < sizeof(T); ++i)
value |= std::to_integer<std::uint64_t>(input[at + i]) << (8 * i);
return static_cast<T>(value);
}
template<class T> void put(std::span<std::byte> out, std::size_t at, T value) {
for (std::size_t i = 0; i < sizeof(T); ++i) out[at + i] = std::byte(value >> (8 * i));
}
constexpr std::uint64_t tag = 81;
constexpr std::uint64_t lease_id = 37;
constexpr std::uint64_t parked_request_tag = 120;
constexpr std::array<PredicateInstruction, 2> instructions{{{2, 0, 0, 0, 0, 1}, {13, 0, 0, 0, 0, 0}}};
constexpr std::array<std::byte, 16> key{std::byte{42}};
Credentials fixture_credentials() { Credentials c{}; c.build_id[0] = std::byte{0x4b}; c.token[0] = std::byte{0x18}; return c; } std::uint64_t monotonic_ns() {
timespec ts{}; require(::clock_gettime(CLOCK_MONOTONIC, &ts) == 0, "cannot read monotonic clock");
return std::uint64_t(ts.tv_sec) * 1'000'000'000 + ts.tv_nsec;
}
struct Parked { keel_carrier_waker_t waker{}; std::uint32_t site = 0; std::atomic<unsigned>* entered = nullptr; };
void park_task(void* arg) {
auto& task = *static_cast<Parked*>(arg);
task.waker = keel_coro_arm_waker();
require(task.waker.target != nullptr, "waker allocation failed");
std::array<keel_async_frame_hdr_t, 6> frames{};
for (std::size_t i = 0; i < frames.size(); ++i) {
frames[i].suspend_point = static_cast<std::uint32_t>(100 + i);
if (i + 1 < frames.size()) frames[i].parent = &frames[i + 1];
}
keel_sched_obs_note_wait(KEEL_OBS_WAIT_LOCK, 987, 4, task.site, parked_request_tag, frames.data());
task.entered->fetch_add(1, std::memory_order_release);
require(keel_coro_park_with_waker(task.waker, 0), "parked task lost wake");
keel_coro_disarm_waker(task.waker);
}
void yield_task(void* arg) {
auto& switches = *static_cast<std::uint32_t*>(arg);
for (; switches < 1'000'000; ++switches) keel_coro_yield();
}
struct Scan { std::vector<keel_obs_entity_snap_t> records; std::size_t pages = 0; };
keel_sched_obs_page_t read_page(keel_sched_obs_worker_t* worker, std::uint32_t epoch, Scan& scan) { keel_sched_obs_page_t page{};
std::array<keel_obs_entity_snap_t, KEEL_OBS_CURSOR_SLOTS> records{};
const auto deadline = Clock::now() + 20s;
while (!keel_sched_obs_poll(worker, &page, records.data(), records.size())) {
require(Clock::now() < deadline, "worker did not publish next cursor page");
std::this_thread::sleep_for(100us);
}
require(page.epoch == epoch && page.slots_scanned <= 64 && page.count <= page.slots_scanned, "cursor tick exceeded the 64-slot limit");
++scan.pages; scan.records.insert(scan.records.end(), records.begin(), records.begin() + page.count); return page;
}
struct ParkedSnapshot { keel_ws_sched_t* scheduler; std::uint32_t epoch = 0;
static keel_obs_status_t capture(void* ctx, std::uint16_t opcode, std::uint64_t entity_or_tag,
std::uint32_t generation, const std::uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES], std::uint8_t* out, std::uint32_t* length) {
auto& fixture = *static_cast<ParkedSnapshot*>(ctx); Evidence evidence; constexpr char hex[] = "0123456789abcdef";
for (std::size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) {
evidence.build_id += hex[build_id[i] >> 4]; evidence.build_id += hex[build_id[i] & 15]; }
evidence.start_mono_ns = monotonic_ns(); const auto epoch = ++fixture.epoch;
require(keel_ws_sched_obs_query(fixture.scheduler, epoch), "fixture snapshot query rejected");
auto* worker = keel_ws_sched_obs_worker(fixture.scheduler, 0); Scan scan; const auto page = read_page(worker, epoch, scan);
require(page.complete && scan.records.size() == 1, "expected one tracked task in fixture snapshot");
const auto& record = scan.records.front(); const bool causal = opcode == KEEL_OBS_OP_CAUSAL_SLICE;
if (opcode == KEEL_OBS_OP_OVERVIEW || (causal && entity_or_tag == parked_request_tag) ||
(opcode == KEEL_OBS_OP_DRILL_DOWN && record.entity_id == entity_or_tag && record.generation == generation)) evidence.entities.push_back(record);
const auto summary = keel_sched_obs_summary(worker, epoch, 0, 0);
evidence.shards.push_back({0, summary.ack_epoch, summary.running_since_mono_ns, summary.last_site_id,
summary.in_systemstack, summary.stale, summary.missed_slots != 0}); evidence.end_mono_ns = monotonic_ns();
const auto size = encode_evidence(evidence, {reinterpret_cast<std::byte*>(out), KEEL_OBS_SNAPSHOT_CAP});
require(size.has_value(), "could not encode fixture snapshot"); *length = static_cast<std::uint32_t>(*size);
return causal || summary.missed_slots ? KEEL_OBS_PARTIAL : KEEL_OBS_OK; }
};
struct Stall { std::binary_semaphore entered{0}; std::binary_semaphore release{0}; };
void stalled_task(void* arg) { keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, 0, 0, 1234, 0, nullptr);
keel_sched_obs_systemstack_call([](void* payload) -> void* { auto& stall = *static_cast<Stall*>(payload); stall.entered.release(); stall.release.acquire(); return nullptr; }, arg); }
Event event(std::uint64_t time, std::uint64_t entity, std::uint64_t request, EventKind kind, std::uint64_t peer, std::uint64_t gen, std::uint64_t interval = 0) {
return {time, entity, request, 1, 4, 0, static_cast<std::uint16_t>(kind), 0, {peer, gen, interval}}; }
class Peer final : public Transport {
public:
explicit Peer(std::filesystem::path audit) : audit_(std::move(audit)) {
evidence.build_id = "4b" + std::string(62, '0');
evidence.start_mono_ns = 100; evidence.end_mono_ns = 10'000; evidence.dropped = 1;
evidence.shards = {{0, 3, 0, 0, false, false}, {1, 2, 88, 1234, true, true}};
for (std::uint32_t i = 0; i < 16; ++i) {
keel_obs_entity_snap_t r{};
r.entity_id = 555 + i; r.since_mono_ns = 120 + i; r.generation = 7; r.last_site_id = 8;
r.entity_kind = KEEL_OBS_ENTITY_TASK; r.wait_kind = KEEL_OBS_WAIT_LOCK;
r.wait_target_id = 987; r.wait_target_gen = 4; r.epoch = 3; r.async_depth = 4;
r.async_sites[0] = 7; r.async_sites[1] = 8; r.async_sites[2] = 9; r.async_sites[3] = 10;
evidence.entities.push_back(r);
}
evidence.events = {
event(104, 101, tag, EventKind::handoff, 102, 4),
event(109, 102, tag, EventKind::scope_child, 103, 3),
event(105, 201, 2, EventKind::lock_acquire, 400, 1, 11),
event(130, 201, 2, EventKind::lock_release, 400, 1, 11),
event(110, 202, tag, EventKind::lock_wait_begin, 400, 1, 12),
event(140, 202, tag, EventKind::lock_wait_end, 400, 1, 12),
event(106, 211, 2, EventKind::lock_acquire, 400, 2, 21),
event(130, 211, 2, EventKind::lock_release, 400, 2, 21),
event(112, 301, tag, EventKind::io_submit, 619, 1),
event(120, 302, tag, EventKind::io_complete, 619, 1),
event(115, 311, tag, EventKind::io_submit, 620, 1),
event(124, 312, tag, EventKind::io_complete, 620, 2),
event(113, 999, 90, static_cast<EventKind>(22), 101, 1)
};
}
Evidence evidence;
std::size_t calls = 0, opens = 0, closes = 0;
std::optional<std::uint64_t> lease_deadline;
bool expire_on_reply = false, raw_stub = false, wrong_request_id = false;
std::uint32_t poll_count = 0, fail_poll_at = 0, corrupt_poll_at = 0;
ParkedSnapshot* parked_snapshot = nullptr;
std::optional<std::size_t> exchange(Bytes request, std::span<std::byte> reply) override {
++calls;
const auto frame = decode_frame(request);
require(frame && frame->flags == 0 && frame->status == Status::ok, "client sent malformed frame");
const auto args = frame->payload; const auto credentials = fixture_credentials();
require(args.size() >= 64 && std::memcmp(args.data(), credentials.build_id.data(), 32) == 0 && std::memcmp(args.data() + 32, credentials.token.data(), 32) == 0, "wrong wire auth");
std::array<std::byte, max_payload> payload{}; std::size_t size = 0; Status status = Status::ok;
auto sample = evidence;
switch (frame->opcode) {
case Opcode::overview:
require(args.size() == 64, "bad overview request size");
 if (parked_snapshot) {
 std::uint32_t length = 0;
 status = static_cast<Status>(ParkedSnapshot::capture(parked_snapshot, KEEL_OBS_OP_OVERVIEW,
 0, 0, reinterpret_cast<const std::uint8_t*>(credentials.build_id.data()),
 reinterpret_cast<std::uint8_t*>(payload.data()), &length));
 size = length; break;
 }
if (raw_stub) { put(std::span(payload), 20, std::uint32_t(1)); size = 24; break; }
sample.events.clear(); size = encode_evidence(sample, payload).value(); break;
case Opcode::open_lease: {
++opens; std::ifstream audit(audit_); std::string line; std::size_t lines = 0;
while (std::getline(audit, line)) {
++lines; const auto record = JsonReader(line).read();
require(record.at("action").text() == "open_lease" && record.at("idempotency_key").text() == "2a" + std::string(30, '0'),
"pre-lease audit was not immutable JSONL");
}
require(lines >= opens, "lease request arrived before its audit record");
require(args.size() == 128 && args[64] == key[0] && le<std::uint64_t>(args, 80) > 0 && le<std::uint32_t>(args, 88) == 10 && le<std::uint32_t>(args, 92) == 2 && args[96] == std::byte{2} && args[112] == std::byte{13}, "OpenLease payload disagrees with stub");
put(std::span(payload), 0, lease_id);
if (!lease_deadline) lease_deadline = monotonic_ns() + le<std::uint64_t>(args, 80);
put(std::span(payload), 8, expire_on_reply ? monotonic_ns() : *lease_deadline);
size = 16; break;
}
case Opcode::drill_down:
require(args.size() == 84 && le<std::uint64_t>(args, 64) == lease_id && le<std::uint64_t>(args, 72) == 555 && le<std::uint32_t>(args, 80) > 0,
"wrong drill-down identity on wire");
if (raw_stub) { status = Status::unavailable; break; }
sample.entities.resize(1); sample.events.clear();
size = encode_evidence(sample, payload).value(); break;
case Opcode::causal_slice:
require(args.size() == 80 && le<std::uint64_t>(args, 64) == lease_id && le<std::uint64_t>(args, 72) == tag, "bad causal request");
if (raw_stub) { status = Status::unavailable; break; }
sample.entities.clear(); size = encode_evidence(sample, payload).value(); break;
case Opcode::poll_ring:
require(raw_stub && args.size() == 80 && le<std::uint64_t>(args, 64) == lease_id && le<std::uint32_t>(args, 72) == 0 && le<std::uint32_t>(args, 76) == 16,
"bad runtime ring poll");
++poll_count; if (poll_count == fail_poll_at) return std::nullopt;
put(std::span(payload), 4, std::uint32_t(3)); size = 8; status = Status::partial;
if (poll_count == 1 || poll_count == corrupt_poll_at) {
put(std::span(payload), 0, std::uint32_t(2));
put(std::span(payload), 8, std::uint64_t(100)); put(std::span(payload), 16, std::uint64_t(202));
put(std::span(payload), 24, tag); put(std::span(payload), 32, std::uint32_t(1));
put(std::span(payload), 72, std::uint64_t(101)); put(std::span(payload), 80, std::uint64_t(203));
put(std::span(payload), 88, tag + 1); put(std::span(payload), 96, std::uint32_t(1));
if (poll_count == corrupt_poll_at) put(std::span(payload), 104, std::uint32_t(1));
size += 2 * 64;
}
break;
case Opcode::close_lease:
++closes; require(args.size() == 72 && le<std::uint64_t>(args, 64) == lease_id,
"bad CloseLease payload");
break;
default: require(false, "unexpected opcode");
}
const auto flags = frame->opcode == Opcode::open_lease ? (opens == 1 ? KEEL_OBS_WIRE_LEASE_FRESH : KEEL_OBS_WIRE_LEASE_REPLAYED) : 0;
return encode_frame({frame->opcode, flags, frame->request_id + wrong_request_id, status,
Bytes(payload).first(size)}, reply);
}
private: std::filesystem::path audit_;
};
void scenario_wire() {
std::array<std::byte, max_frame> storage{};
const std::array payload{std::byte{'a'}, std::byte{'b'}, std::byte{'c'}};
const auto count = encode_frame({Opcode::causal_slice, 0x01020304, 0x1122334455667788,
Status::partial, payload}, storage);
require(count == 35, "incorrect wire header length");
const auto frame = decode_frame(Bytes(storage).first(*count));
std::array<std::byte, 35> golden{};
std::copy(storage.begin(), storage.begin() + *count, golden.begin());
storage[*count - 1] ^= std::byte{1};
const bool corruptAdmitted = decode_frame(Bytes(storage).first(*count)).has_value();
std::vector<std::byte> max(max_payload + 1);
const bool oversized = encode_frame({Opcode::overview, 0, 1, Status::ok, max}, storage).has_value();
const bool maximum = encode_frame({Opcode::overview, 0, 1, Status::ok,
Bytes(max).first(max_payload)}, storage) == max_frame && decode_frame(storage).has_value();
emit("wire", "golden", "{\"count\":" + std::to_string(*count) + ",\"magic\":" + std::to_string(le<std::uint32_t>(golden, 0)) + ",\"version\":" + std::to_string(le<std::uint16_t>(golden, 4)) + ",\"opcode\":" + std::to_string(le<std::uint16_t>(golden, 6)) + ",\"payload_len\":" + std::to_string(le<std::uint32_t>(golden, 8)) + ",\"flags\":" + std::to_string(le<std::uint32_t>(golden, 12)) + ",\"request_id\":" + std::to_string(le<std::uint64_t>(golden, 16)) + ",\"status\":" + std::to_string(le<std::uint32_t>(golden, 24)) +
",\"crc\":" + std::to_string(le<std::uint32_t>(golden, 28)) + ",\"decoded\":" + b(frame && frame->status == Status::partial && frame->payload.size() == 3) + ",\"truncated\":" + b(!decode_frame(Bytes(storage).first(*count - 1)) ) + ",\"trailing\":" + b(!decode_frame(Bytes(storage).first(*count + 1))) + ",\"corrupt\":" + b(!corruptAdmitted) + ",\"oversized\":" + b(!oversized) + ",\"maximum\":" + b(maximum) + "}");
}
void scenario_cursor() {
constexpr unsigned parked_count = 1105;
std::vector<Parked> tasks(parked_count + 1);
std::atomic<unsigned> entered = 0;
auto* scheduler = keel_ws_sched_create(1, parked_count + 2);
require(scheduler != nullptr, "scheduler allocation failed");
auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
for (unsigned i = 0; i < parked_count; ++i) {
tasks[i].site = 10'000 + i; tasks[i].entered = &entered;
require(keel_ws_sched_spawn(scheduler, park_task, &tasks[i]) == KEEL_SPAWN_OK,
"parked task admission failed");
}
const auto sleeping = [&] { keel_ws_worker_stats_t s{}; return keel_ws_sched_worker_stats(scheduler, 0, &s) && s.sleeping; };
wait_for([&] { return entered.load(std::memory_order_acquire) == parked_count && sleeping(); },
"worker did not suspend every task");
emit("cursor", "parked", "{\"entered\":" + std::to_string(entered.load()) + ",\"sleeping\":" + b(sleeping()) + "}");
std::uint32_t switches = 0;
require(keel_ws_sched_spawn(scheduler, yield_task, &switches) == KEEL_SPAWN_OK, "churn admission failed");
wait_for([&] { return keel_ws_sched_stats(scheduler).completed_total == 1 && sleeping(); },
"one million unrelated switches did not finish");
keel_sched_obs_page_t no_page{};
const bool disabledPoll = !keel_sched_obs_poll(worker, &no_page, nullptr, 0);
const auto disabledAck = keel_sched_obs_summary(worker, 0, 1, 2).ack_epoch;
emit("cursor", "churn", "{\"switches\":" + std::to_string(switches) + ",\"completed\":" + std::to_string(keel_ws_sched_stats(scheduler).completed_total) + ",\"sleeping\":" + b(sleeping()) + ",\"disabled_poll\":" + b(disabledPoll) + ",\"disabled_ack\":" + std::to_string(disabledAck) + "}");
const bool q1 = keel_ws_sched_obs_query(scheduler, 1);
Scan snapshot; while (!read_page(worker, 1, snapshot).complete) {} std::map<std::uint32_t, keel_obs_entity_snap_t> by_site;
bool metadata = true, duplicates = false;
for (const auto& r : snapshot.records) {
metadata &= r.entity_id && r.generation == 1 && r.wait_kind == KEEL_OBS_WAIT_LOCK && r.wait_target_id == 987 && r.wait_target_gen == 4 && r.async_depth == 4 && r.async_sites[0] == 100 && r.async_sites[3] == 103;
duplicates |= !by_site.emplace(r.last_site_id, r).second;
}
const bool reuse = keel_ws_sched_obs_query(scheduler, 1);
const bool extra = keel_sched_obs_poll(worker, &no_page, nullptr, 0);
emit("cursor", "epoch1", "{\"accepted\":" + b(q1) + ",\"pages\":" + std::to_string(snapshot.pages) + ",\"records\":" + std::to_string(snapshot.records.size()) + ",\"metadata\":" + b(metadata) + ",\"duplicates\":" + b(duplicates) + ",\"epoch_reuse\":" + b(reuse) + ",\"extra_page\":" + b(extra) + "}");
const bool q2 = keel_ws_sched_obs_query(scheduler, 2);
wait_for([&] { return keel_sched_obs_summary(worker, 2, 0, 0).ack_epoch == 2 && sleeping(); },
"worker did not begin the second scan");
constexpr unsigned replaced = 1000;
keel_waker_wake(tasks[replaced].waker);
wait_for([&] { return keel_ws_sched_stats(scheduler).completed_total == 2; }, "old lifetime still active");
keel_waker_release(tasks[replaced].waker);
tasks.back().site = 30'000; tasks.back().entered = &entered;
require(keel_ws_sched_spawn(scheduler, park_task, &tasks.back()) == KEEL_SPAWN_OK,
"replacement lifetime admission failed");
wait_for([&] { return entered.load(std::memory_order_acquire) == parked_count + 1 && sleeping(); },
"replacement lifetime did not park");
const auto summary2 = keel_sched_obs_summary(worker, 2, 0, 0);
Scan during; while (!read_page(worker, 2, during).complete) {} const auto original = by_site.at(10'000 + replaced);
bool oldExcluded = true;
for (const auto& r : during.records) oldExcluded &= r.entity_id != original.entity_id;
emit("cursor", "epoch2", "{\"accepted\":" + b(q2) + ",\"ack\":" + std::to_string(summary2.ack_epoch) + ",\"completed\":" + std::to_string(keel_ws_sched_stats(scheduler).completed_total) + ",\"records\":" + std::to_string(during.records.size()) + ",\"old_excluded\":" + b(oldExcluded) + "}");
const bool q3 = keel_ws_sched_obs_query(scheduler, 3);
Scan after; while (!read_page(worker, 3, after).complete) {} bool generationMatched = false;
for (const auto& r : after.records) if (r.entity_id == original.entity_id)
generationMatched = r.generation == original.generation + 1 && r.last_site_id == tasks.back().site;
emit("cursor", "epoch3", "{\"accepted\":" + b(q3) + ",\"records\":" + std::to_string(after.records.size()) + ",\"matched\":" + b(generationMatched) + ",\"original_generation\":" + std::to_string(original.generation) + "}");
for (unsigned i = 0; i < tasks.size(); ++i) if (i != replaced) keel_waker_wake(tasks[i].waker);
keel_ws_sched_destroy(scheduler);
for (unsigned i = 0; i < tasks.size(); ++i) if (i != replaced) keel_waker_release(tasks[i].waker);
}
void scenario_stale() {
Stall stall; auto* scheduler = keel_ws_sched_create(1, 1);
require(scheduler != nullptr, "stale-worker scheduler allocation failed");
auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
require(keel_ws_sched_spawn(scheduler, stalled_task, &stall) == KEEL_SPAWN_OK, "stalled task admission failed");
require(stall.entered.try_acquire_for(5s), "worker did not enter native callback");
require(keel_ws_sched_obs_query(scheduler, 1), "stalled query rejected");
const auto before = keel_sched_obs_summary(worker, 1, 100, 99);
const auto after = keel_sched_obs_summary(worker, 1, 100, 100);
emit("stale", "before_release", "{\"before_stale\":" + b(before.stale) + ",\"after_stale\":" + b(after.stale) + ",\"ack\":" + std::to_string(after.ack_epoch) + ",\"systemstack\":" + b(after.in_systemstack) + ",\"last_site\":" + std::to_string(after.last_site_id) + ",\"running\":" + std::to_string(after.running_since_mono_ns) + "}");
keel_sched_obs_page_t page{};
const bool live = keel_sched_obs_poll(worker, &page, nullptr, 0);
emit("stale", "stalled_poll", "{\"published\":" + b(live) + "}");
stall.release.release(); Scan scan;
const auto completed = read_page(worker, 1, scan).complete;
const bool recoveredStale = keel_sched_obs_summary(worker, 1, 100, 100).stale;
emit("stale", "recovered", "{\"complete\":" + b(completed) + ",\"stale\":" + b(recoveredStale) + "}");
keel_ws_sched_destroy(scheduler);
}
#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_CALLOC)
void scenario_missed() {
auto* calibration = keel_ws_sched_create(1, 1);
require(calibration != nullptr, "scheduler calibration setup failed");
record_calloc_size = true;
const auto baseline = keel_ws_sched_spawn(calibration, [](void*) {}, nullptr);
record_calloc_size = false; keel_ws_sched_destroy(calibration);
require(baseline == KEEL_SPAWN_OK && last_calloc_size > 0, "could not identify registry allocation");
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); Client client(peer, fixture_credentials(), audit);
auto* scheduler = keel_ws_sched_create(1, 2);
require(scheduler != nullptr, "scheduler setup failed");
auto* worker = keel_ws_sched_obs_worker(scheduler, 0);
std::atomic<unsigned> entered = 0;
Parked untracked{.site = 123, .entered = &entered}; Parked tracked{.site = 456, .entered = &entered};
fail_calloc_size = last_calloc_size;
const auto admission = keel_ws_sched_spawn(scheduler, park_task, &untracked);
const auto missed = keel_sched_obs_summary(worker, 0, 0, 0).missed_slots;
emit("missed", "remote", "{\"calloc_failed\":" + b(calloc_failed) + ",\"admission\":" + std::to_string(admission) + ",\"missed\":" + std::to_string(missed) + "}");
require(calloc_failed && admission == KEEL_SPAWN_OK && missed == 1,
"registry allocation failure rejected admission or was not counted");
require(keel_ws_sched_spawn(scheduler, park_task, &tracked) == KEEL_SPAWN_OK,
"scheduler did not recover registry allocation for a later admission");
wait_for([&] { keel_ws_worker_stats_t s{}; return entered.load(std::memory_order_acquire) == 2 && keel_ws_sched_worker_stats(scheduler, 0, &s) && s.sleeping; }, "tasks did not park");
ParkedSnapshot snapshot{scheduler}; peer.parked_snapshot = &snapshot;
const auto overview = client.overview(2048);
emit_resp("missed", "overview", overview, "{\"tracked_site\":456}");
keel_waker_wake(untracked.waker); keel_waker_wake(tracked.waker);
keel_ws_sched_destroy(scheduler);
keel_waker_release(untracked.waker); keel_waker_release(tracked.waker);
auto* local = keel_local_sched_create(1); require(local != nullptr, "local scheduler setup failed");
bool ran = false; calloc_failed = false; fail_calloc_size = last_calloc_size;
const auto localAdmission = keel_local_sched_spawn(local, [](void* arg) {
keel_coro_yield(); *static_cast<bool*>(arg) = true;
}, &ran);
const auto localMissed = keel_sched_obs_summary(keel_local_sched_obs_worker(local), 0, 0, 0).missed_slots;
emit("missed", "local", "{\"calloc_failed\":" + b(calloc_failed) + ",\"admission\":" + std::to_string(localAdmission) + ",\"missed\":" + std::to_string(localMissed) + "}");
require(calloc_failed && localAdmission == KEEL_SPAWN_OK && localMissed == 1,
"local scheduler rejected or failed to report the untracked task");
const bool idle = keel_local_sched_wait_idle(local, 0);
emit("missed", "local_resume", "{\"idle\":" + b(idle) + ",\"ran\":" + b(ran) + "}");
require(idle && ran, "untracked local task did not resume after yielding");
keel_local_sched_destroy(local);
}
#endif
void scenario_funnel() {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); Client client(peer, fixture_credentials(), audit);
const auto overview = client.overview(8192);
emit_resp("funnel", "overview", overview);
const auto trimmed = client.overview(1150);
emit_resp("funnel", "trimmed", trimmed);
const auto lease = client.open_lease({10, instructions}, 20'000, key);
emit_resp("funnel", "lease", lease);
const auto repeated = client.open_lease({10, instructions}, 30'000, key);
emit_resp("funnel", "repeated", repeated);
const auto detail = client.drill_down(lease_id, 555, 7, 4096);
emit_resp("funnel", "detail", detail);
const auto mismatch = client.drill_down(lease_id, 555, 6, 4096);
emit_resp("funnel", "mismatch", mismatch);
const auto slice = client.causal_slice(lease_id, tag, 8192);
emit_resp("funnel", "slice", slice);
const auto closed = client.close_lease(lease_id);
emit_resp("funnel", "closed", closed);
emit_resp("funnel", "after_close", client.drill_down(lease_id, 555, 7, 4096));
}
void scenario_budget() {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); Client client(peer, fixture_credentials(), audit);
for (unsigned i = 0; i < 140; ++i)
peer.evidence.events.push_back(event(200 + i, 900 + i, 90, static_cast<EventKind>(10), 0, 0));
const auto denied = client.overview(15);
emit_resp("budget", "denied", denied, "{\"calls\":" + std::to_string(peer.calls) + "}");
const auto lease = client.open_lease({10, instructions}, 20'000, key);
emit_resp("budget", "lease", lease);
constexpr std::size_t budget = 8500;
auto page = client.causal_slice(lease_id, tag, budget);
emit_resp("budget", "page", page, "{\"index\":0}");
const auto first_cursor = page.cursor; const auto calls = peer.calls;
emit_resp("budget", "wrong_tag", client.causal_slice(lease_id, tag + 1, budget, first_cursor));
emit_resp("budget", "wrong_lease", client.causal_slice(lease_id + 1, tag, budget, first_cursor));
emit_resp("budget", "too_small", client.causal_slice(lease_id, tag, 510, first_cursor));
std::size_t total = page.tokens_used;
std::size_t samples = JsonReader(page.json).read().at("data").at("correlated").items().size();
unsigned index = 1; bool endedDenied = false;
while (!page.cursor.empty()) {
page = client.causal_slice(lease_id, tag, budget * 100, page.cursor);
if (page.status == Status::denied) {
endedDenied = true;
emit_resp("budget", "exhausted", page);
break;
}
total += page.tokens_used;
samples += JsonReader(page.json).read().at("data").at("correlated").items().size();
emit_resp("budget", "page", page, "{\"index\":" + std::to_string(index) + "}");
++index;
}
emit("budget", "pagination", "{\"calls_before\":" + std::to_string(calls) + ",\"calls_after\":" + std::to_string(peer.calls) + ",\"ended_denied\":" + b(endedDenied) + ",\"pages\":" + std::to_string(index) + ",\"total\":" + std::to_string(total) + ",\"samples\":" + std::to_string(samples) + "}");
emit_resp("budget", "replay_first", client.causal_slice(lease_id, tag, budget * 100, first_cursor));
emit_resp("budget", "restart", client.causal_slice(lease_id, tag, budget * 100));
}
void scenario_smaller() {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); peer.evidence.shards.clear(); peer.evidence.dropped = 0;
peer.evidence.events = {event(100, 999, tag, static_cast<EventKind>(10), 0, 0)};
for (unsigned i = 0; i < 35; ++i)
peer.evidence.events.push_back(event(101 + i, 900 + i, tag + 1, static_cast<EventKind>(10), 0, 0));
Client client(peer, fixture_credentials(), audit);
require(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "lease setup failed");
constexpr std::size_t budget = 10'000;
const auto first = client.causal_slice(lease_id, tag, budget);
const auto first_json = JsonReader(first.json).read();
const auto& rows = first_json.at("data").at("correlated");
const auto row_size = rows.items().front().source.size();
const auto two_row_cap = first.tokens_used - 30 * (row_size + 1) - 7;
emit_resp("smaller", "first", first, "{\"row_size\":" + std::to_string(row_size) + ",\"two_row_cap\":" + std::to_string(two_row_cap) + "}");
const auto second = client.causal_slice(lease_id, tag, two_row_cap, first.cursor);
emit_resp("smaller", "second", second);
const auto blocked = client.causal_slice(lease_id, tag, two_row_cap - row_size - 1, second.cursor);
emit_resp("smaller", "blocked", blocked);
emit_resp("smaller", "last", client.causal_slice(lease_id, tag, budget, second.cursor),
"{\"cap\":" + std::to_string(budget - first.tokens_used - second.tokens_used) + "}");
}
void scenario_audit() {
TempDirectory temp; Peer peer(temp.path);
Client client(peer, fixture_credentials(), temp.path);
const auto denied = client.open_lease({10, instructions}, 1000, key);
emit_resp("audit", "denied", denied, "{\"opens\":" + std::to_string(peer.opens) + ",\"calls\":" + std::to_string(peer.calls) + "}");
}
void scenario_expiry() {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); Client client(peer, fixture_credentials(), audit);
require(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "lease setup failed");
peer.lease_deadline = monotonic_ns() + 2'000'000'000;
emit_resp("expiry", "replay", client.open_lease({10, instructions}, 20'000, key));
peer.expire_on_reply = true;
const auto expiredReplay = client.open_lease({10, instructions}, 20'000, key);
emit_resp("expiry", "replay_expired", expiredReplay, "{\"closes\":" + std::to_string(peer.closes) + "}");
const auto calls = peer.calls; const auto causal = client.causal_slice(lease_id, tag, 2048);
emit_resp("expiry", "expired_causal", causal, "{\"calls_before\":" + std::to_string(calls) + ",\"calls_after\":" + std::to_string(peer.calls) + "}");
const auto fresh_audit = temp.path / "fresh.jsonl";
Peer fresh_peer(fresh_audit); fresh_peer.expire_on_reply = true;
Client fresh(fresh_peer, fixture_credentials(), fresh_audit);
const auto freshExpired = fresh.open_lease({10, instructions}, 20'000, key);
emit_resp("expiry", "fresh_expired", freshExpired, "{\"closes\":" + std::to_string(fresh_peer.closes) + "}");
}
void scenario_ring_fallback() {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); peer.raw_stub = true; Client client(peer, fixture_credentials(), audit);
emit_resp("ring_fallback", "overview", client.overview(2048));
require(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "stub lease failed");
const auto slice = client.causal_slice(lease_id, tag, 2048);
emit_resp("ring_fallback", "slice", slice, "{\"polls\":" + std::to_string(peer.poll_count) + "}");
peer.wrong_request_id = true;
emit_resp("ring_fallback", "wrong_id_close", client.close_lease(lease_id));
}
void scenario_poll_failure() {
for (const bool malformed : {false, true}) {
TempDirectory temp; const auto audit = temp.path / "audit.jsonl";
Peer peer(audit); peer.raw_stub = true;
if (malformed) peer.corrupt_poll_at = 2; else peer.fail_poll_at = 2;
Client client(peer, fixture_credentials(), audit);
require(client.open_lease({10, instructions}, 20'000, key).status == Status::ok, "stub lease failed");
emit_resp("poll_failure", "slice", client.causal_slice(lease_id, tag, 2048),
"{\"malformed\":" + b(malformed) + ",\"polls\":" + std::to_string(peer.poll_count) + "}");
}
}
#ifndef _WIN32
void scenario_half_open() {
std::filesystem::create_directory("/tmp/keel-obs-py");
TempDirectory temp; const auto socket = std::filesystem::path("/tmp/keel-obs-py") / ("half-" + std::to_string(::getpid()) + ".sock");
std::filesystem::remove(socket);
const auto credentials = fixture_credentials();
constexpr auto probe_window = 500ms;
keel_obs_config_t config{};
std::memcpy(config.auth.build_id, credentials.build_id.data(), credentials.build_id.size());
std::memcpy(config.auth.token, credentials.token.data(), credentials.token.size());
config.worker_count = 1; config.ring_capacity = 16; config.attempts_per_worker = 32;
config.page_units_per_worker = 64; config.probe_units = 8; config.soft_pressure = 2; config.hard_pressure = 4;
config.max_ttl_ns = 15'000'000'000; config.budget_window_ns = 1'000'000; config.cooldown_ns = 1'000'000;
config.probe_window_ns = std::chrono::nanoseconds(probe_window).count();
std::unique_ptr<keel_obs_stub_t, decltype(&keel_obs_destroy)> stub(keel_obs_init(&config), keel_obs_destroy);
require(stub && keel_obs_listen(stub.get(), socket.c_str()) >= 0, "half-open UDS setup failed");
const auto open = keel_obs_health(stub.get(), config.hard_pressure);
wait_for([&] { return keel_obs_health(stub.get(), 0) == KEEL_OBS_HALF_OPEN; }, "breaker did not enter half-open");
emit("half_open", "breaker", "{\"open\":" + b(open == KEEL_OBS_OPEN) + ",\"half_open\":" + b(true) + "}");
std::jthread server([&](std::stop_token stop) {
while (!stop.stop_requested()) if (keel_obs_serve_once(stub.get()) != 0) std::this_thread::sleep_for(1ms);
});
UnixTransport transport(socket.string()); Client client(transport, credentials, temp.path / "audit.jsonl");
const auto lease = client.open_lease({KEEL_OBS_TASK_PARK, instructions}, 10'000, key);
emit_resp("half_open", "lease", lease);
const auto expires_by = Clock::now() + probe_window;
keel_obs_event_rec_t sample{}; sample.site_id = KEEL_OBS_TASK_PARK; sample.generation = 1;
sample.entity_id = 123; sample.request_tag = tag;
const auto emitted = keel_obs_emit(stub.get(), 0, sample);
emit("half_open", "event", "{\"recorded\":" + b(emitted == KEEL_OBS_EMIT_RECORDED) + "}");
require(emitted == KEEL_OBS_EMIT_RECORDED, "probe did not record an event");
emit_resp("half_open", "slice", client.causal_slice(lease.lease_id, tag, 2048));
std::this_thread::sleep_until(expires_by);
emit_resp("half_open", "deadline", client.causal_slice(lease.lease_id, tag + 1, 2048));
server.request_stop(); server.join();
}
void scenario_uds() {
std::filesystem::create_directory("/tmp/keel-obs-py");
auto path = (std::filesystem::path("/tmp/keel-obs-py") / ("uds-" + std::to_string(::getpid()) + ".sock")).string();
std::filesystem::remove(path);
sockaddr_un addr{}; addr.sun_family = AF_UNIX;
require(path.size() < sizeof(addr.sun_path), "test socket path too long");
std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);
const auto listener = ::socket(AF_UNIX, SOCK_STREAM, 0);
require(listener >= 0 && ::bind(listener, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0 && ::listen(listener, 1) == 0, "test UDS bind failed");
std::thread server([&] {
const auto fd = ::accept(listener, nullptr, nullptr); require(fd >= 0, "test UDS accept failed");
std::array<std::byte, header_size> request{};
for (std::size_t pos = 0; pos < request.size();) {
const auto size = ::recv(fd, request.data() + pos, request.size() - pos, 0);
require(size > 0, "test UDS request truncated"); pos += static_cast<std::size_t>(size);
}
auto frame = decode_frame(request); require(frame && frame->opcode == Opcode::get_manifest, "invalid request");
const std::array payload{std::byte{4}, std::byte{6}};
std::array<std::byte, header_size + payload.size()> reply{};
require(encode_frame({frame->opcode, 0, frame->request_id, Status::ok, payload}, reply) == reply.size(),
"peer could not encode reply");
for (const auto& byte : reply) require(::send(fd, &byte, 1, 0) == 1, "reply write failed");
::close(fd);
});
UnixTransport transport(path); std::array<std::byte, header_size> request{};
std::array<std::byte, max_frame> reply{};
require(encode_frame({Opcode::get_manifest, 0, 9, Status::ok, {}}, request) == request.size(),
"test UDS encoding failed");
const auto count = transport.exchange(request, reply);
auto frame = decode_frame(Bytes(reply).first(*count));
emit("uds", "exchange", "{\"count\":" + std::to_string(*count) + ",\"request_id\":" + std::to_string(frame ? frame->request_id : 0) + ",\"last_payload\":" + std::to_string(frame ? std::to_integer<unsigned>(frame->payload.back()) : 0) + "}");
server.join(); ::close(listener);
}
std::string shell_quote(std::string_view value) {
std::string out = "'";
for (char ch : value) { if (ch == '\'') out += "'\\''"; else out += ch; }
return out + "'";
}
struct Process { int status = 1; std::string out, err; };
Process run_cli(const std::filesystem::path& directory, const std::string& executable,
const std::vector<std::string>& arguments) {
static std::atomic<unsigned> counter{0};
const auto id = counter.fetch_add(1);
const auto outPath = directory / ("cli-" + std::to_string(id) + ".out");
const auto errPath = directory / ("cli-" + std::to_string(id) + ".err");
std::string command = shell_quote(executable);
for (const auto& arg : arguments) command += " " + shell_quote(arg);
command += " > " + shell_quote(outPath.string()) + " 2> " + shell_quote(errPath.string());
const int raw = std::system(command.c_str());
Process result;
result.status = raw != -1 && WIFEXITED(raw) ? WEXITSTATUS(raw) : 1;
auto read = [](const std::filesystem::path& path) {
std::ifstream input(path); std::ostringstream text; text << input.rdbuf(); return text.str();
};
result.out = read(outPath); result.err = read(errPath); return result;
}
void scenario_cli(const std::string& compiler) {
TempDirectory directory; std::filesystem::create_directory("/tmp/keel-obs-py");
const auto socket = std::filesystem::path("/tmp/keel-obs-py") / ("cli-" + std::to_string(::getpid()) + ".sock");
std::filesystem::remove(socket);
const auto plan = directory.path / "plan.json";
std::ofstream(plan) << "{\"site_id\":12,\"instructions\":[{\"op\":2,\"dst\":0,\"imm\":1},{\"op\":13,\"src0\":0}]}";
auto* scheduler = keel_ws_sched_create(1, 1); require(scheduler != nullptr, "live CLI scheduler allocation failed");
std::atomic<unsigned> entered = 0; Parked task{.site = 456, .entered = &entered};
require(keel_ws_sched_spawn(scheduler, park_task, &task) == KEEL_SPAWN_OK, "live CLI park admission failed");
wait_for([&] { keel_ws_worker_stats_t s{}; return entered.load(std::memory_order_acquire) == 1 && keel_ws_sched_worker_stats(scheduler, 0, &s) && s.sleeping; }, "live CLI task never parked");
ParkedSnapshot snapshot{scheduler};
keel_obs_config_t config{};
std::memset(config.auth.build_id, 0x44, sizeof(config.auth.build_id));
std::memset(config.auth.token, 0x11, sizeof(config.auth.token));
config.worker_count = 1; config.ring_capacity = 16; config.attempts_per_worker = 32;
config.page_units_per_worker = 2 * (KEEL_OBS_SNAPSHOT_PAGES + KEEL_OBS_PAGE_MAX);
config.probe_units = 8; config.soft_pressure = 2; config.hard_pressure = 4;
config.max_ttl_ns = 15'000'000'000; config.budget_window_ns = 1'000'000; config.cooldown_ns = 10'000'000;
config.probe_window_ns = 1'000'000; config.snapshot = ParkedSnapshot::capture; config.snapshot_ctx = &snapshot;
auto* stub = keel_obs_init(&config);
require(stub && keel_obs_listen(stub, socket.c_str()) >= 0, "live CLI UDS setup failed");
std::jthread server([&](std::stop_token stop) {
while (!stop.stop_requested()) if (keel_obs_serve_once(stub) != 0) std::this_thread::sleep_for(1ms);
});
const auto invoke = [&](std::vector<std::string> args) {
args.insert(args.begin(), "obs");
args.insert(args.end(), {"--json", "--target", socket.string(), "--token", std::string(64, '1')});
const auto reply = run_cli(directory.path, compiler, args);
require(reply.status == 0 && !reply.out.empty(), reply.err.empty() ? "obs CLI returned no JSON" : reply.err.c_str());
return reply.out;
};
const auto overviewText = invoke({"overview"}); const auto overview = JsonReader(overviewText).read();
const auto& candidates = overview.at("data").at("candidates").items();
require(overview.at("status").text() == "ok" && candidates.size() == 1, "missing live entity in overview");
const auto entity = std::string(candidates.front().at("entity_id").source) + ":" + std::string(candidates.front().at("generation").source);
const auto openText = invoke({"probe", "open", "--plan", plan.string(), "--idempotency-key", "live-cli", "--ttl", "10s"});
const auto open = JsonReader(openText).read();
const auto lease = std::string(open.at("data").at("lease_id").source);
const auto drillText = invoke({"drill-down", "--lease", lease, "--entity", entity, "--max-tokens", "2000"});
const auto drill = JsonReader(drillText).read(); const auto& record = drill.at("data").at("entity");
const auto sliceText = invoke({"causal-slice", "--lease", lease, "--request-tag", "120", "--max-tokens", "2000"});
const auto slice = JsonReader(sliceText).read(); const auto& records = slice.at("data").at("entities").items();
const auto closeText = invoke({"probe", "close", "--lease", lease});
emit("cli", "overview", "{\"text\":" + q(overviewText) + "}");
emit("cli", "open", "{\"text\":" + q(openText) + "}");
emit("cli", "drill", "{\"text\":" + q(drillText) + ",\"last_site\":" + std::to_string(record.at("last_site_id").number<unsigned>().value_or(0)) + ",\"async_sites\":" + std::to_string(record.at("async_sites").items().size()) + "}");
emit("cli", "slice", "{\"text\":" + q(sliceText) + ",\"records\":" + std::to_string(records.size()) + "}");
emit("cli", "close", "{\"text\":" + q(closeText) + "}");
server.request_stop(); server.join(); keel_obs_destroy(stub);
keel_waker_wake(task.waker); keel_ws_sched_destroy(scheduler); keel_waker_release(task.waker);
}
#endif
} // namespace
int main(int argc, char** argv) {
if (argc < 2) return 2;
try {
const std::string s = argv[1];
if (s == "wire") scenario_wire();
else if (s == "cursor") scenario_cursor();
else if (s == "stale") scenario_stale();
#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_CALLOC)
else if (s == "missed") scenario_missed();
#endif
else if (s == "funnel") scenario_funnel();
else if (s == "budget") scenario_budget();
else if (s == "smaller") scenario_smaller();
else if (s == "audit") scenario_audit();
else if (s == "expiry") scenario_expiry();
else if (s == "ring_fallback") scenario_ring_fallback();
else if (s == "poll_failure") scenario_poll_failure();
else if (s == "half_open") scenario_half_open();
else if (s == "uds") scenario_uds();
else if (s == "cli") { require(argc == 3, "cli requires compiler path"); scenario_cli(argv[2]); }
else { std::cerr << "unknown scenario: " << s << '\n'; return 2; }
} catch (const std::exception& error) { std::cerr << "FATAL: " << error.what() << '\n'; return 1; }
return 0;
}
'''

def _resolve(candidates):
    for path in candidates:
        if path is not None and path.is_dir():
            return path
    return candidates[0]

def build_directory():
    env = os.environ
    candidates = [
        Path(env["KEEL_BUILD_DIR"]) if env.get("KEEL_BUILD_DIR") else None,
        Path(env["CMAKE_BINARY_DIR"]) if env.get("CMAKE_BINARY_DIR") else None,
        ROOT / "build" / "macos-arm64-release",
        ROOT / "build" / "macos-arm64-debug",
        ROOT / "build",
    ]
    return _resolve(candidates)

def transcript(result):
    return (f"{result.args} exited {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")

def unix_socket_diagnostic():
    return ("required local AF_UNIX socket support is unavailable in this sandbox: socket(AF_UNIX) "
            "bind/connect returns EPERM; run the C++ UDS scenarios on an unsandboxed host")

class ObsClientCursorTests(unittest.TestCase):
    work = probe = build = compiler = None

    @classmethod
    def setUpClass(cls):
        cls.build = build_directory()
        required = [
            ROOT / "include" / "keel" / "obs" / "obs_client.hpp",
            ROOT / "include" / "keel" / "runtime" / "rt_coro.h",
            ROOT / "include" / "keel" / "runtime" / "rt_stackless.h",
            ROOT / "include" / "keel" / "runtime" / "rt_obs_stub.h",
            cls.build / "libkeel_obs.a",
            cls.build / "libkeel_rt.a",
            cls.build / "libkeel_rt_obs_stub.a",
            cls.build / "keelc",
        ]
        missing = [str(path) for path in required if not path.exists()]
        if missing:
            raise AssertionError("missing migration dependencies:\n" + "\n".join(missing))
        cxx = os.environ.get("CXX") or shutil.which("c++") or "/usr/bin/c++"
        if not Path(cxx).exists() and shutil.which(cxx) is None:
            raise AssertionError(f"missing C++ compiler dependency: {cxx}")
        cls.compiler = str(cls.build / "keelc")
        directory = tempfile.TemporaryDirectory(prefix="keel-obs-cursor-")
        cls.addClassCleanup(directory.cleanup)
        cls.work = Path(directory.name).resolve()
        source = cls.work / "obs_probe.cpp"
        source.write_text(PROBE, encoding="utf-8")
        binary = cls.work / "obs_probe"
        command = [cxx, "-std=c++23", "-O2", "-I", str(ROOT / "include")]
        if platform.system() == "Linux":
            command += ["-DKEEL_TEST_WRAP_CALLOC", "-Wl,--wrap=calloc", "-ldl"]
        command += [str(source), str(cls.build / "libkeel_obs.a"), str(cls.build / "libkeel_rt_obs_stub.a"),
                    str(cls.build / "libkeel_rt.a"), "@" + str(cls.build / "keel_backend_libs.rsp"),
                    "-pthread", "-ldl", "-o", str(binary)]
        result = subprocess.run(command, cwd=cls.work, text=True, capture_output=True, timeout=300)
        if result.returncode:
            raise AssertionError("probe compilation failed\n" + transcript(result))
        cls.probe = binary

    def run_scenario(self, scenario):
        environment = dict(os.environ)
        environment["TMPDIR"] = str(self.work)
        command = [str(self.probe), scenario]
        if scenario == "cli":
            command.append(self.compiler)
        result = subprocess.run(command, cwd=self.work, env=environment, text=True,
                                capture_output=True, timeout=180)
        if result.returncode:
            if "UDS setup failed" in result.stderr or "UDS bind failed" in result.stderr:
                raise AssertionError(unix_socket_diagnostic() + "\n" + transcript(result))
            raise AssertionError(transcript(result))
        records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        self.assertTrue(records, transcript(result))
        return records

    def get(self, records, checkpoint):
        matches = [record for record in records if record["checkpoint"] == checkpoint]
        self.assertTrue(matches, f"missing checkpoint {checkpoint}: {records}")
        return matches[0]

    def values(self, records, checkpoint):
        return [record for record in records if record["checkpoint"] == checkpoint]

    def inspect(self, record, cap):
        payload = record["json"]; self.assertTrue(payload, "response did not contain its JSON envelope")
        encoded = len(payload.encode("utf-8"))
        self.assertEqual(record["tokens"], encoded, "token accounting did not match JSON bytes")
        self.assertEqual(record["json_bytes"], encoded)
        self.assertLessEqual(record["tokens"], cap, "serialized response exceeded its token budget")
        document = json.loads(payload)
        self.assertEqual(document["schema_version"], 1)
        self.assertTrue(document["build_id"] and document["status"])
        budget = document["budget"]
        self.assertEqual(budget["tokenizer_id"], "byte_bounded")
        self.assertEqual(budget["bytes_used"], encoded)
        self.assertEqual(budget["tokens_used"], encoded)
        return document

    def test_01_wire(self):
        golden = self.get(self.run_scenario("wire"), "golden")
        self.assertEqual((golden["count"], golden["magic"], golden["version"], golden["opcode"], golden["payload_len"],
                          golden["flags"], golden["request_id"], golden["status"], golden["crc"]),
                         (35, 0x53424F4B, 1, 5, 3, 0x01020304, 0x1122334455667788, 1, 0x1334FE29))
        for name in ("decoded", "truncated", "trailing", "corrupt", "oversized", "maximum"): self.assertTrue(golden[name], name)

    def test_02_cursor(self):
        records = self.run_scenario("cursor"); parked = self.get(records, "parked"); churn = self.get(records, "churn")
        self.assertEqual(parked["entered"], 1105); self.assertTrue(parked["sleeping"])
        self.assertEqual(churn["switches"], 1_000_000); self.assertEqual(churn["completed"], 1); self.assertTrue(churn["sleeping"])
        self.assertTrue(churn["disabled_poll"]); self.assertEqual(churn["disabled_ack"], 0)
        epoch1 = self.get(records, "epoch1"); self.assertTrue(epoch1["accepted"]); self.assertGreaterEqual(epoch1["pages"], 18)
        self.assertEqual(epoch1["records"], 1105); self.assertTrue(epoch1["metadata"]); self.assertFalse(epoch1["duplicates"])
        self.assertFalse(epoch1["epoch_reuse"]); self.assertFalse(epoch1["extra_page"])
        epoch2 = self.get(records, "epoch2"); self.assertTrue(epoch2["accepted"]); self.assertEqual(epoch2["ack"], 2)
        self.assertEqual(epoch2["completed"], 2); self.assertEqual(epoch2["records"], 1104); self.assertTrue(epoch2["old_excluded"])
        epoch3 = self.get(records, "epoch3"); self.assertTrue(epoch3["accepted"]); self.assertEqual(epoch3["records"], 1105)
        self.assertTrue(epoch3["matched"])

    def test_03_stale_worker(self):
        records = self.run_scenario("stale"); before = self.get(records, "before_release")
        self.assertFalse(before["before_stale"]); self.assertTrue(before["after_stale"]); self.assertEqual(before["ack"], 0)
        self.assertTrue(before["systemstack"]); self.assertEqual(before["last_site"], 1234); self.assertGreater(before["running"], 0)
        self.assertFalse(self.get(records, "stalled_poll")["published"]); recovered = self.get(records, "recovered")
        self.assertTrue(recovered["complete"]); self.assertFalse(recovered["stale"])

    def test_04_missed_observation_slot(self):
        records = self.run_scenario("missed"); remote = self.get(records, "remote")
        self.assertTrue(remote["calloc_failed"]); self.assertEqual(remote["admission"], 0); self.assertEqual(remote["missed"], 1)
        overview = self.get(records, "overview"); document = self.inspect(overview, 2048)
        self.assertEqual(overview["status"], "partial"); self.assertEqual(document["coverage"]["missing"], ["scheduler_snapshot"])
        self.assertEqual(len(document["data"]["candidates"]), 1); self.assertEqual(document["data"]["candidates"][0]["last_site_id"], 456)
        local = self.get(records, "local"); self.assertTrue(local["calloc_failed"]); self.assertEqual(local["admission"], 0); self.assertEqual(local["missed"], 1); self.assertTrue(self.get(records, "local_resume")["idle"])
        resumed = self.get(records, "local_resume"); self.assertTrue(resumed["ran"])

    def test_05_funnel(self):
        records = self.run_scenario("funnel")
        overview = self.get(records, "overview"); document = self.inspect(overview, 8192)
        shards = document["coverage"]["shard_epochs"]
        self.assertEqual(overview["status"], "partial"); self.assertEqual(len(shards), 2)
        self.assertEqual(shards[0]["status"], "ok"); self.assertEqual(shards[1]["status"], "stale")
        self.assertEqual(shards[1]["running_since"], 88); self.assertEqual(shards[1]["last_site"], 1234); self.assertTrue(shards[1]["in_systemstack"])
        self.assertEqual(document["data"]["anomaly_distribution"][0]["count"], 16); self.assertEqual(len(document["data"]["candidates"]), 16)
        trimmed = self.get(records, "trimmed"); compact = self.inspect(trimmed, 1150)
        self.assertEqual(trimmed["status"], "partial"); self.assertLess(len(compact["data"]["candidates"]), 16)
        self.assertTrue(compact["coverage"]["missing"]); self.assertEqual(len(compact["data"]["anomaly_distribution"]), 1)
        lease = self.get(records, "lease"); self.assertEqual(lease["status"], "ok"); self.assertEqual(lease["lease_id"], 37)
        repeated = self.get(records, "repeated"); self.assertEqual(repeated["lease_id"], 37)
        self.assertLessEqual(self.inspect(repeated, 2048)["guardrails"]["ttl_remaining_ms"], 20_000)
        detail = self.inspect(self.get(records, "detail"), 4096)["data"]["entity"]
        self.assertEqual(detail["entity_id"], 555); self.assertEqual(detail["generation"], 7); self.assertEqual(len(detail["async_sites"]), 4)
        mismatch = self.get(records, "mismatch"); self.assertEqual(mismatch["status"], "unavailable")
        self.assertIn("entity_generation", mismatch["json"]); self.assertNotIn("async_sites", mismatch["json"])
        data = self.inspect(self.get(records, "slice"), 8192)["data"]; self.assertTrue(data["history_gap"])
        self.assertEqual([edge["kind"] for edge in data["causal_edges"]],
                         ["task_handoff", "task_scope", "io_token_match", "lock_overlap"])
        ids = [sample["entity_id"] for sample in data["correlated"]]
        self.assertIn(999, ids); self.assertIn(312, ids)
        for excluded in (101, 201, 302): self.assertNotIn(excluded, ids)
        self.assertEqual(self.get(records, "closed")["status"], "ok")
        self.assertEqual(self.get(records, "after_close")["status"], "expired")

    def test_06_budget(self):
        records = self.run_scenario("budget"); denied = self.get(records, "denied")
        self.assertEqual(denied["status"], "denied"); self.assertEqual(denied["json"], ""); self.assertEqual(denied["calls"], 0)
        self.assertEqual(self.get(records, "lease")["status"], "ok")
        pages = self.values(records, "page"); first = pages[0]; document = self.inspect(first, 8500)
        self.assertEqual(len(document["data"]["causal_edges"]), 4); self.assertTrue(first["cursor"])
        for name in ("wrong_tag", "wrong_lease", "too_small"):
            self.assertEqual(self.get(records, name)["status"], "denied")
        self.assertEqual(self.get(records, "too_small")["json"], "")
        total, samples, count = first["tokens"], len(document["data"]["correlated"]), 1
        for page in pages[1:]:
            document = self.inspect(page, 8500 - total)
            self.assertEqual(document["coverage"]["window"]["start_mono_ns"], 100)
            self.assertEqual(document["coverage"]["window"]["end_mono_ns"], 10_000)
            total += page["tokens"]; samples += len(document["data"]["correlated"]); count += 1
            self.assertLess(count, 8)
        exhausted = self.get(records, "exhausted"); self.assertEqual(exhausted["status"], "denied"); self.assertEqual(exhausted["json"], "")
        pagination = self.get(records, "pagination"); self.assertTrue(pagination["ended_denied"])
        self.assertGreaterEqual(pagination["pages"], 2); self.assertLessEqual(pagination["total"], 8500)
        self.assertLess(pagination["samples"], 140)
        self.assertEqual(pagination["calls_before"], pagination["calls_after"]); self.assertEqual(pagination["total"], total)
        self.assertEqual(self.get(records, "replay_first")["status"], "denied")
        self.assertEqual(self.get(records, "restart")["status"], "denied")

    def test_07_smaller_continuation_cap(self):
        records = self.run_scenario("smaller"); first = self.get(records, "first")
        self.assertEqual(len(self.inspect(first, 10_000)["data"]["correlated"]), 32); self.assertTrue(first["cursor"])
        second = self.get(records, "second"); resumed = self.inspect(second, first["two_row_cap"])["data"]["correlated"]
        self.assertEqual(len(resumed), 1); self.assertEqual(resumed[0]["entity_id"], 932); self.assertTrue(second["cursor"])
        blocked = self.get(records, "blocked"); self.assertEqual(blocked["status"], "denied"); self.assertEqual(blocked["json"], "")
        last = self.get(records, "last"); remaining = self.inspect(last, last["cap"])["data"]["correlated"]
        self.assertEqual(last["cursor"], ""); self.assertEqual([row["entity_id"] for row in remaining], [933, 934])

    def test_08_audit_denial(self):
        denied = self.get(self.run_scenario("audit"), "denied"); self.assertEqual(denied["status"], "denied"); self.assertEqual(denied["opens"], 0); self.assertEqual(denied["calls"], 0)
        self.assertIn("audit_log", denied["json"])

    def test_09_expired_lease_reply(self):
        records = self.run_scenario("expiry"); replay = self.get(records, "replay")
        self.assertEqual(replay["status"], "ok"); self.assertLessEqual(self.inspect(replay, 2048)["guardrails"]["ttl_remaining_ms"], 2000)
        expired = self.get(records, "replay_expired"); self.assertEqual(expired["status"], "expired"); self.assertEqual(expired["closes"], 0)
        causal = self.get(records, "expired_causal"); self.assertEqual(causal["status"], "expired"); self.assertEqual(causal["calls_before"], causal["calls_after"])
        fresh = self.get(records, "fresh_expired"); self.assertEqual(fresh["status"], "expired"); self.assertEqual(fresh["closes"], 1)

    def test_10_stub_ring_fallback(self):
        records = self.run_scenario("ring_fallback"); overview = self.get(records, "overview")
        self.assertEqual(overview["status"], "partial"); self.assertEqual(self.inspect(overview, 2048)["data"]["worker_count"], 1)
        slice_record = self.get(records, "slice"); document = self.inspect(slice_record, 2048)
        self.assertEqual(slice_record["status"], "partial"); self.assertEqual(slice_record["polls"], 2)
        self.assertTrue(document["data"]["history_gap"]); self.assertEqual(document["coverage"]["dropped"], 3)
        self.assertEqual(self.get(records, "wrong_id_close")["status"], "unavailable")

    def test_11_stub_ring_poll_failure(self):
        records = self.run_scenario("poll_failure"); modes = self.values(records, "slice")
        self.assertEqual({record["malformed"] for record in modes}, {False, True})
        for record in modes:
            document = self.inspect(record, 2048); coverage = document["coverage"]; samples = document["data"]["correlated"]
            self.assertEqual(record["status"], "partial"); self.assertEqual(record["polls"], 2)
            self.assertEqual(coverage["missing"][0], "event_history"); self.assertEqual(coverage["dropped"], 3)
            self.assertEqual(coverage["window"]["start_mono_ns"], 100); self.assertEqual(coverage["window"]["end_mono_ns"], 101)
            self.assertEqual(len(samples), 1); self.assertEqual(samples[0]["entity_id"], 203)

    def test_12_half_open_lease(self):
        records = self.run_scenario("half_open"); breaker = self.get(records, "breaker")
        self.assertTrue(breaker["open"]); self.assertTrue(breaker["half_open"]); lease = self.get(records, "lease")
        self.assertEqual(lease["status"], "ok"); ttl = self.inspect(lease, 2048)["guardrails"]["ttl_remaining_ms"]
        self.assertGreater(ttl, 0); self.assertLessEqual(ttl, 500); self.assertTrue(self.get(records, "event")["recorded"])
        slice_record = self.get(records, "slice"); self.assertEqual(slice_record["status"], "partial"); self.assertGreater(self.inspect(slice_record, 2048)["coverage"]["window"]["start_mono_ns"], 0)
        self.assertEqual(self.get(records, "deadline")["status"], "expired")

    def test_13_uds(self):
        exchange = self.get(self.run_scenario("uds"), "exchange")
        self.assertEqual(exchange["count"], 34); self.assertEqual(exchange["request_id"], 9); self.assertEqual(exchange["last_payload"], 6)

    def test_14_cli(self):
        records = self.run_scenario("cli"); overview = json.loads(self.get(records, "overview")["text"])
        self.assertEqual(overview["status"], "ok"); self.assertEqual(len(overview["data"]["candidates"]), 1)
        lease = json.loads(self.get(records, "open")["text"])["data"]["lease_id"]; self.assertTrue(lease)
        drill = self.get(records, "drill"); self.assertEqual(drill["last_site"], 456); self.assertEqual(drill["async_sites"], 4)
        slice_record = self.get(records, "slice"); document = json.loads(slice_record["text"]); records_out = document["data"]["entities"]
        self.assertEqual(len(records_out), 1); self.assertEqual(records_out[0]["entity_id"], json.loads(drill["text"])["data"]["entity"]["entity_id"])
        self.assertEqual(json.loads(self.get(records, "close")["text"])["status"], "ok")

if __name__ == "__main__":
    unittest.main()
