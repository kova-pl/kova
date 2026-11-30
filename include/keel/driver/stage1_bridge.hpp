#pragma once

#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

extern "C" {

using keel_stage1_analyze_fn = const char* (*)(const char* entry_path,
                                               int64_t overlay_handle,
                                               int64_t flags);
using keel_stage1_format_fn = const char* (*)(const char* path, const char* content);

void keel_host_register_stage1_analyzer(keel_stage1_analyze_fn fn);
int64_t keel_host_overlay_has(int64_t overlay_handle, const char* path);
const char* keel_host_overlay_read(int64_t overlay_handle, const char* path);
const char* keel_host_analyze_with_stage1_json(const char* entry_path,
                                               int64_t overlay_handle,
                                               int64_t include_lints);

}  // extern "C"

namespace keel::driver {

inline constexpr int64_t kStage1AnalyzeLints = 1;
inline constexpr int64_t kStage1AnalyzeCheckOnly = 2;

using SourceOverlay = std::unordered_map<std::string, std::string>;

struct Stage1Import {
    std::string path;
    std::string alias;
    std::string file;
    std::string resolved_path;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    bool is_lazy = false;
};

struct Stage1File {
    std::string path;
    std::string package;
    std::string module_doc;
    std::vector<std::string> import_names;
    std::vector<Stage1Import> imports;
};

struct Stage1Symbol {
    std::string kind;
    std::string name;
    std::string qualified_name;
    std::string owner;
    std::string signature;
    std::string type;
    std::string doc;
    std::string deprecated;
    bool is_pub = false;
    std::vector<std::string> effects;
    std::string file;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    int end_line = 0;
    int end_col = 0;
};

struct Stage1Reference {
    std::string name;
    std::string file;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    std::string target_file;
    int64_t target_offset = 0;
    int target_line = 0;
    int target_col = 0;
    std::string target_name;
    std::string target_kind;
    std::string type;
    std::string access_kind;
    std::string enclosing_symbol;
};

struct Stage1Diagnostic {
    std::string code;
    std::string severity;
    std::string message;
    std::string hint;
    std::string file;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    int end_line = 0;
    int end_col = 0;
};

struct Stage1Lint {
    std::string rule;
    std::string code;
    std::string severity;
    std::string message;
    std::string file;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    int end_line = 0;
    int end_col = 0;
    std::string fix_title;
    int64_t fix_start = 0;
    int64_t fix_end = 0;
    std::string fix_replacement;
};

struct Stage1HoleBinding {
    std::string expr;
    std::string type;
    bool is_mut = false;
    bool compatible = false;
};

struct Stage1TypedHole {
    std::string name;
    std::string file;
    int64_t offset = 0;
    int64_t length = 0;
    int line = 0;
    int col = 0;
    std::string expected_type;
    std::string enclosing_symbol;
    std::vector<std::string> required_effects;
    std::vector<Stage1HoleBinding> in_scope;
};

struct Stage1CheckResult {
    std::vector<std::string> dependency_files;
    std::vector<Stage1TypedHole> typed_holes;
    std::vector<Stage1Diagnostic> diagnostics;
    std::vector<Stage1Lint> lints;
};

struct Stage1Call {
    std::string caller;
    std::string callee;
    std::string kind;
    int line = 0;
};

struct Stage1ContextUse {
    std::string function;
    std::string slot;
    std::string operation;
    std::string manager;
};

struct Stage1Allocation {
    int line = 0;
    std::string kind;
    bool in_loop = false;
    bool managed = false;
};

struct Stage1Effects {
    std::string function;
    bool may_allocate = false;
    bool may_suspend = false;
    bool has_side_effects = false;
    bool evacuates = false;
    bool may_cold_err = false;
    std::vector<Stage1Allocation> allocations;
};

struct Stage1ManagerNode {
    std::string id;
    std::string function;
    std::string kind;
    std::string name;
};

struct Stage1ManagerEdge {
    std::string from;
    std::string to;
    std::string function;
    std::string kind;
    std::string field;
};

struct Stage1ManagerGraph {
    std::vector<Stage1ManagerNode> nodes;
    std::vector<Stage1ManagerEdge> edges;
};

struct Stage1Snapshot {
    int64_t schema_version = 0;
    std::vector<Stage1File> files;
    std::vector<Stage1Symbol> symbols;
    std::vector<Stage1Reference> references;
    std::vector<Stage1TypedHole> typed_holes;
    std::vector<Stage1Diagnostic> diagnostics;
    std::vector<Stage1Lint> lints;
    bool has_body_facts = false;
    bool has_partial_body_facts = false;
    std::vector<Stage1Call> call_graph;
    std::vector<Stage1ContextUse> context_uses;
    Stage1ManagerGraph mgr_graph;
    std::vector<Stage1Effects> inferred_effects;
    std::vector<Stage1Call> partial_call_graph;
    std::vector<Stage1ContextUse> partial_context_uses;
    Stage1ManagerGraph partial_mgr_graph;
    std::vector<Stage1Effects> partial_inferred_effects;
    // Retain the complete sidecar records for consumers that forward JSON.
    std::string body_json_fields;
};

struct Stage1FormatResult {
    bool ok = false;
    std::string output;
    std::string error;
};

// Throws std::runtime_error for malformed snapshots or missing required body facts.
[[nodiscard]] std::optional<Stage1Snapshot> parse_stage1_snapshot(std::string_view text);

[[nodiscard]] bool has_stage1_analyzer();
[[nodiscard]] std::string_view stage1_analysis_error();
[[nodiscard]] bool has_stage1_formatter();

[[nodiscard]] Stage1FormatResult format_with_stage1(const std::string& path,
                                                    const std::string& content);

[[nodiscard]] std::optional<Stage1CheckResult> check_with_stage1(
    const std::string& entry_path,
    const SourceOverlay* overlay = nullptr,
    bool include_lints = false,
    bool collect_dependencies = false);

[[nodiscard]] std::optional<Stage1Snapshot> analyze_with_stage1(
    const std::string& entry_path,
    const SourceOverlay* overlay = nullptr,
    bool include_lints = true);
[[nodiscard]] std::string raw_stage1_snapshot(const std::string& entry_path,
    const SourceOverlay* source = nullptr, bool include_lints = false);

struct Stage1WorkspaceCacheStats {
    uint64_t memory_hits = 0;
    uint64_t shared_disk_hits = 0;
    uint64_t misses = 0;
    std::string last_fingerprint;
};

[[nodiscard]] std::shared_ptr<const Stage1Snapshot> analyze_with_stage1_shared(
    const std::string& entry_path,
    const SourceOverlay* overlay = nullptr,
    bool include_lints = true);

[[nodiscard]] Stage1WorkspaceCacheStats stage1_workspace_cache_stats();
void clear_stage1_workspace_cache();

}  // namespace keel::driver
