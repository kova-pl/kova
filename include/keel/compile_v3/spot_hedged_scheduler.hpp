#pragma once

#include "keel/compile_v3/remote_kbir_rpc.hpp"

#include <poll.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <memory>
#include <mutex>
#include <span>
#include <thread>
#include <utility>
#include <vector>

namespace keel::compile_v3 {

struct SpotWorkerEndpoint {
    uint32_t worker_id = 0;
    uint16_t port = 0;
    bool draining = false;
    uint32_t inflight = 0;
};

struct ScheduledCguTask {
    uint32_t cgu_id = 0;
    uint64_t affinity_key = 0;
    bool on_critical_path = false;
    std::vector<uint8_t> kbir_payload;
};

struct HedgedBatchStats {
    uint32_t total_tasks = 0;
    uint32_t hedged_requests_sent = 0;
    uint32_t hedge_wins = 0;
    uint32_t spot_failovers = 0;
    uint32_t failed_tasks = 0;
    uint64_t p50_latency_us = 0;
    uint64_t p90_latency_us = 0;

    [[nodiscard]] double hedge_ratio() const noexcept {
        return total_tasks == 0 ? 0.0
                                : static_cast<double>(hedged_requests_sent) /
                                      static_cast<double>(total_tasks);
    }
};

[[nodiscard]] inline uint64_t splitmix64_hash(uint64_t x) noexcept {
    x += 0x9E3779B97F4A7C15ULL;
    x = (x ^ (x >> 30U)) * 0xBF58476D1CE4E5B9ULL;
    x = (x ^ (x >> 27U)) * 0x94D049BB133111EBULL;
    return x ^ (x >> 31U);
}

class BoundedLoadConsistentHashRing {
public:
    static constexpr uint32_t kVirtualNodesPerWorker = 64;

    explicit BoundedLoadConsistentHashRing(std::vector<SpotWorkerEndpoint> endpoints,
                                           double load_factor = 1.25)
        : workers_(std::move(endpoints)), load_factor_(load_factor) {
        rebuild_ring_locked();
    }

    void mark_spot_draining(size_t worker_idx) {
        std::lock_guard<std::mutex> lk(mu_);
        if (worker_idx < workers_.size()) {
            workers_[worker_idx].draining = true;
        }
    }

    [[nodiscard]] bool is_draining(size_t worker_idx) const {
        std::lock_guard<std::mutex> lk(mu_);
        return worker_idx >= workers_.size() || workers_[worker_idx].draining;
    }

    [[nodiscard]] std::pair<size_t, size_t> acquire_primary_and_secondary(uint64_t key) {
        std::lock_guard<std::mutex> lk(mu_);
        const size_t n = workers_.size();
        if (n == 0) return {0, 0};

        uint32_t total_inflight = 0;
        uint32_t healthy_count = 0;
        for (const auto& w : workers_) {
            if (!w.draining) {
                total_inflight += w.inflight;
                ++healthy_count;
            }
        }
        if (healthy_count == 0) return {0, 0};

        const uint32_t cap = static_cast<uint32_t>(std::max(
            1.0, std::ceil(static_cast<double>(total_inflight + 1U) * load_factor_ /
                           static_cast<double>(healthy_count))));

        const uint64_t h = splitmix64_hash(key);
        auto it = std::lower_bound(
            ring_.begin(), ring_.end(), h,
            [](const RingEntry& e, uint64_t val) { return e.token < val; });
        size_t pos = (it == ring_.end()) ? 0 : static_cast<size_t>(it - ring_.begin());

        size_t primary = n;
        for (size_t step = 0; step < ring_.size(); ++step) {
            const size_t idx = ring_[(pos + step) % ring_.size()].worker_idx;
            if (!workers_[idx].draining && workers_[idx].inflight < cap) {
                primary = idx;
                break;
            }
        }
        if (primary == n) {
            for (size_t step = 0; step < ring_.size(); ++step) {
                const size_t idx = ring_[(pos + step) % ring_.size()].worker_idx;
                if (!workers_[idx].draining) {
                    primary = idx;
                    break;
                }
            }
        }

        size_t secondary = primary;
        for (size_t step = 1; step < ring_.size(); ++step) {
            const size_t idx = ring_[(pos + step) % ring_.size()].worker_idx;
            if (idx != primary && !workers_[idx].draining) {
                secondary = idx;
                break;
            }
        }
        workers_[primary].inflight += 1;
        return {primary, secondary};
    }

