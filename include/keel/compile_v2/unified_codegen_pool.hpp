#pragma once
// Kovar Compiler Optimization Phase 2 (C2-03 / KOV-735):
// Unified Cross-Package DAG & Intra-Package CGU Token Pool + Persistent Worker Contexts,
// eliminating K x P nested std::thread oversubscription and repeated TargetMachine construction.

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <exception>
#include <functional>
#include <future>
#include <mutex>
#include <thread>
#include <vector>

namespace keel::compile_v2 {

enum class TaskLane : uint8_t {
    CriticalOutlineOrDag = 0,  // Unblocks downstream packages; scheduled first
    LeafCguCodegen = 1,        // Intra-package CGU codegen shards
};

template <typename WorkerContext>
class UnifiedCodegenPool {
public:
    using ContextFactory = std::function<WorkerContext(uint32_t worker_id)>;
    using TaskFn = std::function<void(WorkerContext&)>;

    UnifiedCodegenPool(uint32_t token_budget, ContextFactory factory)
        : budget_(std::max(1U, token_budget)), factory_(std::move(factory)) {
        workers_.reserve(budget_);
        for (uint32_t wid = 0; wid < budget_; ++wid) {
            workers_.emplace_back([this, wid] { worker_loop(wid); });
        }
    }

    ~UnifiedCodegenPool() {
        shutdown();
    }

    UnifiedCodegenPool(const UnifiedCodegenPool&) = delete;
    UnifiedCodegenPool& operator=(const UnifiedCodegenPool&) = delete;

    std::future<void> submit(TaskLane lane, TaskFn fn) {
        auto task_promise = std::make_shared<std::promise<void>>();
        auto fut = task_promise->get_future();
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (stopping_ || canceled_.load(std::memory_order_acquire)) {
                task_promise->set_value();
                return fut;
            }
            auto wrapped = [this, fn = std::move(fn), task_promise](WorkerContext& ctx) mutable {
                if (canceled_.load(std::memory_order_acquire)) {
                    task_promise->set_value();
                    return;
                }
                try {
                    fn(ctx);
                    task_promise->set_value();
                } catch (...) {
                    task_promise->set_exception(std::current_exception());
                }
            };
            if (lane == TaskLane::CriticalOutlineOrDag) {
                high_q_.push_back(std::move(wrapped));
            } else {
                low_q_.push_back(std::move(wrapped));
            }
        }
        cv_.notify_one();
        return fut;
    }

    void request_cancel() noexcept {
        canceled_.store(true, std::memory_order_release);
        std::deque<std::function<void(WorkerContext&)>> drained_hi;
        std::deque<std::function<void(WorkerContext&)>> drained_lo;
        {
            std::lock_guard<std::mutex> lk(mu_);
            drained_hi.swap(high_q_);
            drained_lo.swap(low_q_);
        }
        // Fulfill drained promises cleanly without running cancelled codegen
        WorkerContext* dummy = nullptr;
        for (auto& t : drained_hi) {
            if (dummy) t(*dummy);
            else t(*reinterpret_cast<WorkerContext*>(&dummy));
        }
        for (auto& t : drained_lo) {
            if (dummy) t(*dummy);
            else t(*reinterpret_cast<WorkerContext*>(&dummy));
        }
        cv_.notify_all();
    }

    void reset_cancel() noexcept {
        canceled_.store(false, std::memory_order_release);
    }

    void shutdown() noexcept {
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (stopping_) return;
            stopping_ = true;
        }
        cv_.notify_all();
        for (auto& w : workers_) {
            if (w.joinable()) w.join();
        }
    }

    [[nodiscard]] uint32_t token_budget() const noexcept { return budget_; }
    [[nodiscard]] uint32_t peak_active_contexts() const noexcept {
        return peak_active_.load(std::memory_order_relaxed);
    }
    [[nodiscard]] uint32_t context_init_count() const noexcept {
        return init_count_.load(std::memory_order_relaxed);
    }
    [[nodiscard]] uint64_t completed_tasks() const noexcept {
        return completed_.load(std::memory_order_relaxed);
    }

private:
    void worker_loop(uint32_t wid) {
        WorkerContext ctx = factory_(wid);
        init_count_.fetch_add(1, std::memory_order_relaxed);
        for (;;) {
            std::function<void(WorkerContext&)> job;
            {
                std::unique_lock<std::mutex> lk(mu_);
                cv_.wait(lk, [this] { return stopping_ || !high_q_.empty() || !low_q_.empty(); });
                if (!high_q_.empty()) {
                    job = std::move(high_q_.front());
                    high_q_.pop_front();
                } else if (!low_q_.empty()) {
                    job = std::move(low_q_.front());
                    low_q_.pop_front();
                } else if (stopping_) {
                    return;
                }
            }
            const uint32_t cur = active_.fetch_add(1, std::memory_order_acq_rel) + 1;
            uint32_t prev_peak = peak_active_.load(std::memory_order_relaxed);
            while (cur > prev_peak &&
                   !peak_active_.compare_exchange_weak(prev_peak, cur, std::memory_order_relaxed)) {
            }
            job(ctx);
            active_.fetch_sub(1, std::memory_order_acq_rel);
            completed_.fetch_add(1, std::memory_order_relaxed);
        }
    }

    uint32_t budget_;
    ContextFactory factory_;
    std::mutex mu_;
    std::condition_variable cv_;
    std::deque<std::function<void(WorkerContext&)>> high_q_;
    std::deque<std::function<void(WorkerContext&)>> low_q_;
    std::vector<std::thread> workers_;
    bool stopping_ = false;
    std::atomic<bool> canceled_{false};
    std::atomic<uint32_t> active_{0};
    std::atomic<uint32_t> peak_active_{0};
    std::atomic<uint32_t> init_count_{0};
    std::atomic<uint64_t> completed_{0};
};

}  // namespace keel::compile_v2
