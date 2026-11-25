#pragma once

#include "keel/common/diag.hpp"
#include "keel/ir/ir.hpp"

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

class TirAnalyzer {
public:
    explicit TirAnalyzer(DiagEngine& diag) : diag_(diag) {}

    // Runs Last-Use Analysis, local sub_mgr escape check (E0240), and provenance mgr-graph + @mgr_policy check (E0241).
    [[nodiscard]] TirAnalysisResult analyze(const IrModule& mod, const MgrPolicy& policy = {});

private:
    DiagEngine& diag_;
};

}  // namespace keel::ir
