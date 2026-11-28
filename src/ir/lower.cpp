#include "keel/ir/lower.hpp"
#include "keel/ir/templates.hpp"
#include "keel/frontend/literals.hpp"
#include "keel/sema/annotation.hpp"

#include <bit>
#include <cstdlib>

namespace keel::ir {

namespace {

bool lower_lifetime_order(const AstContext& ast, const ExprNode* node, std::vector<std::string>& roles) {
    if (const auto role = sema::annotation_word(node); !role.empty()) {
        roles.emplace_back(role);
        return true;
    }
    const auto* binary = node ? std::get_if<BinaryExpr>(&node->kind) : nullptr;
    return binary && binary->op == TokenKind::Gt &&
           lower_lifetime_order(ast, &ast.exprs.get(binary->lhs.index), roles) &&
           lower_lifetime_order(ast, &ast.exprs.get(binary->rhs.index), roles);
}

std::string using_cleanup(StmtId binding) {
    return "$using." + std::to_string(binding.index);
}

}  // namespace

std::string Lowerer::fresh_tmp(std::string_view prefix) {
    return std::string(prefix) + "_" + std::to_string(++tmp_counter_);
}


IrExprPtr Lowerer::maybe_coerce_dyn(IrExprPtr expr, sema::SemTypeId target_type) {
    if (!expr || expr->type == sema_.types.void_type()) return expr;
    if (!sema_.types.is_dyn_trait(target_type)) {
        const auto numeric = [&](sema::SemTypeId type) {
            return sema_.types.is_int(type) || sema_.types.is_float(type);
        };
        if (expr->type != target_type && numeric(expr->type) && numeric(target_type)) {
            return std::make_unique<IrExpr>(IrExpr{target_type, IrCast{std::move(expr), target_type}});
        }
        return expr;
    }
    if (expr->type == target_type) return expr;
    const auto dispatch = sema_.types.dyn_dispatch_key(target_type);
    sema::SemTypeId inner = sema_.types.is_heap_ref(expr->type)
                                ? std::get<sema::HeapRefSem>(sema_.types.get(expr->type).kind).inner
                                : expr->type;
    if (inner < sema_.types.size() && !sema_.types.is_dyn_trait(inner)) {
        return std::make_unique<IrExpr>(IrExpr{target_type, IrMakeDyn{
            dispatch, sema_.types.mangle(inner), std::move(expr)}});
    }
    return expr;
}

void Lowerer::emit_cleanups(size_t from_scope_idx, std::vector<IrStmtPtr>& out,
                            const std::string& result, bool error) {
    for (size_t s = cleanup_scopes_.size(); s > from_scope_idx; --s) {
        for (size_t i = cleanup_scopes_[s - 1].size(); i > 0; --i) {
            const auto& item = cleanup_scopes_[s - 1][i - 1];
            if (auto* d = std::get_if<DeferCleanup>(&item)) {
                if (!d->name.empty())
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrCleanupRun{d->name, error, result, d->error_only}}));
            } else if (auto* c = std::get_if<ContextPopCleanup>(&item)) {
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrContextPop{c->type_id}}));
            } else if (std::holds_alternative<MemPopCleanup>(item)) {
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrMemPop{}}));
            }
        }
    }
}

std::vector<IrStmtPtr> Lowerer::snapshot_cleanups(size_t from_scope_idx) {
    std::vector<IrStmtPtr> out;
    emit_cleanups(from_scope_idx, out, {}, true);
    return out;
}

IrModule Lowerer::lower(const FileAst& file) {
    IrModule mod;
    mod.types = &sema_.types;
    for (size_t i = 0; i < file.package_path.size(); ++i) {
        if (i > 0) mod.package_name += '.';
        mod.package_name += file.package_path[i];
    }
    const auto lower_policy = [&](const std::string& package, const std::vector<Annotation>& annotations) {
        if (const auto* annotation = sema::find_annotation(annotations, "mgr_policy")) {
            std::vector<std::string> roles;
            if (lower_lifetime_order(ast_, sema::annotation_argument(ast_, *annotation, "lifetime"), roles))
                mod.manager_policies[package] = std::move(roles);
        }
    };
    lower_policy(mod.package_name, file.package_annotations);
    for (const auto& [package, annotations] : file.module_annotations) lower_policy(package, annotations);

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        const auto qualified = [&](const std::string& name) {
            return d.package_name.empty() ? name : d.package_name + "." + name;
        };
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (s->type_params.empty()) {
                if (auto tid = sema_.symbols.lookup_type(qualified(s->name))) mod.struct_types.push_back(*tid);
            }
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            if (e->type_params.empty()) {
                if (auto tid = sema_.symbols.lookup_type(qualified(e->name))) mod.enum_types.push_back(*tid);
            }
        }
    }
    for (auto tid : sema_.mono_structs) mod.struct_types.push_back(tid);
    for (auto tid : sema_.mono_enums) mod.enum_types.push_back(tid);

    const auto lower_external = [this](const FnDecl& fn, const std::string& name,
                                   const std::vector<sema::SemTypeId>& params, sema::SemTypeId result) {
        IrFunction external;
        external.name = name;
        external.ret_type = result;
        external.is_extern = true;
        external.borrow_mut_self = sema_.trait_mut_receivers.contains(name);
        external.from_metadata = fn.from_metadata;
        const auto* symbol = sema_.symbols.lookup_fn(name);
        external.wasm_math_intrinsic = symbol && symbol->defining_pkg == "std.math" && symbol->extern_abi == "c";
        for (size_t i = 0; i < fn.params.size(); ++i) external.params.push_back({fn.params[i].name, params.at(i)});
        return external;
    };
    for (const auto& inst : sema_.mono_fns) {
        if (inst.ast_fn && inst.ast_fn->is_extern) {
            mod.functions.push_back(lower_external(*inst.ast_fn, inst.mangled_name, inst.param_types, inst.ret_type));
        } else if (inst.ast_fn && inst.ast_fn->body.valid() && !inst.ast_fn->from_metadata) {
            current_mono_fn_ = inst.mangled_name;
            mod.functions.push_back(lower_fn(*inst.ast_fn, inst.mangled_name, inst.param_types, inst.ret_type));
            if (sema_.place_functions.contains(inst.mangled_name))
                mod.functions.push_back(lower_fn(*inst.ast_fn, inst.mangled_name, inst.param_types, inst.ret_type, true));
            current_mono_fn_.clear();
        }
    }

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->type_params.empty() && ((fn->body.valid() && !fn->from_metadata) || fn->is_extern)) {
                const auto* sym = sema_.symbols.lookup_fn(fn->name);
                std::vector<sema::SemTypeId> pts = sym ? sym->param_types : std::vector<sema::SemTypeId>{};
                sema::SemTypeId rt = sym ? sym->ret_type : sema_.types.void_type();
                if (fn->is_extern) {
                    mod.functions.push_back(lower_external(*fn, fn->name, pts, rt));
                } else {
                    mod.functions.push_back(lower_fn(*fn, fn->name, pts, rt));
                    if (sema_.place_functions.contains(fn->name))
                        mod.functions.push_back(lower_fn(*fn, fn->name, pts, rt, true));
                }
            }
        }
    }
    for (const auto& vt : sema_.vtables) {
        mod.vtables.push_back(IrVtable{
            "keel_vtable_" + vt.trait_name + "_" + vt.concrete_struct,
            vt.trait_name, vt.concrete_struct, vt.method_fns});
    }
    for (auto& body : outlined_functions_) mod.functions.push_back(std::move(body));
    outlined_functions_.clear();
    return mod;
}

