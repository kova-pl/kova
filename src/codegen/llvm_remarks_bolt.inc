#ifndef KEEL_LLVM_REMARKS_BOLT_INC_INCLUDED
#define KEEL_LLVM_REMARKS_BOLT_INC_INCLUDED

#include "keel/codegen/llvm_remarks_bolt.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <sstream>
#include <unordered_set>

#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/Instructions.h>
#include <llvm/Support/Casting.h>

namespace keel::codegen::remarks {

struct KeelRemarkDiagHandler final : public llvm::DiagnosticHandler {
    using llvm::DiagnosticHandler::isAnyRemarkEnabled;

    explicit KeelRemarkDiagHandler(ScopedAgentRemarkCollector* owner) : owner_(owner) {}

    bool handleDiagnostics(const llvm::DiagnosticInfo& di) override {
        if (owner_ != nullptr) {
            owner_->record_diagnostic(di);
        }
        return true;
    }

    bool isAnalysisRemarkEnabled(llvm::StringRef pass_name) const override {
        return ScopedAgentRemarkCollector::is_tracked_channel(pass_name);
    }

    bool isMissedOptRemarkEnabled(llvm::StringRef pass_name) const override {
        return ScopedAgentRemarkCollector::is_tracked_channel(pass_name);
    }

    bool isPassedOptRemarkEnabled(llvm::StringRef pass_name) const override {
        return ScopedAgentRemarkCollector::is_tracked_channel(pass_name);
    }

