#pragma once

#include <algorithm>
#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <sstream>
#include <string>
#include <string_view>
#include <vector>

#if defined(__unix__) || defined(__APPLE__)
#include <sys/mman.h>
#include <unistd.h>
#endif

namespace keel::obs {

// Bounded lock-free connection admission gate preventing unbounded task spawns
// under bursty SYN/connection storms (addresses std/http/server.keel:247-254).
class AtomicAdmissionGate {
public:
    explicit constexpr AtomicAdmissionGate(uint32_t max_inflight) noexcept
        : max_inflight_(max_inflight == 0 ? 1 : max_inflight) {}

    AtomicAdmissionGate(const AtomicAdmissionGate&) = delete;
    AtomicAdmissionGate& operator=(const AtomicAdmissionGate&) = delete;

    [[nodiscard]] bool try_acquire() noexcept {
        uint32_t cur = active_.load(std::memory_order_relaxed);
        while (cur < max_inflight_) {
            if (active_.compare_exchange_weak(
                    cur, cur + 1, std::memory_order_acquire, std::memory_order_relaxed)) {
                uint32_t peak = peak_.load(std::memory_order_relaxed);
                while (cur + 1 > peak &&
                       !peak_.compare_exchange_weak(
                           peak, cur + 1, std::memory_order_relaxed, std::memory_order_relaxed)) {
                }
                return true;
            }
        }
        shed_total_.fetch_add(1, std::memory_order_relaxed);
        return false;
    }

    void release() noexcept {
        active_.fetch_sub(1, std::memory_order_release);
    }

    [[nodiscard]] uint32_t active_count() const noexcept {
        return active_.load(std::memory_order_relaxed);
    }

    [[nodiscard]] uint32_t peak_count() const noexcept {
        return peak_.load(std::memory_order_relaxed);
    }

    [[nodiscard]] uint64_t shed_count() const noexcept {
        return shed_total_.load(std::memory_order_relaxed);
    }

    [[nodiscard]] uint32_t max_inflight() const noexcept {
        return max_inflight_;
    }

private:
    uint32_t max_inflight_;
    alignas(64) std::atomic<uint32_t> active_{0};
    alignas(64) std::atomic<uint32_t> peak_{0};
    alignas(64) std::atomic<uint64_t> shed_total_{0};
};

// Dual-clock deadline and minimum byte-rate Slowloris detector
// (addresses sliding idle_ns reset in src/runtime/rt_http_tls.c:1084,1093,1346).
enum class ExchangeCheckStatus : uint8_t {
    Ok = 0,
    IdleTimeout = 1,
    ExchangeDeadlineExceeded = 2,
    SlowlorisBelowMinRate = 3,
};

struct ExchangeDeadlinePolicy {
    uint64_t idle_timeout_ns = 5'000'000'000ULL;
    uint64_t max_exchange_ns = 15'000'000'000ULL;
    uint64_t rate_grace_ns = 200'000'000ULL;
    uint64_t min_bytes_per_sec = 4096ULL;
};

class ExchangeProgressGuard {
public:
    constexpr ExchangeProgressGuard(uint64_t start_ns, ExchangeDeadlinePolicy policy) noexcept
        : start_ns_(start_ns), last_io_ns_(start_ns), policy_(policy) {}

    [[nodiscard]] ExchangeCheckStatus on_chunk(uint64_t now_ns, size_t chunk_bytes) noexcept {
        const uint64_t idle_elapsed = now_ns >= last_io_ns_ ? (now_ns - last_io_ns_) : 0ULL;
        if (policy_.idle_timeout_ns > 0 && idle_elapsed > policy_.idle_timeout_ns) {
            return ExchangeCheckStatus::IdleTimeout;
        }
        const uint64_t total_elapsed = now_ns >= start_ns_ ? (now_ns - start_ns_) : 0ULL;
        if (policy_.max_exchange_ns > 0 && total_elapsed > policy_.max_exchange_ns) {
            return ExchangeCheckStatus::ExchangeDeadlineExceeded;
        }
        transferred_bytes_ += chunk_bytes;
        last_io_ns_ = now_ns;
        if (policy_.min_bytes_per_sec > 0 && total_elapsed >= policy_.rate_grace_ns) {
            const __uint128_t lhs =
                static_cast<__uint128_t>(transferred_bytes_) * 1'000'000'000ULL;
            const __uint128_t rhs =
                static_cast<__uint128_t>(policy_.min_bytes_per_sec) * total_elapsed;
            if (lhs < rhs) {
                return ExchangeCheckStatus::SlowlorisBelowMinRate;
            }
        }
        return ExchangeCheckStatus::Ok;
    }

