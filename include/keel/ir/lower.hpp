#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/ir/ir.hpp"
#include "keel/sema/checker.hpp"

namespace keel::ir {

class Lowerer {
public:
    Lowerer(const AstContext& ast, const sema::SemaResult& sema)
        : ast_(ast), sema_(sema) {}

    [[nodiscard]] IrModule lower(const FileAst& file);

private:
    const AstContext& ast_;
    const sema::SemaResult& sema_;
    // Stack of deferred AST expressions per lexical block (emitted LIFO on block exit / return)
    std::vector<std::vector<ExprId>> defer_scopes_;
    int tmp_counter_ = 0;

    std::string fresh_tmp(std::string_view prefix);
    IrFunction lower_fn(const FnDecl& fn);
    std::vector<IrStmtPtr> lower_block_stmts(const BlockExpr& blk, bool is_fn_root);
    void lower_stmt(StmtId id, std::vector<IrStmtPtr>& out);
    IrExprPtr lower_expr(ExprId id);
    void emit_defers(size_t from_scope_idx, std::vector<IrStmtPtr>& out);
};

}  // namespace keel::ir
