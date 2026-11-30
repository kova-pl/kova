#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <string_view>
#include <vector>

#include "keel/obs/profile_hygiene.hpp"

#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/DebugLoc.h>
#include <llvm/IR/DiagnosticHandler.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/Instruction.h>
#include <llvm/IR/LLVMContext.h>

namespace keel::codegen::remarks {

enum class RemarkOutcomeKind : uint8_t {
    Passed = 0,
    Missed = 1,
    Analysis = 2
};

struct AggregatedSiteRemark {
    std::string site_id; // Virtualized `pkg/path.keel:line:col`
    std::string function_symbol;
    std::string pass_channel;
    std::string remark_name;
    RemarkOutcomeKind outcome = RemarkOutcomeKind::Analysis;
    std::string message;
};

struct FunctionAgentRemarksSummary {
    std::string function_symbol;
    bool loop_vectorized = false;
    std::string vector_missed_reason{};
    uint32_t vector_blocking_line = 0;
    uint32_t inlined_calls = 0;
    uint32_t missed_inline_calls = 0;
    uint64_t coro_frame_bytes = 0;
    uint32_t register_spills = 0;
    uint32_t register_reloads = 0;
    std::vector<AggregatedSiteRemark> top_remarks{};
};

// Zero-overhead when unattached; when attached to an `LLVMContext` for `keelc inspect remarks --json`
// or `compiler.inspect_remarks`, subclasses `llvm::DiagnosticHandler` to enable and filter the 7 core
// Keel remark channels in memory (RFC-0016 §6.1).
class ScopedAgentRemarkCollector {
public:
    explicit ScopedAgentRemarkCollector(
        llvm::LLVMContext& ctx,
        std::string_view function_filter = "",
        size_t max_remarks = 32);
    ~ScopedAgentRemarkCollector();

    ScopedAgentRemarkCollector(const ScopedAgentRemarkCollector&) = delete;
    ScopedAgentRemarkCollector& operator=(const ScopedAgentRemarkCollector&) = delete;

    [[nodiscard]] const std::vector<AggregatedSiteRemark>& captured_remarks() const noexcept {
        return remarks_;
    }

    [[nodiscard]] FunctionAgentRemarksSummary summarize_function(
        std::string_view function_symbol,
        uint64_t coro_frame_bytes = 0) const;

    // Renders compact (`<= 4 KiB`) high-SNR JSON for AI Agents & `keelc inspect remarks --json`,
    // including any `@expect_vectorized` / spill ratchet violations.
    [[nodiscard]] std::string render_agent_remarks_json(
        std::string_view target_triple,
        const std::vector<obs::hygiene::PerfRatchetContract>& ratchets = {},
        size_t max_json_bytes = 4096) const;

    static bool is_tracked_channel(llvm::StringRef pass_name) noexcept;

private:
    friend struct KeelRemarkDiagHandler;
    void record_diagnostic(const llvm::DiagnosticInfo& di);

    llvm::LLVMContext& ctx_;
    std::unique_ptr<llvm::DiagnosticHandler> prev_handler_;
    std::string fn_filter_;
    size_t max_remarks_;
    std::vector<AggregatedSiteRemark> remarks_{};
};

// `KeelInstRewriter`: mandatory wrapper preventing accidental `DebugLoc` drops across custom passes
// (`ProveIntegerChecksPass`, `HoistContextLookupPass`, `SelectedAggregateCallPass`, RFC-0016 §6.2).
struct KeelInstRewriter {
    // 1-to-1 instruction replacement: strictly inherits original `DebugLoc`.
    static void replace_preserving_debugloc(llvm::Instruction& orig_inst, llvm::Instruction& replacement_inst);

    // Cross-branch instruction fold: merges locations via `llvm::DebugLoc::getMergedLocation` (preserving
    // implicit metadata or zeroing conflicting lines rather than attributing bogus jump lines).
    static void assign_merged_branch_debugloc(
        llvm::Instruction& merged_inst,
        const llvm::DebugLoc& loc_a,
        const llvm::DebugLoc& loc_b);

    // Preheader hoist (`HoistContextLookupPass`): binds to loop header line with column 0 per SamplePGO spec.
    static void assign_hoisted_preheader_debugloc(
        llvm::Instruction& hoisted_inst,
        const llvm::DebugLoc& loop_header_loc);
};

struct DebugLocAuditReport {
    uint32_t total_checked_instructions = 0;
    uint32_t dropped_debugloc_count = 0;
    std::vector<std::string> offending_opcodes{};
};

// Audits a DWARF-annotated function (`fn.getSubprogram() != nullptr`) to assert 0 dropped source locations.
[[nodiscard]] DebugLocAuditReport audit_function_debugloc_preservation(const llvm::Function& fn);

} // namespace keel::codegen::remarks
