#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/ir/ir.hpp"
#include "keel/sema/checker.hpp"

#include <variant>

namespace keel::ir {

class Lowerer {
public:
    Lowerer(const AstContext& ast, const sema::SemaResult& sema)
        : ast_(ast), sema_(sema) {}

    [[nodiscard]] IrModule lower(const FileAst& file);

private:
    const AstContext& ast_;
    const sema::SemaResult& sema_;
    std::string current_mono_fn_;
    std::string current_pkg_;
    sema::SemTypeId current_fn_ret_ = sema::kInvalidType;
    size_t return_scope_base_ = 0;
    std::vector<IrFunction> outlined_functions_;

    struct DeferCleanup { std::string name; bool error_only = false; };
    struct ContextPopCleanup { uint64_t type_id = 0; };
    struct MemPopCleanup {};
    using CleanupItem = std::variant<DeferCleanup, ContextPopCleanup, MemPopCleanup>;

    std::vector<std::vector<CleanupItem>> cleanup_scopes_;
    int tmp_counter_ = 0;
    const std::unordered_map<uint32_t, sema::SemTypeId>* expr_type_overrides_ = nullptr;

    std::string fresh_tmp(std::string_view prefix);
    IrFunction lower_fn(const FnDecl& fn, const std::string& mangled_name,
                        const std::vector<sema::SemTypeId>& param_types, sema::SemTypeId ret_type,
                        bool place_entry = false);
    IrExprPtr lower_direct_call(ExprId id, sema::SemTypeId type, std::string target,
                                std::vector<IrExprPtr> args);
    std::vector<IrStmtPtr> lower_block_stmts(const BlockExpr& blk, bool is_fn_root);
    void lower_stmt(StmtId id, std::vector<IrStmtPtr>& out);
    sema::SemTypeId type_of(ExprId id) const;
    IrExprPtr lower_expr(ExprId id);
    IrExprPtr lower_spawn(ExprId receiver, const sema::SpawnClosureInfo& info, sema::SemTypeId type);
    IrExprPtr lower_isolate(const sema::IsolateInfo& info, sema::SemTypeId type);
    std::vector<IrStmtPtr> lower_outlined_body(ExprId body, sema::SemTypeId type);
    IrExprPtr lower_island_call(ExprId id, const sema::IslandCall& call, sema::SemTypeId type);
    IrExprPtr island_handle(ExprId island);
    IrExprPtr maybe_widen_result(IrExprPtr expr, sema::SemTypeId target_type);
    IrExprPtr maybe_coerce_dyn(IrExprPtr expr, sema::SemTypeId target_type);
    void emit_cleanups(size_t from_scope_idx, std::vector<IrStmtPtr>& out,
                       const std::string& result = {}, bool error = false);
    std::vector<IrStmtPtr> snapshot_cleanups(size_t from_scope_idx);
};

}  // namespace keel::ir
