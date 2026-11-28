#pragma once

#include "keelc_client.hpp"

#if __has_include("view_hir_lowerer.hpp")
#include "view_hir_lowerer.hpp"
#else
#include "keel/view_backend/view_hir.hpp"

// The lowerer owns these declarations once its headers are available.
namespace keel::ui_tool {
struct Diagnostic {
    std::string code, message, file;
    uint32_t line = 0, col = 0, end_line = 0, end_col = 0;
    std::string severity = "error";
};
struct StateCatalogResult {
    std::string schemas_json, catalog_jsonl;
    uint64_t state_layout_fingerprint = 0;
    uint32_t target_abi_id = 0;
    std::vector<Diagnostic> diagnostics;
};
struct LowerOptions { bool emit_state_schemas = true; bool check_policy = true; };
struct LowerResult {
    std::vector<keel::view_backend::ViewHirUnit> views;
    std::string view_hir_jsonl;
    StateCatalogResult state_catalog;
    std::vector<Diagnostic> diagnostics;
    bool ok() const { return diagnostics.empty(); }
};
LowerResult lower_analysis_json(std::string_view analysis_json, const LowerOptions& opts = {});
LowerResult lower_analysis_file(const std::filesystem::path& analysis_path, const LowerOptions& opts = {});
} // namespace keel::ui_tool
#endif

namespace keel::ui_tool {

int run_check(const KeelcClient& client, const Arguments& args);
int run_build(const KeelcClient& client, const Arguments& args, const std::filesystem::path& tool_directory);
std::filesystem::path resume_loader(const KeelcClient& client);

} // namespace keel::ui_tool
