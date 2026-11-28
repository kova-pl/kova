#pragma once

#include "keel/build/tidy.hpp"
#include "keel/build/global_cache.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <iomanip>
#include <limits>
#include <locale>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <utility>
#include <vector>

namespace keel::build {

enum class BuildPhase {
    Parse,
    Sema,
    Hir,
    IrLower,
    KirDeserialize,
    LlvmLower,
    LlvmCodegen,
    LldLink,
};

struct BuildTimingSpan {
    std::string name, cat;
    uint64_t ts_us, dur_us;
    uint32_t thread_id;
};

// Use one monotonic clock origin for all units. Record on the owning thread,
// with a distinct trace thread ID for each worker whose spans can overlap.
class BuildTimingsReport {
public:
    static constexpr std::string_view schema = "keel.build-timings.v1";

    [[nodiscard]] uint64_t now_us() const noexcept {
        return std::chrono::duration_cast<std::chrono::microseconds>(Clock::now() - origin_).count();
    }

    // For an aggregate measurement with no corresponding span. Phase totals
    // sum durations across units, so they can exceed the elapsed wall time.
    void record_phase(BuildPhase phase, uint64_t dur_us) {
        auto& total = phase_totals_.at(static_cast<size_t>(phase));
        total = add(total, dur_us);
    }

    void record_span(BuildPhase phase, std::string name, uint64_t ts_us, uint64_t dur_us,
                     uint32_t thread_id = 1) {
        const auto index = static_cast<size_t>(phase);
        auto& aggregate = phase_totals_.at(index);
        const auto total = add(aggregate, dur_us);
        record_activity(phases_[index], std::move(name), ts_us, dur_us, thread_id);
        aggregate = total;
    }

    // Wall-clock work that spans several phases or falls outside them.
    void record_activity(std::string_view category, std::string name, uint64_t ts_us,
                         uint64_t dur_us, uint32_t thread_id = 1) {
        if (name.empty()) throw std::invalid_argument("build timing span needs a name");
        const auto end = add(ts_us, dur_us);
        spans_.push_back({std::move(name), std::string(category), ts_us, dur_us, thread_id});
        total_wall_us_ = std::max(total_wall_us_, end);
    }

    void record_cgus(uint64_t hits, uint64_t misses) {
        const auto new_hits = add(cgu_hits_, hits);
        const auto new_misses = add(cgu_misses_, misses);
        add(new_hits, new_misses);
        cgu_hits_ = new_hits;
        cgu_misses_ = new_misses;
    }

    void record_cache_io(const CacheZones& zones, const CacheIoStats& stats) {
        cache_io_ = cache_zones_json(zones, stats);
    }

    void finish() { finish_at(now_us()); }

    void finish_at(uint64_t wall_us) {
        if (wall_us < total_wall_us_) throw std::invalid_argument("wall time precedes a recorded timestamp");
        total_wall_us_ = wall_us;
    }

    [[nodiscard]] uint64_t phase_us(BuildPhase phase) const {
        return phase_totals_.at(static_cast<size_t>(phase));
    }
    [[nodiscard]] uint64_t total_wall_us() const noexcept { return total_wall_us_; }
    [[nodiscard]] uint64_t cgu_total() const noexcept { return cgu_hits_ + cgu_misses_; }
    [[nodiscard]] uint64_t cgu_hits() const noexcept { return cgu_hits_; }
    [[nodiscard]] uint64_t cgu_misses() const noexcept { return cgu_misses_; }
    [[nodiscard]] double cache_hit_pct() const noexcept {
        return cgu_total() ? (static_cast<double>(cgu_hits_) / static_cast<double>(cgu_total())) * 100.0 : 0.0;
    }
    [[nodiscard]] const std::vector<BuildTimingSpan>& spans() const noexcept { return spans_; }

    [[nodiscard]] std::string to_json() const;
    [[nodiscard]] std::string to_human() const;
    [[nodiscard]] std::string to_chrome_trace_json() const;

private:
    using Clock = std::chrono::steady_clock;

    static constexpr std::array<std::string_view, 8> phases_{
        "parse", "sema", "hir", "ir_lower", "kir_deserialize", "llvm_lower", "llvm_codegen", "lld_link",
    };