    bool isAnyRemarkEnabled() const override {
        return true;
    }

private:
    ScopedAgentRemarkCollector* owner_;
};

inline bool ScopedAgentRemarkCollector::is_tracked_channel(llvm::StringRef pass_name) noexcept {
    constexpr std::array<std::string_view, 7> kChannels = {
        "inline",
        "loop-vectorize",
        "slp-vectorizer",
        "regalloc",
        "licm",
        "keel-hoist-ctx",
        "keel-icp"
    };
    const std::string_view sv(pass_name.data(), pass_name.size());
    for (const auto ch : kChannels) {
        if (sv == ch) {
            return true;
        }
    }
    return false;
}

inline ScopedAgentRemarkCollector::ScopedAgentRemarkCollector(
    llvm::LLVMContext& ctx,
    std::string_view function_filter,
    size_t max_remarks)
    : ctx_(ctx),
      prev_handler_(ctx.getDiagnosticHandler()),
      fn_filter_(function_filter),
      max_remarks_(max_remarks) {
    ctx_.setDiagnosticHandler(std::make_unique<KeelRemarkDiagHandler>(this), true);
}

inline ScopedAgentRemarkCollector::~ScopedAgentRemarkCollector() {
    if (prev_handler_) {
        ctx_.setDiagnosticHandler(std::move(prev_handler_), true);
    } else {
        ctx_.setDiagnosticHandler(std::make_unique<llvm::DiagnosticHandler>(), false);
    }
}

inline void ScopedAgentRemarkCollector::record_diagnostic(const llvm::DiagnosticInfo& di) {
    const auto* opt = llvm::dyn_cast<llvm::DiagnosticInfoOptimizationBase>(&di);
    if (opt == nullptr) {
        return;
    }
    if (!is_tracked_channel(opt->getPassName())) {
        return;
    }
    const std::string fn_name = opt->getFunction().getName().str();
    if (!fn_filter_.empty() && fn_name.find(fn_filter_) == std::string::npos) {
        return;
    }

    AggregatedSiteRemark rec{};
    rec.function_symbol = fn_name;
    rec.pass_channel = opt->getPassName().str();
    rec.remark_name = opt->getRemarkName().str();
    if (opt->isPassed()) {
        rec.outcome = RemarkOutcomeKind::Passed;
    } else if (opt->isMissed()) {
        rec.outcome = RemarkOutcomeKind::Missed;
    } else {
        rec.outcome = RemarkOutcomeKind::Analysis;
    }

    const llvm::DiagnosticLocation loc = opt->getLocation();
    if (loc.isValid()) {
        std::string rel_path = loc.getRelativePath().str();
        std::replace(rel_path.begin(), rel_path.end(), '\\', '/');
        rec.site_id = rel_path + ":" + std::to_string(loc.getLine()) + ":" + std::to_string(loc.getColumn());
    } else {
        rec.site_id = fn_name + ":0:0";
    }
    rec.message = opt->getMsg();

    // Deduplicate identical `(site_id, pass_channel, remark_name)` entries to keep high SNR for Agents.
    for (const auto& existing : remarks_) {
        if (existing.site_id == rec.site_id &&
            existing.pass_channel == rec.pass_channel &&
            existing.remark_name == rec.remark_name) {
            return;
        }
    }
    if (remarks_.size() < max_remarks_) {
        remarks_.push_back(std::move(rec));
    }
}

inline FunctionAgentRemarksSummary ScopedAgentRemarkCollector::summarize_function(
    std::string_view function_symbol,
    uint64_t coro_frame_bytes) const {
    FunctionAgentRemarksSummary sum{};
    sum.function_symbol = std::string(function_symbol);
    sum.coro_frame_bytes = coro_frame_bytes;

    for (const auto& r : remarks_) {
        if (r.function_symbol != function_symbol) {
            continue;
        }
        sum.top_remarks.push_back(r);
        if (r.pass_channel == "loop-vectorize") {
            if (r.outcome == RemarkOutcomeKind::Passed) {
                sum.loop_vectorized = true;
            } else if (r.outcome == RemarkOutcomeKind::Missed && sum.vector_missed_reason.empty()) {
                sum.vector_missed_reason = r.message;
                const auto first_colon = r.site_id.find(':');
                const auto second_colon = (first_colon != std::string::npos)
                    ? r.site_id.find(':', first_colon + 1)
                    : std::string::npos;
                if (first_colon != std::string::npos && second_colon != std::string::npos) {
                    sum.vector_blocking_line = static_cast<uint32_t>(std::stoul(
                        r.site_id.substr(first_colon + 1, second_colon - first_colon - 1)));
                }
            }
        } else if (r.pass_channel == "inline") {
            if (r.outcome == RemarkOutcomeKind::Passed) {
                ++sum.inlined_calls;
            } else if (r.outcome == RemarkOutcomeKind::Missed) {
                ++sum.missed_inline_calls;
            }
        }
    }
    return sum;
}

inline std::string ScopedAgentRemarkCollector::render_agent_remarks_json(
    std::string_view target_triple,
    const std::vector<obs::hygiene::PerfRatchetContract>& ratchets,
    size_t max_json_bytes) const {
    auto esc = [](std::string_view s) {
        std::string out;
        out.reserve(s.size());
        for (const char ch : s) {
            if (ch == '"') out += "\\\"";
            else if (ch == '\\') out += "\\\\";
            else if (ch == '\n') out += ' ';
            else out += ch;
        }
        return out;
    };

    std::unordered_set<std::string> seen_fns;
    std::vector<std::string> ordered_fns;
    for (const auto& r : remarks_) {
        if (seen_fns.insert(r.function_symbol).second) {
            ordered_fns.push_back(r.function_symbol);
        }
    }
    for (const auto& rt : ratchets) {
        if (seen_fns.insert(rt.logical_symbol).second) {
            ordered_fns.push_back(rt.logical_symbol);
        }
    }

    std::vector<std::string> violations;
    for (const auto& rt : ratchets) {
        if (!obs::hygiene::target_matches_arch_predicate(target_triple, rt.arch_predicate)) {
            continue;
        }
        const auto sum = summarize_function(rt.logical_symbol);
        if (rt.expect_vectorized && !sum.loop_vectorized) {
            violations.push_back("E_PERF_RATCHET_VECTORIZE:" + rt.logical_symbol);
        }
        if (sum.register_spills > rt.max_register_spills) {
            violations.push_back("E_PERF_RATCHET_SPILLS:" + rt.logical_symbol);
        }
    }

    std::ostringstream oss;
    oss << "{\"functions\":[";
    for (size_t i = 0; i < ordered_fns.size(); ++i) {
        if (i > 0) oss << ',';
        const auto sum = summarize_function(ordered_fns[i]);
        oss << "{\"symbol\":\"" << esc(sum.function_symbol) << "\","
            << "\"vectorized\":" << (sum.loop_vectorized ? "true" : "false") << ","
            << "\"blocking_line\":" << sum.vector_blocking_line << ","
            << "\"inlined_calls\":" << sum.inlined_calls << ","
            << "\"missed_inline_calls\":" << sum.missed_inline_calls << ","
            << "\"coro_frame_bytes\":" << sum.coro_frame_bytes;
        if (!sum.vector_missed_reason.empty()) {
            oss << ",\"missed_reason\":\"" << esc(sum.vector_missed_reason.substr(0, 120)) << "\"";
        }
        oss << "}";
    }
    oss << "],\"perf_ratchet_violations\":[";
    for (size_t i = 0; i < violations.size(); ++i) {
        if (i > 0) oss << ',';
        oss << "\"" << esc(violations[i]) << "\"";
    }
    oss << "]}";

    std::string res = oss.str();
    if (res.size() > max_json_bytes) {
        // Hard budget guard (`<= 4 KiB` per RFC-0016 §4.2): emit compact summary header + violations.
        std::ostringstream fallback;
        fallback << "{\"truncated\":true,\"perf_ratchet_violations\":[";
        for (size_t i = 0; i < violations.size(); ++i) {
            if (i > 0) fallback << ',';
            fallback << "\"" << esc(violations[i]) << "\"";
        }
        fallback << "]}";
        return fallback.str();
    }
    return res;
}

inline void KeelInstRewriter::replace_preserving_debugloc(
    llvm::Instruction& orig_inst,
    llvm::Instruction& replacement_inst) {
    replacement_inst.setDebugLoc(orig_inst.getDebugLoc());
    orig_inst.replaceAllUsesWith(&replacement_inst);
    orig_inst.eraseFromParent();
}

inline void KeelInstRewriter::assign_merged_branch_debugloc(
    llvm::Instruction& merged_inst,
    const llvm::DebugLoc& loc_a,
    const llvm::DebugLoc& loc_b) {
    merged_inst.setDebugLoc(llvm::DebugLoc::getMergedLocation(loc_a, loc_b));
}

inline void KeelInstRewriter::assign_hoisted_preheader_debugloc(
    llvm::Instruction& hoisted_inst,
    const llvm::DebugLoc& loop_header_loc) {
    if (!loop_header_loc) {
        return;
    }
    const llvm::DILocation* di = loop_header_loc.get();
    if (di == nullptr) {
        return;
    }
    auto* col0 = llvm::DILocation::get(
        hoisted_inst.getContext(),
        di->getLine(),
        /*Column=*/0,
        di->getScope(),
        di->getInlinedAt());
    hoisted_inst.setDebugLoc(llvm::DebugLoc(col0));
}

inline DebugLocAuditReport audit_function_debugloc_preservation(const llvm::Function& fn) {
    DebugLocAuditReport report{};
    if (fn.isDeclaration() || fn.getSubprogram() == nullptr) {
        return report;
    }
    for (const llvm::BasicBlock& bb : fn) {
        for (const llvm::Instruction& inst : bb) {
            // Entry `alloca` and `phi` nodes may legitimately omit line numbers in LLVM IR.
            if (llvm::isa<llvm::AllocaInst>(&inst) || llvm::isa<llvm::PHINode>(&inst)) {
                continue;
            }
            ++report.total_checked_instructions;
            if (!inst.getDebugLoc()) {
                ++report.dropped_debugloc_count;
                report.offending_opcodes.emplace_back(inst.getOpcodeName());
            }
        }
    }
    return report;
}

} // namespace keel::codegen::remarks

#endif // KEEL_LLVM_REMARKS_BOLT_INC_INCLUDED