    [[nodiscard]] size_t transferred_bytes() const noexcept { return transferred_bytes_; }

private:
    uint64_t start_ns_;
    uint64_t last_io_ns_;
    size_t transferred_bytes_ = 0;
    ExchangeDeadlinePolicy policy_;
};

// Cache-line-isolated per-worker active exchange tracker eliminating the 4x/req
// global shutdown->mutex bottleneck in src/runtime/rt_http_tls.c:479,629-683.
template <size_t Shards = 16>
class ShardedDrainTracker {
    static_assert((Shards & (Shards - 1)) == 0, "Shards must be a power of two");

    struct alignas(64) ShardSlot {
        std::atomic<int64_t> active_exchanges{0};
        std::atomic<uint64_t> completed_exchanges{0};
    };

public:
    ShardedDrainTracker() noexcept = default;

    [[nodiscard]] bool try_enter_exchange(size_t worker_id) noexcept {
        if (draining_.load(std::memory_order_acquire)) {
            return false;
        }
        auto& slot = shards_[worker_id & (Shards - 1)];
        slot.active_exchanges.fetch_add(1, std::memory_order_acq_rel);
        if (draining_.load(std::memory_order_acquire)) {
            slot.active_exchanges.fetch_sub(1, std::memory_order_release);
            return false;
        }
        return true;
    }

    void leave_exchange(size_t worker_id) noexcept {
        auto& slot = shards_[worker_id & (Shards - 1)];
        slot.completed_exchanges.fetch_add(1, std::memory_order_relaxed);
        slot.active_exchanges.fetch_sub(1, std::memory_order_release);
    }

    void begin_drain() noexcept {
        draining_.store(true, std::memory_order_release);
    }

    [[nodiscard]] bool is_quiescent() const noexcept {
        int64_t sum = 0;
        for (const auto& s : shards_) {
            sum += s.active_exchanges.load(std::memory_order_acquire);
        }
        return sum <= 0;
    }

