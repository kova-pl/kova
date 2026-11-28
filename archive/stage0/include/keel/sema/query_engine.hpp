#pragma once

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <exception>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <span>
#include <stop_token>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

namespace keel::sema {

using InputHashes = std::map<std::string, std::string, std::less<>>;
[[nodiscard]] std::string content_hash(std::string_view bytes);

struct QuerySnapshot {
    QuerySnapshot(uint64_t revision, std::string id, InputHashes inputs)
        : revision(revision), id(std::move(id)), inputs(std::move(inputs)) {}

    const uint64_t revision;
    const std::string id;
    const InputHashes inputs;
};

struct QueryStats {
    uint64_t cache_hits = 0;
    uint64_t recomputes = 0;
};

template <typename Result>
class QueryEngine {
public:
    using Snapshot = std::shared_ptr<const QuerySnapshot>;
    using Value = std::shared_ptr<const Result>;
    struct Publication {
        Snapshot snapshot;
        Value value;
    };

    explicit QueryEngine(size_t capacity = 32) : state_(std::make_shared<State>(std::max<size_t>(1, capacity))) {}

    QueryEngine(const QueryEngine&) = delete;
    QueryEngine& operator=(const QueryEngine&) = delete;

    // Reserve before collecting inputs so a slow older request cannot publish
    // over a newer edit, even if it finishes reading the filesystem later.
    [[nodiscard]] uint64_t reserve_revision() noexcept { return revisions_.fetch_add(1) + 1; }

    [[nodiscard]] static Snapshot capture(uint64_t revision, InputHashes inputs) {
        std::string framed;
        for (const auto& [name, hash] : inputs) {
            framed += std::to_string(name.size()) + ":" + name + std::to_string(hash.size()) + ":" + hash;
        }
        return std::make_shared<const QuerySnapshot>(revision, content_hash(framed), std::move(inputs));
    }

    [[nodiscard]] std::shared_ptr<const Publication> latest() const noexcept { return std::atomic_load(&published_); }

    bool publish(const Snapshot& snapshot, const Value& value) {
        if (!snapshot) return false;
        auto publication = std::make_shared<const Publication>(Publication{snapshot, value});
        auto previous = latest();
        while (!previous || previous->snapshot->revision < snapshot->revision) {
            if (std::atomic_compare_exchange_weak(&published_, &previous, publication)) return true;
        }
        return previous->snapshot == snapshot && previous->value == value;
    }

    [[nodiscard]] QueryStats stats() const {
        std::scoped_lock lock(state_->mutex);
        return state_->stats;
    }

    // dependencies lists every input this query may observe, including missing
    // inputs. The evaluator only reads inputs captured for this snapshot.
    // Cancellation belongs to the subscriber; shared work can still finish.
    template <typename Evaluate>
    [[nodiscard]] Value query(const Snapshot& snapshot, std::string name, std::span<const std::string> dependencies,
                              Evaluate&& evaluate, std::stop_token subscriber = {}) {
        if (!snapshot || subscriber.stop_requested()) return {};
        Key key{std::move(name), {}};
        for (const auto& input : dependencies) {
            const auto hash = snapshot->inputs.find(input);
            key.second.emplace_back(input, hash == snapshot->inputs.end() ? std::nullopt : std::optional{hash->second});
        }
        std::ranges::sort(key.second);
        key.second.erase(std::unique(key.second.begin(), key.second.end()), key.second.end());

        const auto state = state_;
        std::shared_ptr<Work> work;
        bool leader;
        {
            std::scoped_lock lock(state->mutex);
            if (subscriber.stop_requested()) return {};
            auto found = state->cache.find(key);
            leader = found == state->cache.end();
            if (leader) {
                work = std::make_shared<Work>();
                state->cache.emplace(key, work);
                ++state->stats.recomputes;
            } else {
                work = found->second;
                ++state->stats.cache_hits;
            }
            work->last_access = ++state->access;
        }

        if (leader) {
            try {
                auto run = [state, key, work, snapshot, evaluate = std::forward<Evaluate>(evaluate)]() mutable {
                    try {
                        finish(state, key, work, std::invoke(evaluate, *snapshot), {});
                    } catch (...) {
                        finish(state, key, work, {}, std::current_exception());
                    }
                };
                if (subscriber.stop_possible()) std::thread(std::move(run)).detach();
                else run();
            } catch (...) {
                finish(state, key, work, {}, std::current_exception());
            }
        }

        std::unique_lock lock(state->mutex);
        if (!work->ready.wait(lock, subscriber, [&] { return work->done; }) || subscriber.stop_requested()) return {};
        if (work->error) std::rethrow_exception(work->error);
        return work->value;
    }

private:
    using Key = std::pair<std::string, std::vector<std::pair<std::string, std::optional<std::string>>>>;

    struct Work {
        std::condition_variable_any ready;
        Value value;
        std::exception_ptr error;
        uint64_t last_access = 0;
        bool done = false;
    };

    struct State {
        explicit State(size_t limit) : capacity(limit) {}
        const size_t capacity;
        std::mutex mutex;
        std::map<Key, std::shared_ptr<Work>> cache;
        QueryStats stats;
        uint64_t access = 0;
    };

    static void finish(const std::shared_ptr<State>& state, const Key& key, const std::shared_ptr<Work>& work,
                       Value value, std::exception_ptr error) {
        {
            std::scoped_lock lock(state->mutex);
            work->value = std::move(value);
            work->error = std::move(error);
            work->done = true;
            if (!work->value || work->error) state->cache.erase(key);
            while (state->cache.size() > state->capacity) {
                auto oldest = state->cache.end();
                for (auto it = state->cache.begin(); it != state->cache.end(); ++it) {
                    if (it->second->done && (oldest == state->cache.end() ||
                        it->second->last_access < oldest->second->last_access)) oldest = it;
                }
                if (oldest == state->cache.end()) break;
                state->cache.erase(oldest);
            }
        }
        work->ready.notify_all();
    }

    std::shared_ptr<State> state_;
    std::atomic<uint64_t> revisions_{0};
    std::shared_ptr<const Publication> published_;
};

}  // namespace keel::sema