    void release_inflight(size_t worker_idx) {
        std::lock_guard<std::mutex> lk(mu_);
        if (worker_idx < workers_.size() && workers_[worker_idx].inflight > 0) {
            workers_[worker_idx].inflight -= 1;
        }
    }

    [[nodiscard]] SpotWorkerEndpoint worker_info(size_t idx) const {
        std::lock_guard<std::mutex> lk(mu_);
        return workers_.at(idx);
    }

    [[nodiscard]] size_t size() const {
        std::lock_guard<std::mutex> lk(mu_);
        return workers_.size();
    }

private:
    struct RingEntry {
        uint64_t token = 0;
        size_t worker_idx = 0;
    };

    void rebuild_ring_locked() {
        ring_.clear();
        ring_.reserve(workers_.size() * kVirtualNodesPerWorker);
        for (size_t i = 0; i < workers_.size(); ++i) {
            for (uint32_t v = 0; v < kVirtualNodesPerWorker; ++v) {
                const uint64_t seed =
                    (static_cast<uint64_t>(workers_[i].worker_id) << 32U) | static_cast<uint64_t>(v);
                ring_.push_back(RingEntry{splitmix64_hash(seed), i});
            }
        }
        std::sort(ring_.begin(), ring_.end(),
                  [](const RingEntry& a, const RingEntry& b) { return a.token < b.token; });
    }

    mutable std::mutex mu_;
    std::vector<SpotWorkerEndpoint> workers_;
    double load_factor_ = 1.25;
    std::vector<RingEntry> ring_;
};

class SlidingWindowLatencyTracker {
public:
    explicit SlidingWindowLatencyTracker(size_t window_size = 64, uint64_t seed_us = 450)
        : cap_(window_size), samples_(8, seed_us) {}

    void record_us(uint64_t dur_us) {
        std::lock_guard<std::mutex> lk(mu_);
        if (samples_.size() < cap_) {
            samples_.push_back(dur_us);
        } else {
            samples_[cursor_ % cap_] = dur_us;
            ++cursor_;
        }
    }

    [[nodiscard]] std::pair<uint64_t, uint64_t> p50_and_p90_us() const {
        std::lock_guard<std::mutex> lk(mu_);
        if (samples_.empty()) return {500, 1500};
        std::vector<uint64_t> tmp = samples_;
        std::sort(tmp.begin(), tmp.end());
        const size_t i50 = (tmp.size() - 1) * 50 / 100;
        const size_t i90 = (tmp.size() - 1) * 90 / 100;
        return {tmp[i50], tmp[i90]};
    }

private:
    mutable std::mutex mu_;
    size_t cap_ = 64;
    size_t cursor_ = 0;
    std::vector<uint64_t> samples_;
};

class SpotHedgedSpeculativeScheduler {
public:
    SpotHedgedSpeculativeScheduler(std::vector<SpotWorkerEndpoint> endpoints,
                                   double max_hedge_ratio = 0.10,
                                   uint64_t min_hedge_trigger_us = 1500)
        : ring_(std::move(endpoints), 1.25),
          max_hedge_ratio_(max_hedge_ratio),
          min_hedge_trigger_us_(min_hedge_trigger_us) {}

    BoundedLoadConsistentHashRing& ring() noexcept { return ring_; }

