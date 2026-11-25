#pragma once

#include "keel/common/diag.hpp"
#include "keel/frontend/ast.hpp"

#include <cstdint>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <variant>
#include <vector>

namespace keel::comptime {

struct ComptimeConfig {
    std::string target_os = "linux";
    std::string target_arch = "x86_64";
    std::unordered_set<std::string> enabled_previews;
    uint64_t max_steps = 10000;
    uint32_t max_depth = 64;
};

using ComptimeValue = std::variant<std::monostate, int64_t, bool, std::string, std::vector<std::string>>;

// Runs the 4-stage annotation pipeline (@cfg -> @preview -> builtin validation -> derive)
// and evaluates bounded `comptime fn` declarations.
class ComptimeEngine {
public:
    ComptimeEngine(const AstContext& ast, DiagEngine& diag, ComptimeConfig cfg = {})
        : ast_(ast), diag_(diag), cfg_(std::move(cfg)) {}

    // Filters @cfg, checks @preview (E0230) and unknown annotations (E0231).
    void run_annotation_pipeline(FileAst& file);

    // Evaluates a `comptime fn` with step budget (E0234), div-by-zero (E0232), and overflow (E0233) checks.
    [[nodiscard]] ComptimeValue eval_fn(const FileAst& file, const std::string& fn_name,
                                        const std::vector<ComptimeValue>& args = {});

    // Reflection helper: returns field names of a declared struct (`meta.fields[T]`).
    [[nodiscard]] std::vector<std::string> meta_fields(const FileAst& file, const std::string& struct_name) const;

    // Safe reflection builder (`meta.builder[T]`): tracks exactly-once field initialization.
    struct MetaBuilder {
        std::string struct_name;
        std::vector<std::string> required_fields;
        std::unordered_set<std::string> initialized_fields;

        bool set_field(const std::string& name, std::string& err);
        [[nodiscard]] bool finish(std::string& err) const;
    };

    [[nodiscard]] MetaBuilder make_builder(const FileAst& file, const std::string& struct_name) const;

    // Expands `@derive(copy_from)` into canonical Keel source for `impl T { pub fn copy_from(self) T }`.
    [[nodiscard]] std::string expand_derive_copy_from(const FileAst& file, const std::string& struct_name) const;

    // Static SQL fragment helper: validates identifier safety and generates `SELECT ... FROM table`.
    [[nodiscard]] static bool validate_sql_identifier(std::string_view ident) noexcept;
    [[nodiscard]] std::string build_static_sql_select(const FileAst& file, const std::string& struct_name,
                                                      std::string_view table_name, std::string& err) const;

private:
    const AstContext& ast_;
    DiagEngine& diag_;
    ComptimeConfig cfg_;
    uint64_t steps_ = 0;

    bool check_step(Span span);
    ComptimeValue eval_expr(ExprId id, std::unordered_map<std::string, ComptimeValue>& env,
                            bool& returned, ComptimeValue& ret_val, uint32_t depth);
    void eval_stmt(StmtId id, std::unordered_map<std::string, ComptimeValue>& env,
                   bool& returned, ComptimeValue& ret_val, uint32_t depth);
};

}  // namespace keel::comptime