IrExprPtr Lowerer::lower_spawn(ExprId receiver, const sema::SpawnClosureInfo& info, sema::SemTypeId type) {
    const auto i64 = sema_.types.i64_type();
    const auto void_type = sema_.types.void_type();
    auto manager = lower_expr(receiver);
    IrSpawnClosure spawn{info.scoped,
        std::make_unique<IrExpr>(IrExpr{i64, IrField{std::move(manager), "handle", 0}}),
        fresh_tmp("__keel_spawn_body"), {}, nullptr};
    IrFunction body;
    body.name = spawn.target;
    body.ret_type = void_type;
    body.package_name = current_pkg_;
    if (info.body.valid()) {
        for (const auto& capture : info.captures) {
            body.params.push_back({capture.name, capture.type});
            spawn.captures.push_back(std::make_unique<IrExpr>(IrExpr{capture.type, IrVar{capture.name}}));
        }
        body.body = lower_outlined_body(info.body, void_type);
    } else {
        auto callable = lower_expr(info.callable);
        const auto signature = callable->type;
        spawn.captures.push_back(std::move(callable));
        body.params.push_back({"$callable", signature});
        auto invoke = IrIndirectCall{std::make_unique<IrExpr>(IrExpr{signature, IrVar{"$callable"}}), {}};
        body.body.push_back(std::make_unique<IrStmt>(IrStmt{
            IrExprStmt{std::make_unique<IrExpr>(IrExpr{void_type, std::move(invoke)})}}));
    }
    outlined_functions_.push_back(std::move(body));
    IrCall result{"spawn_result", {}};
    result.args.push_back(std::make_unique<IrExpr>(IrExpr{i64, std::move(spawn)}));
    return std::make_unique<IrExpr>(IrExpr{type, std::move(result)});
}

std::vector<IrStmtPtr> Lowerer::lower_outlined_body(ExprId body, sema::SemTypeId type) {
    auto saved_cleanups = std::exchange(cleanup_scopes_, {});
    const auto saved_scope_base = std::exchange(return_scope_base_, 0);
    const auto saved_ret = std::exchange(current_fn_ret_, type);
    std::vector<IrStmtPtr> stmts;
    if (const auto* block = std::get_if<BlockExpr>(&ast_.exprs.get(body.index).kind)) {
        stmts = lower_block_stmts(*block, true);
    } else {
        auto value = maybe_coerce_dyn(maybe_widen_result(lower_expr(body), type), type);
        stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrReturn{std::move(value)}}));
    }
    current_fn_ret_ = saved_ret;
    return_scope_base_ = saved_scope_base;
    cleanup_scopes_ = std::move(saved_cleanups);
    return stmts;
}

IrExprPtr Lowerer::lower_isolate(const sema::IsolateInfo& info, sema::SemTypeId type) {
    IrIsolate isolate{fresh_tmp("__keel_isolate_body"), {}};
    IrFunction body;
    body.name = isolate.target;
    body.ret_type = info.result;
    body.package_name = current_pkg_;
    for (const auto& capture : info.captures) {
        body.params.push_back({capture.name, capture.type});
        isolate.captures.push_back(std::make_unique<IrExpr>(IrExpr{capture.type, IrVar{capture.name}}));
    }
    body.body = lower_outlined_body(info.body, info.result);
    outlined_functions_.push_back(std::move(body));
    return std::make_unique<IrExpr>(IrExpr{type, std::move(isolate)});
}

IrExprPtr Lowerer::island_handle(ExprId island) {
    auto value = lower_expr(island);
    const auto type = sema_.types.island(value->type)->fields.front().type;
    return std::make_unique<IrExpr>(IrExpr{type, IrField{std::move(value), "handle", 0}});
}

IrExprPtr Lowerer::lower_island_call(ExprId id, const sema::IslandCall& call, sema::SemTypeId type) {
    using Kind = sema::IslandCall::Kind;
    if (call.kind == Kind::Evacuate)
        return std::make_unique<IrExpr>(IrExpr{type, IrEvacuate{lower_expr(call.operand), call.use_outer_manager}});
    if (call.kind == Kind::Freeze) {
        auto handle = island_handle(call.operand);
        const auto pointer = handle->type;
        IrCall freeze{"keel_island_freeze", {}};
        freeze.args.push_back(std::move(handle));
        IrStructLit value{sema_.types.mangle(type), {}, {}};
        value.fields.emplace_back("handle", std::make_unique<IrExpr>(IrExpr{pointer, std::move(freeze)}));
        return std::make_unique<IrExpr>(IrExpr{type, std::move(value)});
    }
    if (call.kind == Kind::Import || call.kind == Kind::Adopt) {
        IrCall operation{call.kind == Kind::Import ? "keel_island_import_frozen" : "keel_island_adopt", {}};
        operation.args.push_back(island_handle(call.receiver));
        operation.args.push_back(island_handle(call.operand));
        return std::make_unique<IrExpr>(IrExpr{type, std::move(operation)});
    }
    IrWithExpr activation;
    activation.save_evacuation_destination = sema_.saves_evacuation_destination(id, current_mono_fn_);
    activation.island_handle = island_handle(call.receiver);
    activation.island = IrWithExpr::Island{call.root_binding, call.root_ref,
        call.kind != Kind::WithFrozen, call.kind == Kind::WithMut};
    const auto previous_base = std::exchange(return_scope_base_, cleanup_scopes_.size());
    const auto previous_ret = std::exchange(current_fn_ret_, type);
    const auto& body = ast_.exprs.get(call.operand.index).kind;
    if (const auto* block = std::get_if<BlockExpr>(&body)) {
        activation.body_stmts = lower_block_stmts(*block, true);
    } else {
        activation.body_tail = maybe_coerce_dyn(maybe_widen_result(lower_expr(call.operand), type), type);
    }
    current_fn_ret_ = previous_ret;
    return_scope_base_ = previous_base;
    return std::make_unique<IrExpr>(IrExpr{type, std::move(activation)});
}

