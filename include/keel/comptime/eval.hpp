#pragma once

#include "keel/common/diag.hpp"
#include "keel/common/target.hpp"
#include "keel/frontend/ast.hpp"

#include <cstdint>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <variant>
#include <vector>

namespace keel::comptime {

struct ComptimeConfig {
    std::string target_os = std::string(native_target_os);
    std::string target_arch = std::string(native_target_arch);
    uint32_t pointer_width = native_pointer_width;
    std::unordered_set<std::string> enabled_previews;
    uint64_t max_steps = 1'000'000;
    uint32_t max_depth = 64;
};

using ComptimeValue = ConstantValue;

// Prepares active annotations and evaluates bounded `comptime fn` declarations.
class ComptimeEngine {
public:
    ComptimeEngine(AstContext& ast, DiagEngine& diag, ComptimeConfig cfg = {})
        : ast_(ast), diag_(diag), cfg_(std::move(cfg)) {}

    // Prunes inactive declarations, registers user schemas, and validates active annotations.
    void run_annotation_pipeline(FileAst& file);

    // Evaluates a `comptime fn` with resource and arithmetic checks.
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
    AstContext& ast_;
    DiagEngine& diag_;
    ComptimeConfig cfg_;

};

}  // namespace keel::comptime
