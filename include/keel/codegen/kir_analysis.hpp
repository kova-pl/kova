#pragma once

#include "keel/common/diag.hpp"
#include "keel/kir/ir.hpp"

#include <cstdint>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::ir {

struct MgrHoldEdge {
    std::string holder_role;  // e.g. "Global", "ConnPool"
    std::string target_role;  // e.g. "Request"
    std::string fn_name;
    std::string field_name;
    bool is_unknown = false;
    std::string assignment_chain{};
};

struct MgrGraph {
    std::vector<MgrHoldEdge> edges;

    [[nodiscard]] std::string to_json() const;
    [[nodiscard]] std::string to_mermaid() const;
    [[nodiscard]] std::string to_dot() const;
};

struct MgrPolicy {
    // Ordered from longest-lived (index 0) to shortest-lived (index N-1), e.g. ["Global", "ConnPool", "Request"]
    std::vector<std::string> lifetime_order;
};

using TirBlockId = uint32_t;
using TirValueId = uint32_t;

struct TirCfgBlock {
    TirBlockId id = 0;
    std::string label;
    std::vector<TirValueId> ops;
    std::vector<TirBlockId> succs;
};

struct TirCfgFunc {
    std::string fn_name;
    std::vector<TirCfgBlock> blocks;
};

struct TirAnalysisResult {
    std::vector<TirCfgFunc> cfgs;
    std::unordered_set<std::string> last_use_vars;
    MgrGraph mgr_graph;
};

// Final reads eligible for storage reuse. The expressions belong to the input module.
using TirLastUses = std::unordered_set<const IrExpr*>;
[[nodiscard]] TirLastUses analyze_last_uses(const IrFunction& fn);
struct CleanupCaptures {
    std::unordered_set<std::string> locals;
    std::unordered_set<std::string> nodes;
};
[[nodiscard]] CleanupCaptures analyze_cleanup_captures(const IrExpr& body);

struct FunctionReferences {
    std::unordered_set<std::string> symbols;
    std::unordered_set<std::string> vtables;
};
[[nodiscard]] FunctionReferences function_references(const IrFunction& fn);

class TirAnalyzer {
public:
    explicit TirAnalyzer(DiagEngine& diag) : diag_(diag) {}

    // Runs Last-Use Analysis, local sub_mgr escape check (E0240), and provenance mgr-graph + @mgr_policy check (E0241).
    [[nodiscard]] TirAnalysisResult analyze(const IrModule& mod, const MgrPolicy& policy = {});

private:
    DiagEngine& diag_;
};


struct ContextDevirtSummary {
    // Whole-program Types(trait): maps trait_name -> set of concrete struct names coerced to `dyn Trait`
    std::unordered_map<std::string, std::unordered_set<std::string>> trait_bound_types;
    // Closed-world monomorphic traits (|Types(trait)| == 1): trait_name -> unique concrete struct name
    std::unordered_map<std::string, std::string> monomorphic_targets;
    bool has_local_mem_override = false;
    uint32_t dyn_call_sites = 0;
    bool closed_world = false;  // Context bindings are closed across the entire module.
    bool open_world = false;    // Other packages can extend the set of implementations.
    std::unordered_map<uint64_t, std::unordered_set<std::string>> slot_bound_types;
    std::unordered_map<std::string, std::unordered_set<uint64_t>> override_masks;
    std::unordered_set<uint64_t> read_slots;
    std::unordered_set<const IrExpr*> absent_reads;
    std::unordered_set<const IrExpr*> lexical_load_reads;
    std::unordered_map<const IrExpr*, std::string> direct_call_targets;
};

[[nodiscard]] std::optional<uint64_t> context_slot_id(const IrContextGet& get, const kir::TypePool& types);

// Universal Context / Trait Slot Devirtualization Analysis Pass (closed-world Release AOT).
[[nodiscard]] ContextDevirtSummary analyze_context_devirt(
    const IrModule& mod, bool open_world = false,
    const std::unordered_set<std::string>& private_traits = {});

}  // namespace keel::ir
