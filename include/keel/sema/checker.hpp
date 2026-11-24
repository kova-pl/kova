#pragma once

#include "keel/common/diag.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/sema/symbol.hpp"
#include "keel/sema/type.hpp"

#include <unordered_map>

namespace keel::sema {

struct SemaResult {
    TypePool types;
    SymbolTable symbols;
    std::unordered_map<uint32_t, SemTypeId> expr_types;
    std::unordered_map<uint32_t, SemTypeId> decl_ret_types;

    [[nodiscard]] SemTypeId type_of(ExprId id) const noexcept {
        if (!id.valid()) return types.void_type();
        if (auto it = expr_types.find(id.index); it != expr_types.end()) {
            return it->second;
        }
        return types.unknown_type();
    }
};

class Checker {
public:
    Checker(const AstContext& ast, DiagEngine& diag) : ast_(ast), diag_(diag) {}

    [[nodiscard]] SemaResult check(const FileAst& file);

private:
    const AstContext& ast_;
    DiagEngine& diag_;
    SemaResult res_;
    SemTypeId current_fn_ret_ = kInvalidType;

    void register_builtins();
    void collect_decls(const FileAst& file);
    void check_fn_body(const FnDecl& fn);

    SemTypeId resolve_type(TypeId id);
    SemTypeId check_expr(ExprId id, SemTypeId expected = kInvalidType);
    void check_stmt(StmtId id);
    bool is_lvalue_mutable(ExprId id, Span span);
};

}  // namespace keel::sema
