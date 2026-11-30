#pragma once

#include <cstdint>
#include <algorithm>
#include <sstream>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "keel/build/registry.hpp"

namespace keel::obs::hygiene {

// Computes line-shift-insensitive structural CFG + indirect-call topology checksum (RFC-0016 §6.3.1).
[[nodiscard]] inline std::string compute_structural_cfg_hash(
    const std::vector<uint32_t>& block_successor_arity,
    const std::vector<std::string>& indirect_call_slot_signatures) {
    std::ostringstream oss;
    oss << "CFGv1|blocks=" << block_successor_arity.size() << '[';
    for (size_t i = 0; i < block_successor_arity.size(); ++i) {
        if (i > 0) oss << ',';
        oss << block_successor_arity[i];
    }
    oss << "]|icalls=" << indirect_call_slot_signatures.size() << '[';
    for (size_t i = 0; i < indirect_call_slot_signatures.size(); ++i) {
        if (i > 0) oss << ';';
        oss << indirect_call_slot_signatures[i];
    }
    oss << ']';
    return build::blake3_hex(oss.str()).substr(0, 32);
}

struct VtableTargetSample {
    std::string target_symbol;
    uint64_t count = 0;
};

struct IndirectCallSiteProfile {
    std::string site_id;
    std::string call_signature;
    std::vector<VtableTargetSample> targets{};
};

struct FunctionTelemetryProfile {
    std::string function_symbol;
    std::string recorded_cfg_hash;
    uint64_t total_entry_samples = 0;
    std::vector<IndirectCallSiteProfile> icall_sites{};
};

enum class ProfileGateVerdict : uint8_t {
    ExactMatchApplyFull = 0,       // Exact `cfg_hash` + sufficient samples -> apply !prof + ICP + Hot/Cold
    FuzzyAnchorNoColdSplit = 1,    // `cfg_hash` drifted, surviving callsites remapped; FORBID Hot/Cold split
    CircuitBreakFallbackStatic = 2 // Severe drift or sparse samples -> drop profile, fallback to static -O3
};

enum class IcpGuardPlanKind : uint8_t {
    None = 0,
    SingleTargetGuard = 1, // N >= 256 && p1 >= 70%
    DualTargetGuard = 2    // N >= 256 && (p1 + p2) >= 85%
};

struct IcpSiteDecision {
    std::string site_id;
    IcpGuardPlanKind kind = IcpGuardPlanKind::None;
    std::string primary_target{};
    std::string secondary_target{};
};

struct ProfileHygieneDecision {
    ProfileGateVerdict verdict = ProfileGateVerdict::CircuitBreakFallbackStatic;
    bool allow_hot_cold_splitting = false;
    std::string warning_code{}; // `"W_STALE_PROFILE"` on CFG drift
    std::vector<IcpSiteDecision> approved_icp_guards{};
};

// Three-tier `keel-obsd` profile hygiene gate (RFC-0016 §6.3, empowering Issue #95):
//   1. Structural `cfg_hash` match check;
//   2. N >= 256 statistical significance & dominance check (p1 >= 70% or p1+p2 >= 85%);
//   3. Automatic suppression of Hot/Cold splitting + `W_STALE_PROFILE` on stale CFG drift.
[[nodiscard]] inline ProfileHygieneDecision evaluate_function_profile_hygiene(
    const FunctionTelemetryProfile& prof,
    std::string_view current_cfg_hash,
    const std::vector<std::string>& current_icall_signatures,
    uint64_t min_icp_samples = 256) {
    ProfileHygieneDecision out{};
    const bool cfg_exact = (prof.recorded_cfg_hash == current_cfg_hash);

    if (!cfg_exact) {
        out.warning_code = "W_STALE_PROFILE";
        out.allow_hot_cold_splitting = false; // Strict invariant: never kick modified hot blocks into .text.cold!
    }

    auto evaluate_site = [&](const IndirectCallSiteProfile& site) -> IcpSiteDecision {
        IcpSiteDecision dec{};
        dec.site_id = site.site_id;
        uint64_t total = 0;
        std::vector<VtableTargetSample> sorted = site.targets;
        std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) {
            return a.count > b.count;
        });
        for (const auto& t : sorted) {
            total += t.count;
        }
        if (total < min_icp_samples || sorted.empty()) {
            return dec;
        }
        const uint64_t c1 = sorted[0].count;
        const uint64_t c2 = sorted.size() > 1 ? sorted[1].count : 0;
        if (c1 * 100 >= total * 70) {
            dec.kind = IcpGuardPlanKind::SingleTargetGuard;
            dec.primary_target = sorted[0].target_symbol;
        } else if (sorted.size() > 1 && (c1 + c2) * 100 >= total * 85) {
            dec.kind = IcpGuardPlanKind::DualTargetGuard;
            dec.primary_target = sorted[0].target_symbol;
            dec.secondary_target = sorted[1].target_symbol;
        }
        return dec;
    };

    if (cfg_exact) {
        if (prof.total_entry_samples == 0 && prof.icall_sites.empty()) {
            out.verdict = ProfileGateVerdict::CircuitBreakFallbackStatic;
            out.allow_hot_cold_splitting = false;
            return out;
        }
        out.verdict = ProfileGateVerdict::ExactMatchApplyFull;
        out.allow_hot_cold_splitting = (prof.total_entry_samples >= min_icp_samples);
        for (const auto& site : prof.icall_sites) {
            const auto d = evaluate_site(site);
            if (d.kind != IcpGuardPlanKind::None) {
                out.approved_icp_guards.push_back(d);
            }
        }
        return out;
    }

    // CFG drifted: check if any callsite signature survives for conservative fuzzy ICP anchoring.
    bool any_anchor_survived = false;
    for (const auto& site : prof.icall_sites) {
        if (std::find(current_icall_signatures.begin(),
                      current_icall_signatures.end(),
                      site.call_signature) != current_icall_signatures.end()) {
            any_anchor_survived = true;
            // Require 2x sample threshold when remapping across a drifted CFG.
            auto site_copy = site;
            uint64_t total = 0;
            for (const auto& t : site_copy.targets) total += t.count;
            if (total >= min_icp_samples * 2) {
                const auto d = evaluate_site(site_copy);
                if (d.kind != IcpGuardPlanKind::None) {
                    out.approved_icp_guards.push_back(d);
                }
            }
        }
    }

    out.verdict = any_anchor_survived
        ? ProfileGateVerdict::FuzzyAnchorNoColdSplit
        : ProfileGateVerdict::CircuitBreakFallbackStatic;
    return out;
}

struct PerfRatchetContract {
    std::string logical_symbol; // Stable symbol + semantic block anchor (immune to line shifts)
    std::string arch_predicate; // e.g. `"x86_64 | aarch64"`, empty = all SIMD targets
    bool expect_vectorized = false;
    uint32_t max_register_spills = UINT32_MAX;
};

[[nodiscard]] inline bool target_matches_arch_predicate(
    std::string_view target_triple,
    std::string_view arch_predicate) noexcept {
    if (arch_predicate.empty()) {
        return !target_triple.starts_with("wasm");
    }
    const auto dash = target_triple.find('-');
    const std::string_view arch = (dash == std::string_view::npos)
        ? target_triple
        : target_triple.substr(0, dash);
    return arch_predicate.find(arch) != std::string_view::npos;
}

} // namespace keel::obs::hygiene
