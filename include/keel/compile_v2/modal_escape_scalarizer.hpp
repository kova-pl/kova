#pragma once

#include <cstdint>
#include <span>
#include <string>
#include <vector>

namespace keel::compile_v2 {

enum class HirModalOp : uint8_t {
    AllocArenaObj = 0,
    FieldStore = 1,
    FieldLoad = 2,
    AliasCopy = 3,
    CallNoCapture = 4,
    CallOpaqueEscape = 5,
    StoreOuterRegion = 6,
    SuspendPoint = 7,
    CallMaySuspend = 8,
    ReturnScalar = 9,
    ReturnArenaPtr = 10,
};

enum EscapeReasonBits : uint32_t {
    kEscapeNone = 0U,
    kEscapesViaReturn = 1U << 0,
    kEscapesViaOuterStore = 1U << 1,
    kEscapesViaOpaqueCall = 1U << 2,
    kCrossesMaySuspend = 1U << 3,
    kExceedsStackBudget = 1U << 4,
};

enum class LoweringDecision : uint8_t {
    ScalarizeToSsa = 0,
    PromoteToStackAlloca = 1,
    KeepHeapArena = 2,
};

struct HirModalInst {
    HirModalOp op = HirModalOp::AllocArenaObj;
    uint32_t dst_val = 0;
    uint32_t src_val = 0;
    uint32_t byte_size = 0;
    bool fixed_scalar_fields = true;
};

struct AllocAnalysisResult {
    uint32_t alloc_val_id = 0;
    uint32_t def_inst_idx = 0;
    uint32_t last_use_inst_idx = 0;
    uint32_t escape_bits = kEscapeNone;
    LoweringDecision decision = LoweringDecision::KeepHeapArena;
};

struct FunctionModalReport {
    std::vector<AllocAnalysisResult> allocations;
    uint32_t scalarized_count = 0;
    uint32_t stack_alloca_count = 0;
    uint32_t kept_heap_arena_count = 0;
    bool can_elide_arena_scope = false;
};

class ModalEscapeScalarizer {
public:
    static constexpr uint32_t kMaxSsaScalarBytes = 64;
    static constexpr uint32_t kMaxStackAllocaBytes = 1024;
    static constexpr uint32_t kInvalidAllocIdx = 0xFFFFFFFFU;

    [[nodiscard]] static FunctionModalReport analyze_function(
        std::span<const HirModalInst> insts,
        uint32_t max_ssa_val_id) {
        FunctionModalReport report{};
        const size_t n = insts.size();
        std::vector<uint32_t> val_to_alloc(static_cast<size_t>(max_ssa_val_id) + 2U, kInvalidAllocIdx);
        std::vector<uint32_t> suspend_prefix(n + 1U, 0U);

        // Single O(N) pass: build suspend prefix sum, track transitive aliases, lifespans, and escape sinks
        for (size_t i = 0; i < n; ++i) {
            const auto& ins = insts[i];
            const bool is_suspend =
                (ins.op == HirModalOp::SuspendPoint || ins.op == HirModalOp::CallMaySuspend);
            suspend_prefix[i + 1U] = suspend_prefix[i] + (is_suspend ? 1U : 0U);

            switch (ins.op) {
                case HirModalOp::AllocArenaObj: {
                    const auto aidx = static_cast<uint32_t>(report.allocations.size());
                    AllocAnalysisResult rec{};
                    rec.alloc_val_id = ins.dst_val;
                    rec.def_inst_idx = static_cast<uint32_t>(i);
                    rec.last_use_inst_idx = static_cast<uint32_t>(i);
                    if (ins.byte_size > kMaxStackAllocaBytes) {
                        rec.escape_bits |= kExceedsStackBudget;
                    }
                    report.allocations.push_back(rec);
                    if (ins.dst_val < val_to_alloc.size()) {
                        val_to_alloc[ins.dst_val] = aidx;
                    }
                    break;
                }
                case HirModalOp::AliasCopy: {
                    if (ins.src_val < val_to_alloc.size()) {
                        const uint32_t aidx = val_to_alloc[ins.src_val];
                        if (aidx != kInvalidAllocIdx) {
                            report.allocations[aidx].last_use_inst_idx = static_cast<uint32_t>(i);
                            if (ins.dst_val < val_to_alloc.size()) {
                                val_to_alloc[ins.dst_val] = aidx;
                            }
                        }
                    }
                    break;
                }
                case HirModalOp::FieldStore:
                case HirModalOp::FieldLoad:
                case HirModalOp::CallNoCapture: {
                    touch_use(report, val_to_alloc, ins.src_val, static_cast<uint32_t>(i));
                    break;
                }
                case HirModalOp::CallOpaqueEscape: {
                    mark_escape(report, val_to_alloc, ins.src_val, static_cast<uint32_t>(i), kEscapesViaOpaqueCall);
                    break;
                }
                case HirModalOp::StoreOuterRegion: {
                    mark_escape(report, val_to_alloc, ins.src_val, static_cast<uint32_t>(i), kEscapesViaOuterStore);
                    break;
                }
                case HirModalOp::ReturnArenaPtr: {
                    mark_escape(report, val_to_alloc, ins.src_val, static_cast<uint32_t>(i), kEscapesViaReturn);
                    break;
                }
                case HirModalOp::SuspendPoint:
                case HirModalOp::CallMaySuspend:
                case HirModalOp::ReturnScalar:
                    break;
            }
        }

        // O(A) classification with O(1) prefix-sum suspension-crossing check
        for (size_t a = 0; a < report.allocations.size(); ++a) {
            auto& rec = report.allocations[a];
            const auto& def_inst = insts[rec.def_inst_idx];
            if (suspend_prefix[rec.last_use_inst_idx + 1U] > suspend_prefix[rec.def_inst_idx + 1U]) {
                rec.escape_bits |= kCrossesMaySuspend;
            }

            if (rec.escape_bits == kEscapeNone) {
                if (def_inst.fixed_scalar_fields && def_inst.byte_size <= kMaxSsaScalarBytes) {
                    rec.decision = LoweringDecision::ScalarizeToSsa;
                    ++report.scalarized_count;
                } else {
                    rec.decision = LoweringDecision::PromoteToStackAlloca;
                    ++report.stack_alloca_count;
                }
            } else {
                rec.decision = LoweringDecision::KeepHeapArena;
                ++report.kept_heap_arena_count;
            }
        }

        report.can_elide_arena_scope =
            !report.allocations.empty() && (report.kept_heap_arena_count == 0U);
        return report;
    }

private:
    static void touch_use(
        FunctionModalReport& rep,
        const std::vector<uint32_t>& map,
        uint32_t val,
        uint32_t inst_idx) {
        if (val < map.size() && map[val] != kInvalidAllocIdx) {
            rep.allocations[map[val]].last_use_inst_idx = inst_idx;
        }
    }

    static void mark_escape(
        FunctionModalReport& rep,
        const std::vector<uint32_t>& map,
        uint32_t val,
        uint32_t inst_idx,
        uint32_t bit) {
        if (val < map.size() && map[val] != kInvalidAllocIdx) {
            auto& rec = rep.allocations[map[val]];
            rec.last_use_inst_idx = inst_idx;
            rec.escape_bits |= bit;
        }
    }
};

}  // namespace keel::compile_v2