    [[nodiscard]] uint64_t total_completed() const noexcept {
        uint64_t sum = 0;
        for (const auto& s : shards_) {
            sum += s.completed_exchanges.load(std::memory_order_relaxed);
        }
        return sum;
    }

private:
    alignas(64) std::atomic<bool> draining_{false};
    std::array<ShardSlot, Shards> shards_{};
};

// Connection-scoped bump arena with hysteresis-decayed cold-page reclamation.
// Avoids per-request mmap_lock + TLB shootdown storms during bimodal bursts
// while reclaiming cold overflow pages once quiet_hysteresis_exchanges elapse
// (addresses std/http/server.keel:222 and rt/mem/arena.keel:266-307).
class BimodalConnectionArena {
public:
    BimodalConnectionArena(
        size_t hot_bytes = 32768,
        size_t max_bytes = 2097152,
        uint32_t quiet_hysteresis_exchanges = 64) noexcept
        : hot_bytes_(align_page(hot_bytes)),
          max_bytes_(align_page(std::max(hot_bytes, max_bytes))),
          quiet_hysteresis_(quiet_hysteresis_exchanges) {
#if defined(__unix__) || defined(__APPLE__)
        void* ptr = ::mmap(
            nullptr, max_bytes_, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (ptr != MAP_FAILED) {
            base_ = static_cast<uint8_t*>(ptr);
        }
#else
        base_ = new (std::nothrow) uint8_t[max_bytes_];
#endif
    }

    ~BimodalConnectionArena() noexcept {
        if (base_ != nullptr) {
#if defined(__unix__) || defined(__APPLE__)
            ::munmap(base_, max_bytes_);
#else
            delete[] base_;
#endif
        }
    }

    BimodalConnectionArena(const BimodalConnectionArena&) = delete;
    BimodalConnectionArena& operator=(const BimodalConnectionArena&) = delete;

    [[nodiscard]] uint8_t* alloc(size_t bytes, size_t align = 16) noexcept {
        if (base_ == nullptr) {
            return nullptr;
        }
        const size_t mask = (align == 0 ? 1 : align) - 1;
        const size_t aligned_off = (offset_ + mask) & ~mask;
        if (aligned_off > max_bytes_ || bytes > max_bytes_ - aligned_off) {
            return nullptr;
        }
        offset_ = aligned_off + bytes;
        high_water_ = std::max(high_water_, offset_);
        dirty_high_water_ = std::max(dirty_high_water_, offset_);
        return base_ + aligned_off;
    }

    void reset_exchange() noexcept {
        if (offset_ > hot_bytes_) {
            quiet_streak_ = 0;
            if (quiet_hysteresis_ == 0) {
                trim_cold_pages_now();
            }
        } else if (dirty_high_water_ > hot_bytes_) {
            ++quiet_streak_;
            if (quiet_streak_ >= quiet_hysteresis_) {
                trim_cold_pages_now();
            }
        }
        offset_ = 0;
        ++reused_resets_;
    }

    void trim_cold_pages_now() noexcept {
        if (base_ != nullptr && dirty_high_water_ > hot_bytes_) {
            const size_t dirty_end = align_page(dirty_high_water_);
            if (dirty_end > hot_bytes_) {
                const size_t reclaim_len = std::min(dirty_end, max_bytes_) - hot_bytes_;
#if defined(MADV_DONTNEED)
                (void)::madvise(base_ + hot_bytes_, reclaim_len, MADV_DONTNEED);
#endif
                ++cold_page_trims_;
                reclaimed_bytes_ += reclaim_len;
            }
        }
        dirty_high_water_ = std::min(dirty_high_water_, hot_bytes_);
        quiet_streak_ = 0;
    }

    [[nodiscard]] size_t hot_capacity_bytes() const noexcept { return hot_bytes_; }
    [[nodiscard]] size_t max_capacity_bytes() const noexcept { return max_bytes_; }
    [[nodiscard]] size_t high_water_bytes() const noexcept { return high_water_; }
    [[nodiscard]] size_t resident_ceiling_bytes() const noexcept {
        return std::max(hot_bytes_, align_page(dirty_high_water_));
    }
    [[nodiscard]] uint64_t reused_resets() const noexcept { return reused_resets_; }
    [[nodiscard]] uint64_t cold_page_trims() const noexcept { return cold_page_trims_; }
    [[nodiscard]] uint64_t reclaimed_bytes() const noexcept { return reclaimed_bytes_; }

private:
    static size_t align_page(size_t n) noexcept {
        constexpr size_t kPage = 4096;
        return (n + kPage - 1) & ~(kPage - 1);
    }

    uint8_t* base_ = nullptr;
    size_t hot_bytes_ = 0;
    size_t max_bytes_ = 0;
    size_t offset_ = 0;
    size_t high_water_ = 0;
    size_t dirty_high_water_ = 0;
    uint32_t quiet_hysteresis_ = 64;
    uint32_t quiet_streak_ = 0;
    uint64_t reused_resets_ = 0;
    uint64_t cold_page_trims_ = 0;
    uint64_t reclaimed_bytes_ = 0;
};

// ============================================================================
// Agent-Driven PGO Annotation Synthesizer & Multi-Regime Tail-Stability Ratchet
// ============================================================================

enum class KovarAnnotationKind : uint8_t {
    Hot = 0,
    Cold = 1,
    InlineAlways = 2,
    InlineNever = 3,
    InlineHint = 4,
    Likely = 5,
    Unlikely = 6,
    Align64 = 7,
    NoAlloc = 8,
    NoSuspend = 9,
};

[[nodiscard]] inline std::string_view render_kovar_annotation(KovarAnnotationKind kind) noexcept {
    switch (kind) {
        case KovarAnnotationKind::Hot:
            return "@hot";
        case KovarAnnotationKind::Cold:
            return "@cold";
        case KovarAnnotationKind::InlineAlways:
            return "@inline(.always)";
        case KovarAnnotationKind::InlineNever:
            return "@inline(.never)";
        case KovarAnnotationKind::InlineHint:
            return "@inline(.hint)";
        case KovarAnnotationKind::Likely:
            return "@likely";
        case KovarAnnotationKind::Unlikely:
            return "@unlikely";
        case KovarAnnotationKind::Align64:
            return "@align(64)";
        case KovarAnnotationKind::NoAlloc:
            return "@no_alloc";
        case KovarAnnotationKind::NoSuspend:
            return "@no_suspend";
    }
    return "";
}

enum class PatchRationale : uint8_t {
    None = 0,
    HotLeafInlineLock = 1,
    AdversarialWarmGuardNoCold = 2,
    ColdDiagnosticOutline = 3,
    CacheLineAlign64 = 4,
};

enum class HygieneStatus : uint8_t {
    Valid = 0,
    StaleCfgHash = 1,
    InsufficientSamples = 2,
};

struct FunctionTelemetrySample {
    std::string symbol;
    uint64_t profiled_cfg_hash = 0;
    uint64_t current_cfg_hash = 0;
    uint64_t normal_calls = 0;
    uint64_t adversarial_calls = 0;
    uint64_t normal_total_requests = 0;
    uint64_t adversarial_total_requests = 0;
    uint64_t self_p999_ns = 0;
    uint32_t ir_inst_count = 0;
    uint32_t stack_frame_bytes = 0;
    uint32_t register_spills = 0;
    uint32_t heap_allocs_observed = 0;
    bool may_suspend = false;
    bool missed_inline_remark = false;
    bool shared_cross_worker_struct = false;
};

struct AnnotationPatch {
    std::string symbol;
    uint64_t verified_cfg_hash = 0;
    HygieneStatus hygiene = HygieneStatus::Valid;
    PatchRationale rationale = PatchRationale::None;
    std::vector<KovarAnnotationKind> annotations;