    static uint64_t add(uint64_t left, uint64_t right) {
        if (right > std::numeric_limits<uint64_t>::max() - left)
            throw std::overflow_error("build timing counter overflow");
        return left + right;
    }

    [[nodiscard]] std::vector<const BuildTimingSpan*> ordered_spans() const {
        std::vector<const BuildTimingSpan*> ordered;
        ordered.reserve(spans_.size());
        for (const auto& span : spans_) ordered.push_back(&span);
        std::ranges::sort(ordered, [](const auto* left, const auto* right) {
            if (left->ts_us != right->ts_us) return left->ts_us < right->ts_us;
            if (left->thread_id != right->thread_id) return left->thread_id < right->thread_id;
            if (left->dur_us != right->dur_us) return left->dur_us > right->dur_us;
            return std::tie(left->cat, left->name) < std::tie(right->cat, right->name);
        });
        return ordered;
    }

    Clock::time_point origin_ = Clock::now();
    std::array<uint64_t, phases_.size()> phase_totals_{};
    uint64_t total_wall_us_ = 0, cgu_hits_ = 0, cgu_misses_ = 0;
    std::vector<BuildTimingSpan> spans_;
    std::string cache_io_;
};

inline std::string BuildTimingsReport::to_json() const {
    using tidy_detail::quote;
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << "{\"schema\":" << quote(schema);
    for (size_t i = 0; i < phases_.size(); ++i) {
        output << ",\"" << phases_[i] << "_us\":" << phase_totals_[i];
    }
    output << ",\"total_wall_us\":" << total_wall_us() << ",\"cgu_total\":" << cgu_total()
           << ",\"cgu_hits\":" << cgu_hits() << ",\"cgu_misses\":" << cgu_misses()
           << ",\"cache_hit_pct\":" << std::setprecision(std::numeric_limits<double>::max_digits10)
           << cache_hit_pct() << ",\"spans\":[";
    bool comma = false;
    for (const auto* span : ordered_spans()) {
        if (std::exchange(comma, true)) output << ',';
        output << "{\"name\":" << quote(span->name) << ",\"cat\":" << quote(span->cat)
               << ",\"ts_us\":" << span->ts_us << ",\"dur_us\":" << span->dur_us
               << ",\"thread_id\":" << span->thread_id << '}';
    }
    output << ']';
    if (!cache_io_.empty()) output << ",\"cache_io\":" << cache_io_;
    output << "}\n";
    return std::move(output).str();
}

inline std::string BuildTimingsReport::to_human() const {
    constexpr int label_width = 22, time_width = 12;
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << std::left << std::setw(label_width) << "Compiler phase"
           << std::right << std::setw(time_width) << "Time (us)" << '\n';
    for (size_t i = 0; i < phases_.size(); ++i) {
        output << std::left << std::setw(label_width) << phases_[i]
               << std::right << std::setw(time_width) << phase_totals_[i] << '\n';
    }
    output << std::left << std::setw(label_width) << "Total wall"
           << std::right << std::setw(time_width) << total_wall_us() << '\n';
    output << "CGU cache  " << cgu_hits() << '/' << cgu_total() << " hits  |  " << cgu_misses()
           << " misses  |  " << std::fixed << std::setprecision(1) << cache_hit_pct() << "% hit\n";
    return std::move(output).str();
}

inline std::string BuildTimingsReport::to_chrome_trace_json() const {
    using tidy_detail::quote;
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << "{\"displayTimeUnit\":\"ms\",\"traceEvents\":[";
    const auto event = [&](std::string_view name, std::string_view category,
                           uint64_t start, uint64_t duration, uint32_t thread) {
        output << "{\"name\":" << quote(name) << ",\"cat\":" << quote(category)
               << ",\"ph\":\"X\",\"pid\":1,\"tid\":" << thread
               << ",\"ts\":" << start << ",\"dur\":" << duration << '}';
    };
    event("keelc build", "build", 0, total_wall_us(), 0);
    for (const auto* span : ordered_spans()) {
        output << ',';
        event(span->name, span->cat, span->ts_us, span->dur_us, span->thread_id);
    }
    output << "]}\n";
    return std::move(output).str();
}

}  // namespace keel::build