IrFunction Lowerer::lower_fn(const FnDecl& fn, const std::string& mangled_name,
                             const std::vector<sema::SemTypeId>& param_types, sema::SemTypeId ret_type,
                             bool place_entry) {
    IrFunction out;
    out.name = place_entry ? mangled_name + ".$place" : mangled_name;
    out.borrow_mut_self = sema_.trait_mut_receivers.contains(mangled_name);
    if (!place_entry) out.export_symbol = sema::export_name(ast_, fn);
    out.cold = sema::find_annotation(fn.annotations, "cold");
    out.hot = sema::find_annotation(fn.annotations, "hot");
    if (const auto* hint = sema::find_annotation(fn.annotations, "inline")) {
        const auto mode = sema::annotation_word(sema::annotation_argument(ast_, *hint));
        out.inline_mode = mode == "always" ? IrFunction::Inline::Always :
            mode == "never" ? IrFunction::Inline::Never : IrFunction::Inline::Hint;
    }
    out.ret_type = ret_type;
    current_fn_ret_ = ret_type;
    const auto* signature = sema_.symbols.lookup_fn(mangled_name);
    current_pkg_ = signature ? signature->defining_pkg : "";
    out.package_name = current_pkg_;
    for (size_t i = 0; i < fn.params.size(); ++i) {
        sema::SemTypeId pt = i < param_types.size() ? param_types[i] : sema_.types.i64_type();
        const auto& param = fn.params[i];
        out.params.push_back(IrParam{param.name, pt, place_entry && param.is_mut && !param.is_move && !param.is_own});
    }

    cleanup_scopes_.clear();
    if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(fn.body.index).kind)) {
        out.body = lower_block_stmts(*blk, true);
    }
    return out;
}

IrExprPtr Lowerer::lower_direct_call(ExprId id, sema::SemTypeId type, std::string target,
                                     std::vector<IrExprPtr> args) {
    IrCall call{std::move(target), std::move(args)};
    if (current_mono_fn_.empty()) {
        call.lazy_import = sema_.lazy_calls.contains(id.index);
    } else if (const auto found = sema_.mono_lazy_calls.find(current_mono_fn_); found != sema_.mono_lazy_calls.end()) {
        call.lazy_import = found->second.contains(id.index);
    }
    if (const auto* places = sema_.borrowed_places(id, current_mono_fn_);
        places && sema_.place_functions.contains(call.callee)) {
        call.callee += ".$place";
        for (const auto place : *places) call.borrow_args.push_back(place.valid());
    }
    return std::make_unique<IrExpr>(IrExpr{type, std::move(call)});
}

IrExprPtr Lowerer::maybe_widen_result(IrExprPtr expr, sema::SemTypeId target_type) {
    if (!expr || !sema_.types.is_result(target_type)) return expr;
    if (expr->type == target_type) return expr;
    const auto& tr = std::get<sema::ResultTypeSem>(sema_.types.get(target_type).kind);
    if (auto* w = std::get_if<IrWrap>(&expr->kind)) {
        if (w->kind == IrWrap::Kind::Err && sema_.types.is_error_union(tr.err) && w->value) {
            int idx = sema_.types.error_union_member_index(tr.err, w->value->type);
            if (idx >= 0) {
                w->value = std::make_unique<IrExpr>(IrExpr{tr.err, IrWidenError{idx, std::move(w->value)}});
            }
        }
        expr->type = target_type;
    }
    return expr;
}

std::vector<IrStmtPtr> Lowerer::lower_block_stmts(const BlockExpr& blk, bool is_fn_root) {
    std::vector<IrStmtPtr> stmts;
    const size_t my_scope = cleanup_scopes_.size();
    cleanup_scopes_.emplace_back();

    bool ended_with_return = false;
    for (auto sid : blk.stmts) {
        if (std::holds_alternative<ReturnStmt>(ast_.stmts.get(sid.index).kind)) {
            ended_with_return = true;
        }
        lower_stmt(sid, stmts);
    }

    if (blk.tail.valid()) {
        if (is_fn_root) {
            auto val = maybe_coerce_dyn(maybe_widen_result(lower_expr(blk.tail), current_fn_ret_), current_fn_ret_);
            if (!cleanup_scopes_.back().empty()) {
                const std::string tmp = fresh_tmp("_ret");
                const auto rt = val->type;
                stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{tmp, rt, false, std::move(val)}}));
                emit_cleanups(return_scope_base_, stmts, sema_.types.is_result(rt) ? tmp : std::string{});
                stmts.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrReturn{std::make_unique<IrExpr>(IrExpr{rt, IrVar{tmp}})}}));
            } else {
                stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrReturn{std::move(val)}}));
            }
            ended_with_return = true;
        } else {
            stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(blk.tail)}}));
        }
    }

    if (!ended_with_return) {
        emit_cleanups(my_scope, stmts);
    }
    cleanup_scopes_.pop_back();
    return stmts;
}