    [[nodiscard]] std::string to_kovar_attribute_prefix() const {
        std::ostringstream oss;
        for (size_t i = 0; i < annotations.size(); ++i) {
            if (i > 0) {
                oss << ' ';
            }
            oss << render_kovar_annotation(annotations[i]);
        }
        return oss.str();
    }

    [[nodiscard]] std::string to_cpp_attribute_macro() const {
        bool has_hot = false;
        bool has_cold = false;
        bool has_always = false;
        bool has_never = false;
        bool has_align64 = false;
        for (KovarAnnotationKind k : annotations) {
            if (k == KovarAnnotationKind::Hot) has_hot = true;
            if (k == KovarAnnotationKind::Cold) has_cold = true;
            if (k == KovarAnnotationKind::InlineAlways) has_always = true;
            if (k == KovarAnnotationKind::InlineNever) has_never = true;
            if (k == KovarAnnotationKind::Align64) has_align64 = true;
        }
        if (has_align64) {
            return "alignas(64)";
        }
        if (has_hot && has_always) {
            return "__attribute__((hot, always_inline)) inline";
        }
        if (has_cold && has_never) {
            return "__attribute__((cold, noinline))";
        }
        if (has_never) {
            return "__attribute__((noinline))";
        }
        if (has_hot) {
            return "__attribute__((hot))";
        }
        return "";
    }
};

struct AdvisorConfig {
    uint64_t min_sample_denominator = 256;
    double hot_call_share_min = 0.12;
    uint32_t max_inline_always_ir_insts = 96;
    double adversarial_guard_share_min = 0.05;
    double cold_max_share_both_regimes = 0.005;
    uint32_t cold_outline_min_stack_bytes = 96;
    uint32_t cold_outline_min_ir_insts = 64;
};

class AgentPgoAdvisor {
public:
    explicit constexpr AgentPgoAdvisor(AdvisorConfig cfg = {}) noexcept : cfg_(cfg) {}