    [[nodiscard]] HedgedBatchStats execute_batch(
        std::span<const ScheduledCguTask> tasks,
        std::vector<std::vector<uint8_t>>& out_codes) {
        out_codes.assign(tasks.size(), {});
        HedgedBatchStats stats{};
        stats.total_tasks = static_cast<uint32_t>(tasks.size());
        const uint32_t max_hedges = static_cast<uint32_t>(
            std::floor(static_cast<double>(tasks.size()) * max_hedge_ratio_));

        std::atomic<uint32_t> hedges_used{0};
        std::atomic<uint32_t> hedge_wins{0};
        std::atomic<uint32_t> spot_failovers{0};
        std::atomic<uint32_t> failed_tasks{0};

        const size_t concurrency = std::min<size_t>(8, std::max<size_t>(1, tasks.size()));
        std::atomic<size_t> next_idx{0};
        std::vector<std::thread> pool;
        pool.reserve(concurrency);

        for (size_t t = 0; t < concurrency; ++t) {
            pool.emplace_back([&]() {
                while (true) {
                    const size_t i = next_idx.fetch_add(1);
                    if (i >= tasks.size()) break;
                    const auto& task = tasks[i];
                    std::vector<uint8_t> code;
                    if (!execute_one(task, max_hedges, hedges_used, hedge_wins, spot_failovers, code)) {
                        failed_tasks.fetch_add(1);
                    } else {
                        out_codes[i] = std::move(code);
                    }
                }
            });
        }
        for (auto& th : pool) th.join();

        stats.hedged_requests_sent = hedges_used.load();
        stats.hedge_wins = hedge_wins.load();
        stats.spot_failovers = spot_failovers.load();
        stats.failed_tasks = failed_tasks.load();
        auto [p50, p90] = latency_.p50_and_p90_us();
        stats.p50_latency_us = p50;
        stats.p90_latency_us = p90;
        return stats;
    }

private:
    static int open_and_send(uint16_t port, uint32_t cgu_id, std::span<const uint8_t> kbir) {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) return -1;
        enable_tcp_nodelay(fd);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd);
            return -1;
        }
        KbirRpcRequestHeader req{};
        req.cgu_id = cgu_id;
        req.payload_bytes = static_cast<uint32_t>(kbir.size());
        req.fnv1a_checksum = fnv1a_64(kbir);
        if (!socket_send_all(fd, &req, sizeof(req)) ||
            (!kbir.empty() && !socket_send_all(fd, kbir.data(), kbir.size()))) {
            ::close(fd);
            return -1;
        }
        return fd;
    }

    static bool recv_validated_code(int fd, std::vector<uint8_t>& out_code, bool& out_spot_evicted) {
        out_spot_evicted = false;
        KbirRpcResponseHeader hdr{};
        if (!socket_recv_all(fd, &hdr, sizeof(hdr))) {
            out_spot_evicted = true;
            return false;
        }
        if (hdr.magic != kKbirRpcMagic) return false;
        if (hdr.status == 0xDEAD5007U) {  // Spot eviction notice frame
            out_spot_evicted = true;
            return false;
        }
        if (static_cast<RpcStatus>(hdr.status) != RpcStatus::Ok) return false;
        out_code.resize(hdr.code_bytes);
        if (hdr.code_bytes > 0 && !socket_recv_all(fd, out_code.data(), out_code.size())) {
            out_spot_evicted = true;
            return false;
        }
        return fnv1a_64(out_code) == hdr.code_checksum;
    }

    bool execute_one(const ScheduledCguTask& task,
                     uint32_t max_hedges,
                     std::atomic<uint32_t>& hedges_used,
                     std::atomic<uint32_t>& hedge_wins,
                     std::atomic<uint32_t>& spot_failovers,
                     std::vector<uint8_t>& out_code) {
        const auto t0 = std::chrono::steady_clock::now();
        auto [primary_idx, secondary_idx] = ring_.acquire_primary_and_secondary(task.affinity_key);
        const auto primary_ep = ring_.worker_info(primary_idx);

        int fd1 = open_and_send(primary_ep.port, task.cgu_id, task.kbir_payload);
        if (fd1 < 0) {
            ring_.release_inflight(primary_idx);
            ring_.mark_spot_draining(primary_idx);
            spot_failovers.fetch_add(1);
            return failover_on_secondary(task, secondary_idx, t0, out_code);
        }

        const auto [p50_us, p90_us] = latency_.p50_and_p90_us();
        (void)p50_us;
        const int hedge_wait_ms = static_cast<int>(
            std::max<uint64_t>(1, (std::max(min_hedge_trigger_us_, p90_us) + 999) / 1000));

        pollfd p1{};
        p1.fd = fd1;
        p1.events = POLLIN | POLLHUP | POLLERR;

        const int wait_ms = task.on_critical_path ? hedge_wait_ms : 250;
        const int pr = ::poll(&p1, 1, wait_ms);

        if (pr > 0) {
            bool evicted = false;
            if (recv_validated_code(fd1, out_code, evicted)) {
                ::close(fd1);
                ring_.release_inflight(primary_idx);
                record_done(t0);
                return true;
            }
            ::close(fd1);
            ring_.release_inflight(primary_idx);
            if (evicted) {
                ring_.mark_spot_draining(primary_idx);
                spot_failovers.fetch_add(1);
                return failover_on_secondary(task, secondary_idx, t0, out_code);
            }
            return false;
        }

        // Primary timed out at P90 threshold on critical path -> check strict 10% hedge budget
        bool can_hedge = false;
        if (task.on_critical_path && secondary_idx != primary_idx) {
            uint32_t cur = hedges_used.load();
            while (cur < max_hedges) {
                if (hedges_used.compare_exchange_weak(cur, cur + 1)) {
                    can_hedge = true;
                    break;
                }
            }
        }

        if (!can_hedge) {
            bool evicted = false;
            const bool ok = recv_validated_code(fd1, out_code, evicted);
            ::close(fd1);
            ring_.release_inflight(primary_idx);
            if (ok) {
                record_done(t0);
                return true;
            }
            if (evicted) {
                ring_.mark_spot_draining(primary_idx);
                spot_failovers.fetch_add(1);
                return failover_on_secondary(task, secondary_idx, t0, out_code);
            }
            return false;
        }

        // Launch speculative hedged request on secondary replica and race both sockets!
        const auto sec_ep = ring_.worker_info(secondary_idx);
        int fd2 = open_and_send(sec_ep.port, task.cgu_id, task.kbir_payload);
        if (fd2 < 0) {
            bool evicted = false;
            const bool ok = recv_validated_code(fd1, out_code, evicted);
            ::close(fd1);
            ring_.release_inflight(primary_idx);
            if (ok) record_done(t0);
            return ok;
        }

        pollfd pfds[2]{};
        pfds[0] = {fd1, POLLIN | POLLHUP | POLLERR, 0};
        pfds[1] = {fd2, POLLIN | POLLHUP | POLLERR, 0};

        bool won = false;
        for (int attempt = 0; attempt < 2 && !won; ++attempt) {
            if (::poll(pfds, 2, 500) <= 0) break;
            if (pfds[1].revents != 0 && pfds[1].fd >= 0) {
                bool ev2 = false;
                if (recv_validated_code(fd2, out_code, ev2)) {
                    hedge_wins.fetch_add(1);
                    won = true;
                    break;
                }
                ::close(fd2);
                pfds[1].fd = -1;
            }
            if (pfds[0].revents != 0 && pfds[0].fd >= 0) {
                bool ev1 = false;
                if (recv_validated_code(fd1, out_code, ev1)) {
                    won = true;
                    break;
                }
                if (ev1) ring_.mark_spot_draining(primary_idx);
                ::close(fd1);
                pfds[0].fd = -1;
            }
        }

        if (pfds[0].fd >= 0) ::close(pfds[0].fd);
        if (pfds[1].fd >= 0) ::close(pfds[1].fd);
        ring_.release_inflight(primary_idx);
        if (won) record_done(t0);
        return won;
    }

    bool failover_on_secondary(const ScheduledCguTask& task,
                               size_t secondary_idx,
                               std::chrono::steady_clock::time_point t0,
                               std::vector<uint8_t>& out_code) {
        for (size_t off = 0; off < ring_.size(); ++off) {
            const size_t idx = (secondary_idx + off) % ring_.size();
            if (ring_.is_draining(idx)) continue;
            const auto ep = ring_.worker_info(idx);
            int fd = open_and_send(ep.port, task.cgu_id, task.kbir_payload);
            if (fd < 0) {
                ring_.mark_spot_draining(idx);
                continue;
            }
            bool evicted = false;
            const bool ok = recv_validated_code(fd, out_code, evicted);
            ::close(fd);
            if (ok) {
                record_done(t0);
                return true;
            }
            if (evicted) ring_.mark_spot_draining(idx);
        }
        return false;
    }

    void record_done(std::chrono::steady_clock::time_point t0) {
        const auto t1 = std::chrono::steady_clock::now();
        const uint64_t us = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::microseconds>(t1 - t0).count());
        latency_.record_us(us);
    }

    BoundedLoadConsistentHashRing ring_;
    SlidingWindowLatencyTracker latency_;
    double max_hedge_ratio_ = 0.10;
    uint64_t min_hedge_trigger_us_ = 1500;
};

}  // namespace keel::compile_v3