void Lowerer::lower_stmt(StmtId id, std::vector<IrStmtPtr>& out) {
    const auto& node = ast_.stmts.get(id.index);
    const auto is_loop_boundary = [](const std::vector<CleanupItem>& scope) {
        const auto* marker = scope.empty() ? nullptr : std::get_if<DeferCleanup>(&scope.front());
        return marker && marker->name.empty();
    };
    const auto lower_loop_body = [this](ExprId body) {
        std::vector<IrStmtPtr> stmts;
        if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(body.index).kind)) {
            // An invalid defer marks the scope just outside the loop body.
            cleanup_scopes_.push_back({DeferCleanup{}});
            stmts = lower_block_stmts(*blk, false);
            cleanup_scopes_.pop_back();
        }
        return stmts;
    };
    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                auto init = lower_expr(s.init);
                if (const auto* plan = sema_.pattern(s.pattern, current_mono_fn_)) {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrLetPattern{*plan, std::move(init)}}));
                    return;
                }
                if (auto dit = sema_.let_declared_types.find(id.index); dit != sema_.let_declared_types.end()) {
                    init = maybe_coerce_dyn(std::move(init), dit->second);
                }
                const auto type = init->type;
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{s.name, type, s.is_mut, std::move(init)}}));
                if (s.is_using) {
                    auto target = sema_.using_destructors.at(current_mono_fn_).at(id.index);
                    IrCall destroy{std::move(target), {}};
                    destroy.args.push_back(std::make_unique<IrExpr>(IrExpr{type, IrVar{s.name}}));
                    const auto name = using_cleanup(id);
                    auto body = std::make_unique<IrExpr>(IrExpr{sema_.types.void_type(), std::move(destroy)});
                    out.push_back(std::make_unique<IrStmt>(IrStmt{
                        IrCleanupPush{name, IrCleanupPush::Kind::Using, std::move(body)}}));
                    cleanup_scopes_.back().push_back(DeferCleanup{name});
                }
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrAssign{s.op, lower_expr(s.target),
                        maybe_coerce_dyn(lower_expr(s.value), sema_.type_of(s.target, current_mono_fn_)), node.span}}));
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                if (!cleanup_scopes_.empty()) {
                    const auto name = fresh_tmp("$defer");
                    const auto kind = s.error_only ? IrCleanupPush::Kind::Errdefer : IrCleanupPush::Kind::Defer;
                    auto body = lower_expr(s.expr);
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrCleanupPush{name, kind, std::move(body)}}));
                    cleanup_scopes_.back().push_back(DeferCleanup{name, s.error_only});
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                bool any_cleanup = false;
                for (size_t i = return_scope_base_; i < cleanup_scopes_.size(); ++i) {
                    const auto& sc = cleanup_scopes_[i];
                    if (sc.size() > static_cast<size_t>(is_loop_boundary(sc))) { any_cleanup = true; break; }
                }
                if (s.value.valid() && any_cleanup) {
                    auto val = maybe_coerce_dyn(maybe_widen_result(lower_expr(s.value), current_fn_ret_), current_fn_ret_);
                    const std::string tmp = fresh_tmp("_ret");
                    const auto rt = val->type;
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{tmp, rt, false, std::move(val)}}));
                    emit_cleanups(return_scope_base_, out, sema_.types.is_result(rt) ? tmp : std::string{});
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrReturn{std::make_unique<IrExpr>(IrExpr{rt, IrVar{tmp}})}}));
                } else {
                    emit_cleanups(return_scope_base_, out);
                    auto value = s.value.valid() ? maybe_coerce_dyn(
                        maybe_widen_result(lower_expr(s.value), current_fn_ret_), current_fn_ret_) : nullptr;
                    if (value && sema::find_annotation(node.annotations, "must_tail")) {
                        if (auto* call = std::get_if<IrCall>(&value->kind)) call->must_tail = true;
                    }
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrReturn{std::move(value)}}));
                }
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                auto body = lower_loop_body(s.body);
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrWhile{lower_expr(s.cond), std::move(body)}}));
            } else if constexpr (std::is_same_v<T, ForStmt>) {
                IrExprPtr start, end;
                bool inclusive = false;
                if (auto* be = std::get_if<BinaryExpr>(&ast_.exprs.get(s.iter.index).kind)) {
                    if (be->op == TokenKind::DotDot || be->op == TokenKind::DotDotEq) {
                        start = lower_expr(be->lhs);
                        end = lower_expr(be->rhs);
                        inclusive = (be->op == TokenKind::DotDotEq);
                    }
                }
                if (!start) start = std::make_unique<IrExpr>(IrExpr{sema_.types.i64_type(), IrIntLit{0}});
                if (!end) end = std::make_unique<IrExpr>(IrExpr{sema_.types.i64_type(), IrIntLit{0}});
                auto body = lower_loop_body(s.body);
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrForRange{s.binding, std::move(start), std::move(end), inclusive, std::move(body)}}));
            } else if constexpr (std::is_same_v<T, BreakStmt>) {
                for (size_t scope = cleanup_scopes_.size(); scope > 0; --scope) {
                    if (is_loop_boundary(cleanup_scopes_[scope - 1])) {
                        emit_cleanups(scope, out);
                        break;
                    }
                }
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrBreak{}}));
            } else if constexpr (std::is_same_v<T, ContinueStmt>) {
                for (size_t scope = cleanup_scopes_.size(); scope > 0; --scope) {
                    if (is_loop_boundary(cleanup_scopes_[scope - 1])) {
                        emit_cleanups(scope, out);
                        break;
                    }
                }
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrContinue{}}));
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                const auto& ex = ast_.exprs.get(s.expr.index);
                if (auto* ie = std::get_if<IfExpr>(&ex.kind)) {
                    std::vector<IrStmtPtr> then_s, else_s;
                    if (auto* tb = std::get_if<BlockExpr>(&ast_.exprs.get(ie->then_branch.index).kind)) {
                        then_s = lower_block_stmts(*tb, false);
                    }
                    if (ie->else_branch.valid()) {
                        if (auto* eb = std::get_if<BlockExpr>(&ast_.exprs.get(ie->else_branch.index).kind)) {
                            else_s = lower_block_stmts(*eb, false);
                        } else {
                            else_s.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(ie->else_branch)}}));
                        }
                    }
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrIf{lower_expr(ie->cond), std::move(then_s), std::move(else_s)}}));
                } else if (auto* be = std::get_if<BlockExpr>(&ex.kind)) {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrBlock{lower_block_stmts(*be, false)}}));
                } else {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(s.expr)}}));
                }
            }
        },
        node.kind);
}

static IrExprPtr lower_constant(const ConstantValue& value, sema::SemTypeId type) {
    return std::visit([&](const auto& literal) {
        using T = std::decay_t<decltype(literal)>;
        if constexpr (std::is_same_v<T, int64_t>) return std::make_unique<IrExpr>(IrExpr{type, IrIntLit{literal}});
        else if constexpr (std::is_same_v<T, double>) return std::make_unique<IrExpr>(IrExpr{type, IrFloatLit{literal}});
        else if constexpr (std::is_same_v<T, bool>) return std::make_unique<IrExpr>(IrExpr{type, IrBoolLit{literal}});
        else if constexpr (std::is_same_v<T, std::string>) return std::make_unique<IrExpr>(IrExpr{type, IrStringLit{literal}});
        else return std::make_unique<IrExpr>(IrExpr{type, IrVoidLit{}});
    }, value);
}

sema::SemTypeId Lowerer::type_of(ExprId id) const {
    if (expr_type_overrides_) {
        if (const auto found = expr_type_overrides_->find(id.index); found != expr_type_overrides_->end())
            return found->second;
    }
    return sema_.type_of(id, current_mono_fn_);
}