    [[nodiscard]] AnnotationPatch evaluate_function(const FunctionTelemetrySample& fn) const {
        AnnotationPatch out;
        out.symbol = fn.symbol;
        out.verified_cfg_hash = fn.current_cfg_hash;

        if (fn.profiled_cfg_hash != fn.current_cfg_hash) {
            out.hygiene = HygieneStatus::StaleCfgHash;
            return out;
        }
        const uint64_t total_denom = fn.normal_total_requests + fn.adversarial_total_requests;
        if (total_denom < cfg_.min_sample_denominator) {
            out.hygiene = HygieneStatus::InsufficientSamples;
            return out;
        }

        if (fn.shared_cross_worker_struct) {
            out.rationale = PatchRationale::CacheLineAlign64;
            out.annotations.push_back(KovarAnnotationKind::Align64);
            return out;
        }

        const double normal_share = fn.normal_total_requests > 0
            ? static_cast<double>(fn.normal_calls) / static_cast<double>(fn.normal_total_requests)
            : 0.0;
        const double adv_share = fn.adversarial_total_requests > 0
            ? static_cast<double>(fn.adversarial_calls) /
                  static_cast<double>(fn.adversarial_total_requests)
            : 0.0;

        if (normal_share >= cfg_.hot_call_share_min &&
            fn.ir_inst_count <= cfg_.max_inline_always_ir_insts &&
            fn.heap_allocs_observed == 0 &&
            fn.register_spills == 0) {
            out.rationale = PatchRationale::HotLeafInlineLock;
            out.annotations.push_back(KovarAnnotationKind::Hot);
            out.annotations.push_back(KovarAnnotationKind::InlineAlways);
            out.annotations.push_back(KovarAnnotationKind::NoAlloc);
            if (!fn.may_suspend) {
                out.annotations.push_back(KovarAnnotationKind::NoSuspend);
            }
            return out;
        }

        if (normal_share < 0.02 && adv_share >= cfg_.adversarial_guard_share_min) {
            out.rationale = PatchRationale::AdversarialWarmGuardNoCold;
            out.annotations.push_back(KovarAnnotationKind::InlineNever);
            if (fn.heap_allocs_observed == 0) {
                out.annotations.push_back(KovarAnnotationKind::NoAlloc);
            }
            if (!fn.may_suspend) {
                out.annotations.push_back(KovarAnnotationKind::NoSuspend);
            }
            return out;
        }

        if (normal_share <= cfg_.cold_max_share_both_regimes &&
            adv_share <= cfg_.cold_max_share_both_regimes &&
            (fn.stack_frame_bytes >= cfg_.cold_outline_min_stack_bytes ||
             fn.ir_inst_count >= cfg_.cold_outline_min_ir_insts ||
             fn.register_spills > 0)) {
            out.rationale = PatchRationale::ColdDiagnosticOutline;
            out.annotations.push_back(KovarAnnotationKind::Cold);
            out.annotations.push_back(KovarAnnotationKind::InlineNever);
            return out;
        }

        return out;
    }

    [[nodiscard]] std::vector<AnnotationPatch> synthesize_patches(
        const std::vector<FunctionTelemetrySample>& samples) const {
        std::vector<AnnotationPatch> patches;
        patches.reserve(samples.size());
        for (const auto& s : samples) {
            AnnotationPatch p = evaluate_function(s);
            if (p.hygiene != HygieneStatus::Valid || !p.annotations.empty()) {
                patches.push_back(std::move(p));
            }
        }
        return patches;
    }

private:
    AdvisorConfig cfg_;
};

struct RegimeLatencySummary {
    double throughput_rps = 0.0;
    double p50_ns = 0.0;
    double p99_ns = 0.0;
    double p999_ns = 0.0;
    double max_ns = 0.0;
};

enum class RatchetRejectCode : uint8_t {
    Accepted = 0,
    DigestMismatch = 1,
    StaleProfileRejected = 2,
    NormalP999Regression = 3,
    AdversarialP999Regression = 4,
    CodeSizeBudgetExceeded = 5,
    InsufficientBenefit = 6,
};

struct RatchetPolicy {
    double max_normal_p999_ratio = 1.00;
    double max_adversarial_p999_ratio = 1.00;
    double min_adversarial_rps_ratio = 0.98;
    double max_text_growth_pct = 8.0;
    double min_combined_gain_pct = 3.0;
};

struct RatchetVerdict {
    bool accepted = false;
    RatchetRejectCode code = RatchetRejectCode::Accepted;
    double normal_rps_gain_pct = 0.0;
    double adversarial_rps_gain_pct = 0.0;
    double normal_p999_delta_pct = 0.0;
    double adversarial_p999_delta_pct = 0.0;
    double text_growth_pct = 0.0;
};

class StabilityRatchetGate {
public:
    explicit constexpr StabilityRatchetGate(RatchetPolicy policy = {}) noexcept
        : policy_(policy) {}