IrExprPtr Lowerer::lower_expr(ExprId id) {
    const auto& node = ast_.exprs.get(id.index);
    const auto ty = type_of(id);
    const auto lower_variant = [&](sema::SemTypeId owner, const std::string& variant, const std::vector<ExprId>& args) {
        const auto& en = std::get<sema::EnumTypeSem>(sema_.types.get(owner).kind);
        const auto found = sema_.types.find_enum_variant(owner, variant);
        std::vector<IrExprPtr> payload;
        for (size_t i = 0; i < args.size(); ++i) {
            auto value = lower_expr(args[i]);
            if (found.owner != sema::kInvalidType && i < en.variants[found.index].payload_types.size())
                value = maybe_coerce_dyn(std::move(value), en.variants[found.index].payload_types[i]);
            payload.push_back(std::move(value));
        }
        return std::make_unique<IrExpr>(IrExpr{ty,
            IrEnumLit{en.name, variant, static_cast<int32_t>(found.index), std::move(payload)}});
    };

    return std::visit(
        [&](const auto& e) -> IrExprPtr {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                const auto magnitude = parse_integer_magnitude(e.text).magnitude;
                if (sema_.types.is_float(ty))
                    return std::make_unique<IrExpr>(IrExpr{ty, IrFloatLit{static_cast<double>(magnitude)}});
                return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{std::bit_cast<int64_t>(magnitude)}});
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrFloatLit{std::strtod(e.text.c_str(), nullptr)}});
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrStringLit{decode_string_literal(e.text)}});
            } else if constexpr (std::is_same_v<T, CharExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{decode_character_literal(e.text).value()}});
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrBoolLit{e.value}});
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            } else if constexpr (std::is_same_v<T, InferredVariantExpr>) {
                return lower_variant(ty, e.name, {});
            } else if constexpr (std::is_same_v<T, TemplateExpr>) {
                const auto& plan = sema_.template_plans.at(id.index);
                if (e.tag == TemplateTag::Sql) {
                    std::vector<IrExprPtr> values;
                    for (const auto& hole : e.holes) values.push_back(lower_expr(hole.expr));
                    return sql_query(sema_.types, sema_.template_types, plan.sql, std::move(values));
                }
                if (e.tag == TemplateTag::Command) {
                    std::string program;
                    for (const auto& piece : plan.command.front().pieces) program += std::get<std::string>(piece);
                    std::vector<IrExprPtr> args;
                    for (size_t i = 1; i < plan.command.size(); ++i) {
                        IrTemplate word{{""}, {}, {}, false};
                        for (const auto& piece : plan.command[i].pieces) {
                            if (const auto* text = std::get_if<std::string>(&piece)) {
                                word.parts.back() += *text;
                            } else {
                                const auto& hole = e.holes[std::get<size_t>(piece)];
                                word.values.push_back(lower_expr(hole.expr));
                                word.specs.push_back(hole.spec);
                                word.parts.emplace_back();
                            }
                        }
                        const auto string_type = sema_.types.string_type();
                        if (word.values.empty()) args.push_back(text_literal(string_type, std::move(word.parts.front())));
                        else args.push_back(std::make_unique<IrExpr>(IrExpr{string_type, std::move(word)}));
                    }
                    return command_spec(sema_.types, sema_.template_types, std::move(program), std::move(args));
                }
                IrTemplate text{e.parts, {}, {}, e.tag == TemplateTag::Log};
                for (const auto& hole : e.holes) {
                    text.values.push_back(lower_expr(hole.expr));
                    text.specs.push_back(hole.spec);
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(text)});
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                IrSliceLit slice;
                for (auto item : e.elems) slice.elements.push_back(lower_expr(item));
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(slice)});
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                if (auto target = sema_.call_target(id, current_mono_fn_); !target.empty())
                    return std::make_unique<IrExpr>(IrExpr{ty, IrFnAddr{std::move(target)}});
                return std::make_unique<IrExpr>(IrExpr{ty, IrSliceByte{lower_expr(e.base), lower_expr(e.index)}});
            } else if constexpr (std::is_same_v<T, InvariantExpr>) {
                return lower_expr(e.condition);
            } else if constexpr (std::is_same_v<T, BranchHintExpr>) {
                IrCall hint{e.likely ? "__keel_likely" : "__keel_unlikely", {}};
                hint.args.push_back(lower_expr(e.condition));
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(hint)});
            } else if constexpr (std::is_same_v<T, ConstantExpr>) {
                return lower_constant(e.value, ty);
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (auto instance = sema_.mono_const_uses.find(current_mono_fn_); instance != sema_.mono_const_uses.end()) {
                    if (auto found = instance->second.find(id.index); found != instance->second.end()) {
                        if (ty == sema_.types.bool_type())
                            return std::make_unique<IrExpr>(IrExpr{ty, IrBoolLit{found->second != 0}});
                        return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{std::bit_cast<int64_t>(found->second)}});
                    }
                }
                if (const auto found = sema_.constant_uses.find(id.index); found != sema_.constant_uses.end())
                    return lower_constant(found->second, ty);
                if (const auto* key = sema_.types.key(ty); key && key->nominal_id) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{static_cast<int64_t>(key->nominal_id)}});
                }
                if (sema_.types.function(ty)) {
                    auto target = sema_.call_target(id, current_mono_fn_);
                    if (!target.empty()) return std::make_unique<IrExpr>(IrExpr{ty, IrFnAddr{std::move(target)}});
                }
                const std::string name = e.path.empty() ? "_" : e.path.back();
                if (const auto moves = sema_.using_moves.find(current_mono_fn_); moves != sema_.using_moves.end()) {
                    if (const auto binding = moves->second.find(id.index); binding != moves->second.end()) {
                        auto value = std::make_unique<IrExpr>(IrExpr{ty, IrVar{name}});
                        return std::make_unique<IrExpr>(IrExpr{ty, IrDisarm{std::move(value), using_cleanup(binding->second)}});
                    }
                }
                if (name == "None") {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::None, nullptr}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVar{name}});
            } else if constexpr (std::is_same_v<T, NewExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrNew{lower_expr(e.operand), e.manager.valid() ? lower_expr(e.manager) : nullptr}});
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwMove || e.op == TokenKind::Amp) {
                    return lower_expr(e.operand);
                }
                if (e.op == TokenKind::Minus) {
                    if (const auto* literal = std::get_if<IntExpr>(&ast_.exprs.get(e.operand.index).kind)) {
                        const auto bits = uint64_t{0} - parse_integer_magnitude(literal->text).magnitude;
                        if (sema_.types.is_float(ty))
                            return std::make_unique<IrExpr>(
                                IrExpr{ty, IrFloatLit{-static_cast<double>(parse_integer_magnitude(literal->text).magnitude)}});
                        return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{std::bit_cast<int64_t>(bits)}});
                    }
                }
                if (e.op == TokenKind::KwTry) {
                    return std::make_unique<IrExpr>(
                        IrExpr{ty, IrTry{lower_expr(e.operand), snapshot_cleanups(return_scope_base_)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrUnary{e.op, lower_expr(e.operand)}});
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    IrOrelse o{lower_expr(e.lhs), {}, maybe_coerce_dyn(lower_expr(e.rhs), ty)};
                    return std::make_unique<IrExpr>(IrExpr{ty, std::move(o)});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrBinary{e.op, lower_expr(e.lhs), lower_expr(e.rhs)}});
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                auto operand = lower_expr(e.expr);
                if (sema_.types.is_dyn_trait(ty)) return maybe_coerce_dyn(std::move(operand), ty);
                return std::make_unique<IrExpr>(IrExpr{ty, IrCast{std::move(operand), ty}});
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                if (const auto* island = sema_.island_call(id, current_mono_fn_))
                    return lower_island_call(id, *island, ty);
                if (const auto* isolate = sema_.isolate(id, current_mono_fn_))
                    return lower_isolate(*isolate, ty);
                if (const auto reflection = sema_.reflected_fields.find(current_mono_fn_);
                    reflection != sema_.reflected_fields.end()) {
                    if (const auto fields = reflection->second.find(id.index); fields != reflection->second.end()) {
                        const auto string = sema_.types.string_type();
                        if (ty == string)
                            return std::make_unique<IrExpr>(IrExpr{ty, IrStringLit{fields->second.front()}});
                        IrSliceLit list;
                        for (const auto& name : fields->second)
                            list.elements.push_back(std::make_unique<IrExpr>(IrExpr{string, IrStringLit{name}}));
                        return std::make_unique<IrExpr>(IrExpr{ty, std::move(list)});
                    }
                }
                if (const auto* spawn = sema_.spawn_closure(id, current_mono_fn_)) {
                    const auto& field = std::get<FieldExpr>(ast_.exprs.get(e.callee.index).kind);
                    return lower_spawn(field.base, *spawn, ty);
                }
                if (auto size = sema_.sizeof_types.find(current_mono_fn_); size != sema_.sizeof_types.end()) {
                    if (auto subject = size->second.find(id.index); subject != size->second.end())
                        return std::make_unique<IrExpr>(IrExpr{ty, IrSizeOf{subject->second}});
                }
                if (const auto instance = sema_.channel_slots.find(current_mono_fn_);
                    instance != sema_.channel_slots.end()) {
                    if (const auto slot = instance->second.find(id.index); slot != instance->second.end()) {
                        using Op = IrChannelSlot::Operation;
                        using SemOp = sema::ChannelSlotInfo::Operation;
                        const auto& [operation, element] = slot->second;
                        auto operand = lower_expr(e.args.front());
                        if (operation == SemOp::Pack) operand = maybe_coerce_dyn(std::move(operand), element);
                        const auto op = operation == SemOp::Pack ? Op::Pack :
                            operation == SemOp::Unpack ? Op::Unpack : Op::Discard;
                        return std::make_unique<IrExpr>(IrExpr{ty, IrChannelSlot{op, element, std::move(operand)}});
                    }
                }
                if (auto it = sema_.context_get_types.find(id.index); it != sema_.context_get_types.end()) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrContextGet{0, it->second, lower_expr(e.args.front())}});
                }
                if (sema_.call_target(id, current_mono_fn_) == "__indirect") {
                    std::vector<IrExprPtr> args;
                    for (auto arg : e.args) args.push_back(lower_expr(arg));
                    return std::make_unique<IrExpr>(IrExpr{ty, IrIndirectCall{lower_expr(e.callee), std::move(args)}});
                }
                const auto& callee_node = ast_.exprs.get(e.callee.index);
                if (const auto* inferred = std::get_if<InferredVariantExpr>(&callee_node.kind)) {
                    return lower_variant(ty, inferred->name, e.args);
                }
                const auto instance_calls = sema_.dyn_calls.find(current_mono_fn_);
                const sema::DynCallInfo* dyn_call = nullptr;
                if (instance_calls != sema_.dyn_calls.end()) {
                    if (const auto call = instance_calls->second.find(id.index); call != instance_calls->second.end())
                        dyn_call = &call->second;
                }
                if (dyn_call) {
                    if (auto* fe = std::get_if<FieldExpr>(&callee_node.kind)) {
                        std::vector<IrExprPtr> args;
                        for (size_t i = 0; i < e.args.size(); ++i) {
                            auto a = lower_expr(e.args[i]);
                            if (i < dyn_call->param_types.size()) {
                                a = maybe_coerce_dyn(std::move(a), dyn_call->param_types[i]);
                            }
                            args.push_back(std::move(a));
                        }
                        return std::make_unique<IrExpr>(IrExpr{
                            ty, IrDynCall{dyn_call->trait_name, dyn_call->method_index,
                                          lower_expr(fe->base), std::move(args)}});
                    }
                }
                if (auto* fe = std::get_if<FieldExpr>(&callee_node.kind)) {
                    std::string target = sema_.call_target(id, current_mono_fn_);
                    // Built-in i64 safe arithmetic methods
                    if (target.starts_with("__i64_") && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(
                            IrExpr{ty, IrIntOp{target.substr(6), lower_expr(fe->base), lower_expr(e.args[0])}});
                    }
                    const auto base_ty = type_of(fe->base);
                    if (e.args.empty() && fe->field == "len" &&
                        (base_ty == sema_.types.string_type() || sema_.types.slice(base_ty) ||
                         sema_.types.fixed_array(base_ty)))
                        return std::make_unique<IrExpr>(IrExpr{ty, IrSliceLen{lower_expr(fe->base)}});
                    if (base_ty < sema_.types.size()) {
                        if (const auto* en = std::get_if<sema::EnumTypeSem>(&sema_.types.get(base_ty).kind);
                            en && target == en->name + "." + fe->field) {
                            return lower_variant(base_ty, fe->field, e.args);
                        }
                        if (!target.empty()) {
                            std::vector<IrExprPtr> args;
                            const auto* sym = sema_.symbols.lookup_fn(target);
                            size_t offset = 0;
                            if (sym && !sym->param_names.empty() && sym->param_names.front() == "self") {
                                args.push_back(lower_expr(fe->base));
                                offset = 1;
                            }
                            for (size_t i = 0; i < e.args.size(); ++i) {
                                auto arg = lower_expr(e.args[i]);
                                if (sym && i + offset < sym->param_types.size()) {
                                    arg = maybe_coerce_dyn(std::move(arg), sym->param_types[i + offset]);
                                }
                                args.push_back(std::move(arg));
                            }
                            return lower_direct_call(id, ty, std::move(target), std::move(args));
                        }
                    }
                }
                if (auto* id_e = std::get_if<IdentExpr>(&callee_node.kind)) {
                    const std::string name = id_e->path.empty() ? "" : id_e->path.back();
                    if (name == "alignof" && e.args.empty() && id_e->type_args.size() == 1) {
                        std::vector<IrExprPtr> args;
                        const auto instance = sema_.alignof_types.find(current_mono_fn_);
                        const auto subject = instance != sema_.alignof_types.end() ?
                            instance->second.at(id.index) : sema_.types.i64_type();
                        args.push_back(std::make_unique<IrExpr>(IrExpr{sema_.types.i64_type(), IrSizeOf{subject}}));
                        return std::make_unique<IrExpr>(
                            IrExpr{ty, IrCall{"$kir.storage.align", std::move(args)}});
                    }
                    if (id_e->path.size() == 1 && id_e->type_args.size() == 1 &&
                        name == "ptr_load" && e.args.size() == 2) {
                        std::vector<IrExprPtr> args;
                        for (auto arg : e.args) args.push_back(lower_expr(arg));
                        return std::make_unique<IrExpr>(
                            IrExpr{ty, IrCall{"$kir.storage.load", std::move(args)}});
                    }
                    if (id_e->path.size() == 1 && id_e->type_args.size() == 1 &&
                        name == "ptr_store" && e.args.size() == 3) {
                        std::vector<IrExprPtr> args;
                        for (auto arg : e.args) args.push_back(lower_expr(arg));
                        return std::make_unique<IrExpr>(
                            IrExpr{ty, IrCall{"$kir.storage.store", std::move(args)}});
                    }
                    if (name == "assert_msg" && e.args.size() == 2) {
                        std::vector<IrExprPtr> args;
                        for (auto arg : e.args) args.push_back(lower_expr(arg));
                        return std::make_unique<IrExpr>(IrExpr{ty, IrCall{"$kir.assert", std::move(args)}});
                    }
                    if (name == "Ok" && e.args.size() == 1) {
                        const auto target = std::get<sema::ResultTypeSem>(sema_.types.get(ty).kind).ok;
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Ok,
                            maybe_coerce_dyn(lower_expr(e.args[0]), target)}});
                    }
                    if (name == "Err" && e.args.size() == 1) {
                        const auto target = std::get<sema::ResultTypeSem>(sema_.types.get(ty).kind).err;
                        auto inner = maybe_coerce_dyn(lower_expr(e.args[0]), target);
                        auto wrap = std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Err, std::move(inner)}});
                        return maybe_widen_result(std::move(wrap), ty);
                    }
                    if (name == "Some" && e.args.size() == 1) {
                        const auto target = std::get<sema::OptionTypeSem>(sema_.types.get(ty).kind).inner;
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Some,
                            maybe_coerce_dyn(lower_expr(e.args[0]), target)}});

                    }
                }
                auto target = sema_.call_target(id, current_mono_fn_);
                if (target.empty()) {
                    if (const auto* name = std::get_if<IdentExpr>(&callee_node.kind); name && !name->path.empty())
                        target = name->path.back();
                }
                if (!target.empty()) {
                    const auto* sym = sema_.symbols.lookup_fn(target);
                    std::vector<IrExprPtr> args;
                    for (size_t i = 0; i < e.args.size(); ++i) {
                        auto arg_ir = lower_expr(e.args[i]);
                        if (sym && i < sym->param_types.size()) {
                            arg_ir = maybe_coerce_dyn(std::move(arg_ir), sym->param_types[i]);
                        }
                        args.push_back(std::move(arg_ir));
                    }
                    return lower_direct_call(id, ty, std::move(target), std::move(args));
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                if (e.field == "value") {
                    const auto* view = std::get_if<CastExpr>(&ast_.exprs.get(e.base.index).kind);
                    if (view && !view->target.valid() && sema_.types.is_heap_ref(type_of(view->expr)))
                        return std::make_unique<IrExpr>(IrExpr{ty, IrUnary{TokenKind::Star, lower_expr(view->expr)}});
                }
                if (auto slot = sema_.builtin_context_get.find(id.index); slot != sema_.builtin_context_get.end()) {
                    return std::make_unique<IrExpr>(
                        IrExpr{ty, IrContextGet{slot->second, sema_.types.i64_type(), nullptr}});
                }
                if (const auto* key = sema_.types.key(ty); key && key->nominal_id) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{static_cast<int64_t>(key->nominal_id)}});
                }
                const auto base_ty = type_of(e.base);
                if (e.field == "len" && (base_ty == sema_.types.string_type() || sema_.types.slice(base_ty) ||
                                         sema_.types.fixed_array(base_ty)))
                    return std::make_unique<IrExpr>(IrExpr{ty, IrSliceLen{lower_expr(e.base)}});
                const auto deref_ty = sema_.types.is_heap_ref(base_ty)
                                          ? std::get<sema::HeapRefSem>(sema_.types.get(base_ty).kind).inner
                                          : base_ty;
                if (deref_ty < sema_.types.size()) {
                    if (std::holds_alternative<sema::EnumTypeSem>(sema_.types.get(deref_ty).kind)) {
                        return lower_variant(deref_ty, e.field, {});
                    }
                    if (auto* st = std::get_if<sema::StructTypeSem>(&sema_.types.get(deref_ty).kind)) {
                        uint32_t fidx = 0;
                        for (size_t i = 0; i < st->fields.size(); ++i) {
                            if (st->fields[i].name == e.field) { fidx = static_cast<uint32_t>(i); break; }
                        }
                        return std::make_unique<IrExpr>(IrExpr{ty, IrField{lower_expr(e.base), e.field, fidx}});
                    }
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrField{lower_expr(e.base), e.field, 0}});
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                if (const auto* key = sema_.types.key(ty)) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{static_cast<int64_t>(key->nominal_id)}});
                }
                IrStructLit sl;
                sl.struct_name = sema_.types.mangle(ty);
                const auto& fields = std::get<sema::StructTypeSem>(sema_.types.get(ty).kind).fields;
                for (const auto& f : e.fields) {
                    auto value = lower_expr(f.value);
                    const auto field = std::ranges::find(fields, f.name, &sema::StructFieldSem::name);
                    if (field != fields.end()) value = maybe_coerce_dyn(std::move(value), field->type);
                    sl.fields.emplace_back(f.name, std::move(value));
                }
                if (const auto defaults = sema_.struct_literal_defaults.find(id.index);
                    defaults != sema_.struct_literal_defaults.end()) {
                    for (const auto& f : defaults->second) {
                        const auto saved_overrides = std::exchange(expr_type_overrides_, &f.expr_types);
                        auto value = lower_expr(f.value);
                        expr_type_overrides_ = saved_overrides;
                        const auto field = std::ranges::find(fields, f.name, &sema::StructFieldSem::name);
                        if (field != fields.end()) value = maybe_coerce_dyn(std::move(value), field->type);
                        sl.fields.emplace_back(f.name, std::move(value));
                    }
                }
                if (e.spread_base.valid()) {
                    sl.spread_base = lower_expr(e.spread_base);
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(sl)});
            } else if constexpr (std::is_same_v<T, ClosureExpr>) {
                const auto& signature = sema_.lambdas.at(current_mono_fn_).at(id.index);
                IrFunction body;
                body.name = fresh_tmp("__keel_lambda");
                body.package_name = current_pkg_;
                body.ret_type = signature.result;
                for (size_t i = 0; i < e.params.size(); ++i)
                    body.params.push_back({e.params[i], signature.params[i]});
                body.body = lower_outlined_body(e.body, signature.result);
                auto target = body.name;
                outlined_functions_.push_back(std::move(body));
                return std::make_unique<IrExpr>(IrExpr{ty, IrFnAddr{std::move(target)}});
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                IrCatch c{lower_expr(e.lhs), e.err_binding, {}, lower_expr(e.handler)};
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(c)});
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                IrWithExpr w;
                const auto scope = cleanup_scopes_.size();
                cleanup_scopes_.emplace_back();
                for (auto st : e.stmts) lower_stmt(st, w.body_stmts);
                if (e.tail.valid()) w.body_tail = lower_expr(e.tail);
                if (!cleanup_scopes_.back().empty() && w.body_tail) {
                    const auto type = w.body_tail->type;
                    if (type == sema_.types.void_type()) {
                        w.body_stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{std::move(w.body_tail)}}));
                    } else {
                        const auto name = fresh_tmp("_scope_result");
                        w.body_stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{name, type, false, std::move(w.body_tail)}}));
                        w.body_tail = std::make_unique<IrExpr>(IrExpr{type, IrVar{name}});
                    }
                }
                const auto* result = w.body_tail && sema_.types.is_result(w.body_tail->type)
                    ? std::get_if<IrVar>(&w.body_tail->kind) : nullptr;
                emit_cleanups(scope, w.body_stmts, result ? result->name : std::string{});
                cleanup_scopes_.pop_back();
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(w)});
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                IrIfExpr ie{lower_expr(e.cond), {}, maybe_coerce_dyn(lower_expr(e.then_branch), ty), {},
                    e.else_branch.valid() ? maybe_coerce_dyn(lower_expr(e.else_branch), ty) : nullptr};
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(ie)});
            } else if constexpr (std::is_same_v<T, SelectExpr>) {
                IrSelect select;
                for (const auto& arm : e.arms) {
                    auto operand = arm.operand.valid() ? lower_expr(arm.operand) : nullptr;
                    auto payload = arm.payload.valid() ? lower_expr(arm.payload) : nullptr;
                    using Kind = IrSelectArm::Kind;
                    auto kind = Kind::Canceled;
                    switch (arm.kind) {
                        case SelectArmKind::Recv: kind = Kind::Recv; break;
                        case SelectArmKind::Send: kind = Kind::Send; break;
                        case SelectArmKind::Tick: kind = Kind::Tick; break;
                        case SelectArmKind::Canceled: break;
                    }
                    auto element = sema::kInvalidType;
                    if (kind == Kind::Recv || kind == Kind::Send) {
                        const auto& types = sema_.types;
                        element = *sema_.channel_payload(operand->type);
                        auto channel = types.is_heap_ref(operand->type)
                            ? std::get<sema::HeapRefSem>(types.get(operand->type).kind).inner : operand->type;
                        const auto& structure = std::get<sema::StructTypeSem>(types.get(channel).kind);
                        if (structure.generic_name == "ChannelOf") {
                            const auto raw = std::ranges::find(structure.fields, "raw", &sema::StructFieldSem::name);
                            channel = raw->type;
                            operand = std::make_unique<IrExpr>(IrExpr{channel, IrField{
                                std::move(operand), "raw", static_cast<uint32_t>(raw - structure.fields.begin())}});
                        }
                        const auto& fields = std::get<sema::StructTypeSem>(types.get(channel).kind).fields;
                        const auto handle = std::ranges::find(fields, "handle", &sema::StructFieldSem::name);
                        operand = std::make_unique<IrExpr>(IrExpr{types.i64_type(), IrField{
                            std::move(operand), "handle", static_cast<uint32_t>(handle - fields.begin())}});
                    }
                    if (payload) payload = maybe_coerce_dyn(std::move(payload), element);
                    select.arms.push_back({kind, std::move(operand), std::move(payload), arm.binder,
                        maybe_coerce_dyn(maybe_widen_result(lower_expr(arm.body), ty), ty), element,
                        sema_.select_recv_type(arm.operand, current_mono_fn_)});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(select)});
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                IrMatch match;
                match.scrutinee = lower_expr(e.scrutinee);
                const auto& types = sema_.types;
                if (const auto* ref = types.heap_ref(match.scrutinee->type); ref && types.is_enum(ref->inner)) {
                    match.scrutinee = std::make_unique<IrExpr>(IrExpr{ref->inner,
                        IrUnary{TokenKind::Star, std::move(match.scrutinee)}});
                }
                match.snapshot_enum = types.is_enum(match.scrutinee->type);
                for (const auto& arm : e.arms) {
                    IrMatchArm lowered;
                    lowered.plan = *sema_.pattern(arm.pat, current_mono_fn_);
                    if (arm.guard.valid()) lowered.guard = lower_expr(arm.guard);
                    lowered.body_tail = maybe_coerce_dyn(lower_expr(arm.body), ty);
                    match.arms.push_back(std::move(lowered));
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(match)});
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                IrWithExpr w;
                w.save_evacuation_destination = sema_.saves_evacuation_destination(id, current_mono_fn_);
                cleanup_scopes_.emplace_back();
                const auto& slots = sema_.with_slots.at(id.index);
                for (size_t i = 0; i < slots.size(); ++i) {
                    if (slots[i].kind == sema::WithSlot::Kind::Mem) {
                        w.mem_position = w.pushes.size();
                        w.mem_push = lower_expr(e.bindings[i].value);
                        cleanup_scopes_.back().push_back(MemPopCleanup{});
                    } else {
                        using Slot = IrWithExpr::PushItem::Slot;
                        const auto& binding = slots[i];
                        IrWithExpr::PushItem push{binding.key_id, lower_expr(e.bindings[i].value)};
                        if (binding.kind == sema::WithSlot::Kind::Task) push.slot = Slot::Task;
                        if (binding.kind == sema::WithSlot::Kind::Err) {
                            push.slot = Slot::Error;
                            push.decision = binding.decision;
                            push.trap_observer = binding.trap_observer;
                            const auto* decision = sema_.symbols.lookup_fn(binding.decision);
                            push.decision_type = decision->ret_type;
                            if (!binding.legacy_decision) push.trap_info = decision->param_types[1];
                        }
                        w.pushes.push_back(std::move(push));
                        cleanup_scopes_.back().push_back(ContextPopCleanup{binding.key_id});
                    }
                }
                const size_t defer_scope = cleanup_scopes_.size();
                cleanup_scopes_.emplace_back();
                if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(e.body.index).kind)) {
                    for (auto s : blk->stmts) lower_stmt(s, w.body_stmts);
                    if (blk->tail.valid()) w.body_tail = lower_expr(blk->tail);
                }
                if (!cleanup_scopes_.back().empty() && w.body_tail) {
                    auto tail_type = w.body_tail->type;
                    if (tail_type == sema_.types.void_type()) {
                        w.body_stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{std::move(w.body_tail)}}));
                    } else {
                        auto name = fresh_tmp("_with");
                        w.body_stmts.push_back(std::make_unique<IrStmt>(
                            IrStmt{IrLet{name, tail_type, false, std::move(w.body_tail)}}));
                        w.body_tail = std::make_unique<IrExpr>(IrExpr{tail_type, IrVar{std::move(name)}});
                    }
                }
                const auto* result = w.body_tail && sema_.types.is_result(w.body_tail->type)
                    ? std::get_if<IrVar>(&w.body_tail->kind) : nullptr;
                emit_cleanups(defer_scope, w.body_stmts, result ? result->name : std::string{});
                cleanup_scopes_.pop_back();
                cleanup_scopes_.pop_back();
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(w)});
            } else {
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            }
        },
        node.kind);
}

void dump_ir(const IrModule& mod, std::ostream& out) {
    out << "module " << (mod.package_name.empty() ? "<anon>" : mod.package_name) << "\n";
    for (const auto& fn : mod.functions) {
        out << "fn " << fn.name << "(";
        for (size_t i = 0; i < fn.params.size(); ++i) {
            if (i > 0) out << ", ";
            out << fn.params[i].name << ": " << mod.types->to_string(fn.params[i].type);
        }
        out << ") -> " << mod.types->to_string(fn.ret_type) << " { /* " << fn.body.size() << " stmts */ }\n";
    }
}

}  // namespace keel::ir