    [[nodiscard]] RatchetVerdict evaluate(
        bool digest_matches,
        bool hygiene_clean,
        const RegimeLatencySummary& base_normal,
        const RegimeLatencySummary& base_adversarial,
        size_t base_text_bytes,
        const RegimeLatencySummary& cand_normal,
        const RegimeLatencySummary& cand_adversarial,
        size_t cand_text_bytes) const noexcept {
        RatchetVerdict v;
        if (!digest_matches) {
            v.code = RatchetRejectCode::DigestMismatch;
            return v;
        }
        if (!hygiene_clean) {
            v.code = RatchetRejectCode::StaleProfileRejected;
            return v;
        }

        v.normal_rps_gain_pct = base_normal.throughput_rps > 0.0
            ? ((cand_normal.throughput_rps - base_normal.throughput_rps) /
               base_normal.throughput_rps) *
                  100.0
            : 0.0;
        v.adversarial_rps_gain_pct = base_adversarial.throughput_rps > 0.0
            ? ((cand_adversarial.throughput_rps - base_adversarial.throughput_rps) /
               base_adversarial.throughput_rps) *
                  100.0
            : 0.0;
        v.normal_p999_delta_pct = base_normal.p999_ns > 0.0
            ? ((cand_normal.p999_ns - base_normal.p999_ns) / base_normal.p999_ns) * 100.0
            : 0.0;
        v.adversarial_p999_delta_pct = base_adversarial.p999_ns > 0.0
            ? ((cand_adversarial.p999_ns - base_adversarial.p999_ns) /
               base_adversarial.p999_ns) *
                  100.0
            : 0.0;
        v.text_growth_pct = base_text_bytes > 0
            ? ((static_cast<double>(cand_text_bytes) - static_cast<double>(base_text_bytes)) /
               static_cast<double>(base_text_bytes)) *
                  100.0
            : 0.0;

        if (cand_normal.p999_ns > base_normal.p999_ns * policy_.max_normal_p999_ratio) {
            v.code = RatchetRejectCode::NormalP999Regression;
            return v;
        }
        if (cand_adversarial.p999_ns >
                base_adversarial.p999_ns * policy_.max_adversarial_p999_ratio ||
            cand_adversarial.throughput_rps <
                base_adversarial.throughput_rps * policy_.min_adversarial_rps_ratio) {
            v.code = RatchetRejectCode::AdversarialP999Regression;
            return v;
        }
        if (v.text_growth_pct > policy_.max_text_growth_pct) {
            v.code = RatchetRejectCode::CodeSizeBudgetExceeded;
            return v;
        }
        const double max_gain = std::max(
            {v.normal_rps_gain_pct,
             v.adversarial_rps_gain_pct,
             -v.normal_p999_delta_pct,
             -v.adversarial_p999_delta_pct});
        if (max_gain < policy_.min_combined_gain_pct) {
            v.code = RatchetRejectCode::InsufficientBenefit;
            return v;
        }

        v.accepted = true;
        v.code = RatchetRejectCode::Accepted;
        return v;
    }

private:
    RatchetPolicy policy_;
};

}  // namespace keel::obs
