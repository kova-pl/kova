#include "keel/ir/lower.hpp"
#include "keel/ir/templates.hpp"
#include "keel/frontend/literals.hpp"
#include "keel/sema/annotation.hpp"

#include <bit>
#include <cstdlib>

namespace keel::ir {

std::string Lowerer::fresh_tmp(std::string_view prefix) {
    return std::string(prefix) + "_" + std::to_string(++tmp_counter_);
}


IrExprPtr Lowerer::maybe_coerce_dyn(IrExprPtr expr, sema::SemTypeId target_type) {
    if (!expr || !sema_.types.is_dyn_trait(target_type)) return expr;
    if (expr->type == target_type) return expr;
    const auto& dt = std::get<sema::DynTraitSem>(sema_.types.get(target_type).kind);
    sema::SemTypeId inner = sema_.types.is_heap_ref(expr->type)
                                ? std::get<sema::HeapRefSem>(sema_.types.get(expr->type).kind).inner
                                : expr->type;
    if (inner < sema_.types.size()) {
        if (auto* st = std::get_if<sema::StructTypeSem>(&sema_.types.get(inner).kind)) {
            return std::make_unique<IrExpr>(
                IrExpr{target_type, IrMakeDyn{dt.trait_name, st->name, std::move(expr)}});
        }
    }
    return expr;
}

void Lowerer::emit_cleanups(size_t from_scope_idx, std::vector<IrStmtPtr>& out) {
    for (size_t s = cleanup_scopes_.size(); s > from_scope_idx; --s) {
        for (size_t i = cleanup_scopes_[s - 1].size(); i > 0; --i) {
            // Lowering a deferred expression can push more cleanup scopes.
            const auto item = cleanup_scopes_[s - 1][i - 1];
            if (auto* d = std::get_if<DeferCleanup>(&item)) {
                if (d->expr.valid()) {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(d->expr)}}));
                }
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
    emit_cleanups(from_scope_idx, out);
    return out;
}

IrModule Lowerer::lower(const FileAst& file) {
    IrModule mod;
    mod.types = &sema_.types;
    for (size_t i = 0; i < file.package_path.size(); ++i) {
        if (i > 0) mod.package_name += '.';
        mod.package_name += file.package_path[i];
    }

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

    const auto lower_external = [](const FnDecl& fn, const std::string& name,
                                   const std::vector<sema::SemTypeId>& params, sema::SemTypeId result) {
        IrFunction external;
        external.name = name;
        external.ret_type = result;
        external.is_extern = true;
        external.from_metadata = fn.from_metadata;
        for (size_t i = 0; i < fn.params.size(); ++i) external.params.push_back({fn.params[i].name, params.at(i)});
        return external;
    };
    for (const auto& inst : sema_.mono_fns) {
        if (inst.ast_fn && inst.ast_fn->is_extern) {
            mod.functions.push_back(lower_external(*inst.ast_fn, inst.mangled_name, inst.param_types, inst.ret_type));
        } else if (inst.ast_fn && inst.ast_fn->body.valid()) {
            current_mono_fn_ = inst.mangled_name;
            mod.functions.push_back(lower_fn(*inst.ast_fn, inst.mangled_name, inst.param_types, inst.ret_type));
            current_mono_fn_.clear();
        }
    }

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->type_params.empty() && (fn->body.valid() || fn->is_extern)) {
                const auto* sym = sema_.symbols.lookup_fn(fn->name);
                std::vector<sema::SemTypeId> pts = sym ? sym->param_types : std::vector<sema::SemTypeId>{};
                sema::SemTypeId rt = sym ? sym->ret_type : sema_.types.void_type();
                if (fn->is_extern) {
                    mod.functions.push_back(lower_external(*fn, fn->name, pts, rt));
                } else {
                    mod.functions.push_back(lower_fn(*fn, fn->name, pts, rt));
                }
            }
        }
    }
    for (const auto& vt : sema_.vtables) {
        mod.vtables.push_back(IrVtable{
            "keel_vtable_" + vt.trait_name + "_" + vt.concrete_struct,
            vt.trait_name, vt.concrete_struct, vt.method_fns});
    }
    return mod;
}

IrFunction Lowerer::lower_fn(const FnDecl& fn, const std::string& mangled_name,
                             const std::vector<sema::SemTypeId>& param_types, sema::SemTypeId ret_type) {
    IrFunction out;
    out.name = mangled_name;
    out.export_symbol = sema::export_name(ast_, fn);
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
    for (size_t i = 0; i < fn.params.size(); ++i) {
        sema::SemTypeId pt = i < param_types.size() ? param_types[i] : sema_.types.i64_type();
        out.params.push_back(IrParam{fn.params[i].name, pt});
    }

    cleanup_scopes_.clear();
    if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(fn.body.index).kind)) {
        out.body = lower_block_stmts(*blk, true);
    }
    return out;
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
            auto val = maybe_widen_result(lower_expr(blk.tail), current_fn_ret_);
            if (!cleanup_scopes_.back().empty()) {
                const std::string tmp = fresh_tmp("_ret");
                const auto rt = val->type;
                stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{tmp, rt, false, std::move(val)}}));
                emit_cleanups(0, stmts);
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
        return marker && !marker->expr.valid();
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
                if (auto dit = sema_.let_declared_types.find(id.index); dit != sema_.let_declared_types.end()) {
                    init = maybe_coerce_dyn(std::move(init), dit->second);
                }
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrLet{s.name, init->type, s.is_mut, std::move(init)}}));
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrAssign{s.op, lower_expr(s.target), lower_expr(s.value)}}));
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                if (!cleanup_scopes_.empty()) cleanup_scopes_.back().push_back(DeferCleanup{s.expr});
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                bool any_cleanup = false;
                for (const auto& sc : cleanup_scopes_) {
                    if (!sc.empty() && !is_loop_boundary(sc)) { any_cleanup = true; break; }
                }
                if (s.value.valid() && any_cleanup) {
                    auto val = maybe_coerce_dyn(maybe_widen_result(lower_expr(s.value), current_fn_ret_), current_fn_ret_);
                    const std::string tmp = fresh_tmp("_ret");
                    const auto rt = val->type;
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{tmp, rt, false, std::move(val)}}));
                    emit_cleanups(0, out);
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrReturn{std::make_unique<IrExpr>(IrExpr{rt, IrVar{tmp}})}}));
                } else {
                    emit_cleanups(0, out);
                    auto value = s.value.valid() ? maybe_widen_result(lower_expr(s.value), current_fn_ret_) : nullptr;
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

IrExprPtr Lowerer::lower_expr(ExprId id) {
    const auto& node = ast_.exprs.get(id.index);
    const auto ty = sema_.type_of(id, current_mono_fn_);
    const auto lower_variant = [&](sema::SemTypeId owner, const std::string& variant, const std::vector<ExprId>& args) {
        const auto& en = std::get<sema::EnumTypeSem>(sema_.types.get(owner).kind);
        const auto found = sema_.types.find_enum_variant(owner, variant);
        std::vector<IrExprPtr> payload;
        for (auto arg : args) payload.push_back(lower_expr(arg));
        return std::make_unique<IrExpr>(IrExpr{ty,
            IrEnumLit{en.name, variant, static_cast<int32_t>(found.index), std::move(payload)}});
    };

    return std::visit(
        [&](const auto& e) -> IrExprPtr {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                const auto magnitude = parse_integer_magnitude(e.text).magnitude;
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
                return std::make_unique<IrExpr>(IrExpr{ty, IrSliceByte{lower_expr(e.base), lower_expr(e.index)}});
            } else if constexpr (std::is_same_v<T, BranchHintExpr>) {
                IrCall hint{e.likely ? "__keel_likely" : "__keel_unlikely", {}};
                hint.args.push_back(lower_expr(e.condition));
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(hint)});
            } else if constexpr (std::is_same_v<T, ConstantExpr>) {
                return lower_constant(e.value, ty);
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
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
                if (name == "None") {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::None, nullptr}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVar{name}});
            } else if constexpr (std::is_same_v<T, NewExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrNew{lower_expr(e.operand), e.manager.valid() ? lower_expr(e.manager) : nullptr}});
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwMove) {
                    return lower_expr(e.operand);
                }
                if (e.op == TokenKind::Minus) {
                    if (const auto* literal = std::get_if<IntExpr>(&ast_.exprs.get(e.operand.index).kind)) {
                        const auto bits = uint64_t{0} - parse_integer_magnitude(literal->text).magnitude;
                        return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{std::bit_cast<int64_t>(bits)}});
                    }
                }
                if (e.op == TokenKind::KwTry) {
                    return std::make_unique<IrExpr>(
                        IrExpr{ty, IrTry{lower_expr(e.operand), snapshot_cleanups(0)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrUnary{e.op, lower_expr(e.operand)}});
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    IrOrelse o;
                    o.lhs = lower_expr(e.lhs);
                    if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(e.rhs.index).kind)) {
                        for (auto st : blk->stmts) lower_stmt(st, o.fallback_stmts);
                        if (blk->tail.valid()) o.fallback = lower_expr(blk->tail);
                    } else {
                        o.fallback = lower_expr(e.rhs);
                    }
                    return std::make_unique<IrExpr>(IrExpr{ty, std::move(o)});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrBinary{e.op, lower_expr(e.lhs), lower_expr(e.rhs)}});
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrCast{lower_expr(e.expr), ty}});
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                if (auto it = sema_.sizeof_types.find(id.index); it != sema_.sizeof_types.end()) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrSizeOf{it->second}});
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
                if (auto dit = sema_.dyn_calls.find(id.index); dit != sema_.dyn_calls.end()) {
                    if (auto* fe = std::get_if<FieldExpr>(&callee_node.kind)) {
                        std::vector<IrExprPtr> args;
                        for (size_t i = 0; i < e.args.size(); ++i) {
                            auto a = lower_expr(e.args[i]);
                            if (i < dit->second.param_types.size()) {
                                a = maybe_coerce_dyn(std::move(a), dit->second.param_types[i]);
                            }
                            args.push_back(std::move(a));
                        }
                        return std::make_unique<IrExpr>(IrExpr{
                            ty, IrDynCall{dit->second.trait_name, dit->second.method_index,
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
                    const auto base_ty = sema_.type_of(fe->base, current_mono_fn_);
                    if (base_ty < sema_.types.size()) {
                        if (std::holds_alternative<sema::EnumTypeSem>(sema_.types.get(base_ty).kind)) {
                            return lower_variant(base_ty, fe->field, e.args);
                        }
                        if (!target.empty()) {
                            std::vector<IrExprPtr> args;
                            const auto* sym = sema_.symbols.lookup_fn(target);
                            if (sym && !sym->param_names.empty() && sym->param_names.front() == "self") {
                                args.push_back(lower_expr(fe->base));
                            }
                            for (auto a : e.args) args.push_back(lower_expr(a));
                            return std::make_unique<IrExpr>(IrExpr{ty, IrCall{std::move(target), std::move(args)}});
                        }
                    }
                }
                if (auto* id_e = std::get_if<IdentExpr>(&callee_node.kind)) {
                    const std::string name = id_e->path.empty() ? "" : id_e->path.back();
                    if (name == "Ok" && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Ok, lower_expr(e.args[0])}});
                    }
                    if (name == "Err" && e.args.size() == 1) {
                        auto inner = lower_expr(e.args[0]);
                        auto wrap = std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Err, std::move(inner)}});
                        return maybe_widen_result(std::move(wrap), ty);
                    }
                    if (name == "Some" && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Some, lower_expr(e.args[0])}});
                    }
                    std::string target = sema_.call_target(id, current_mono_fn_);
                    if (target.empty()) target = name;
                    const auto* sym = sema_.symbols.lookup_fn(target);
                    std::vector<IrExprPtr> args;
                    for (size_t i = 0; i < e.args.size(); ++i) {
                        auto arg_ir = lower_expr(e.args[i]);
                        if (sym && i < sym->param_types.size()) {
                            arg_ir = maybe_coerce_dyn(std::move(arg_ir), sym->param_types[i]);
                        }
                        args.push_back(std::move(arg_ir));
                    }
                    return std::make_unique<IrExpr>(IrExpr{ty, IrCall{std::move(target), std::move(args)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                if (auto slot = sema_.builtin_context_get.find(id.index); slot != sema_.builtin_context_get.end()) {
                    return std::make_unique<IrExpr>(
                        IrExpr{ty, IrContextGet{slot->second, sema_.types.i64_type(), nullptr}});
                }
                if (const auto* key = sema_.types.key(ty); key && key->nominal_id) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{static_cast<int64_t>(key->nominal_id)}});
                }
                const auto base_ty = sema_.type_of(e.base, current_mono_fn_);
                if (e.field == "len" && (base_ty == sema_.types.string_type() || sema_.types.slice(base_ty)))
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
                for (const auto& f : e.fields) {
                    sl.fields.emplace_back(f.name, lower_expr(f.value));
                }
                if (e.spread_base.valid()) {
                    sl.spread_base = lower_expr(e.spread_base);
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(sl)});
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                IrCatch c;
                c.lhs = lower_expr(e.lhs);
                c.err_binding = e.err_binding;
                if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(e.handler.index).kind)) {
                    for (auto s : blk->stmts) lower_stmt(s, c.handler_stmts);
                    if (blk->tail.valid()) c.handler_tail = lower_expr(blk->tail);
                } else {
                    c.handler_tail = lower_expr(e.handler);
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(c)});
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                IrWithExpr w;
                for (auto st : e.stmts) lower_stmt(st, w.body_stmts);
                if (e.tail.valid()) w.body_tail = lower_expr(e.tail);
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(w)});
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                IrIfExpr ie;
                ie.cond = lower_expr(e.cond);
                if (auto* tb = std::get_if<BlockExpr>(&ast_.exprs.get(e.then_branch.index).kind)) {
                    for (auto s : tb->stmts) lower_stmt(s, ie.then_stmts);
                    if (tb->tail.valid()) ie.then_tail = lower_expr(tb->tail);
                } else {
                    ie.then_tail = lower_expr(e.then_branch);
                }
                if (e.else_branch.valid()) {
                    if (auto* eb = std::get_if<BlockExpr>(&ast_.exprs.get(e.else_branch.index).kind)) {
                        for (auto s : eb->stmts) lower_stmt(s, ie.else_stmts);
                        if (eb->tail.valid()) ie.else_tail = lower_expr(eb->tail);
                    } else {
                        ie.else_tail = lower_expr(e.else_branch);
                    }
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(ie)});
            } else if constexpr (std::is_same_v<T, IfLetExpr>) {
                // Desugar `if let Some(v) = expr { then } else { else }` directly to IrMatch!
                IrMatch m;
                m.scrutinee = lower_expr(e.scrutinee);
                const auto scr_t = m.scrutinee->type;

                IrMatchArm then_arm;
                if (e.variant == "Some") {
                    then_arm.pat_kind = IrMatchArm::PatKind::Some;
                    if (sema_.types.is_option(scr_t)) {
                        then_arm.binding_types.push_back(
                            std::get<sema::OptionTypeSem>(sema_.types.get(scr_t).kind).inner);
                    }
                } else if (e.variant == "Ok") {
                    then_arm.pat_kind = IrMatchArm::PatKind::Ok;
                    if (sema_.types.is_result(scr_t)) {
                        then_arm.binding_types.push_back(
                            std::get<sema::ResultTypeSem>(sema_.types.get(scr_t).kind).ok);
                    }
                } else {
                    then_arm.pat_kind = IrMatchArm::PatKind::Err;
                    if (sema_.types.is_result(scr_t)) {
                        then_arm.binding_types.push_back(
                            std::get<sema::ResultTypeSem>(sema_.types.get(scr_t).kind).err);
                    }
                }
                if (!e.binding.empty()) then_arm.bindings.push_back(e.binding);
                if (auto* tb = std::get_if<BlockExpr>(&ast_.exprs.get(e.then_branch.index).kind)) {
                    for (auto s : tb->stmts) lower_stmt(s, then_arm.body_stmts);
                    if (tb->tail.valid()) then_arm.body_tail = lower_expr(tb->tail);
                }
                m.arms.push_back(std::move(then_arm));

                IrMatchArm else_arm;
                else_arm.pat_kind = IrMatchArm::PatKind::Wildcard;
                if (e.else_branch.valid()) {
                    if (auto* eb = std::get_if<BlockExpr>(&ast_.exprs.get(e.else_branch.index).kind)) {
                        for (auto s : eb->stmts) lower_stmt(s, else_arm.body_stmts);
                        if (eb->tail.valid()) else_arm.body_tail = lower_expr(eb->tail);
                    } else {
                        else_arm.body_tail = lower_expr(e.else_branch);
                    }
                }
                m.arms.push_back(std::move(else_arm));
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(m)});
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                IrMatch m;
                m.scrutinee = lower_expr(e.scrutinee);
                const auto scr_t = m.scrutinee->type;
                for (const auto& arm : e.arms) {
                    IrMatchArm ia;
                    std::visit(
                        [&](const auto& p) {
                            using P = std::decay_t<decltype(p)>;
                            if constexpr (std::is_same_v<P, WildcardPat>) {
                                ia.pat_kind = IrMatchArm::PatKind::Wildcard;
                            } else if constexpr (std::is_same_v<P, IntPat>) {
                                ia.pat_kind = IrMatchArm::PatKind::Int;
                                ia.int_val = p.value;
                            } else if constexpr (std::is_same_v<P, BoolPat>) {
                                ia.pat_kind = IrMatchArm::PatKind::Bool;
                                ia.int_val = p.value ? 1 : 0;
                            } else if constexpr (std::is_same_v<P, VariantPat>) {
                                ia.bindings = p.bindings;
                                if (sema_.types.is_option(scr_t) && p.variant == "Some") {
                                    ia.pat_kind = IrMatchArm::PatKind::Some;
                                    ia.binding_types.push_back(
                                        std::get<sema::OptionTypeSem>(sema_.types.get(scr_t).kind).inner);
                                } else if (sema_.types.is_option(scr_t) && p.variant == "None") {
                                    ia.pat_kind = IrMatchArm::PatKind::None;
                                } else if (sema_.types.is_result(scr_t) && p.variant == "Ok") {
                                    ia.pat_kind = IrMatchArm::PatKind::Ok;
                                    ia.binding_types.push_back(
                                        std::get<sema::ResultTypeSem>(sema_.types.get(scr_t).kind).ok);
                                } else if (sema_.types.is_result(scr_t) && p.variant == "Err") {
                                    ia.pat_kind = IrMatchArm::PatKind::Err;
                                    ia.binding_types.push_back(
                                        std::get<sema::ResultTypeSem>(sema_.types.get(scr_t).kind).err);
                                } else {
                                    const bool is_union = sema_.types.is_error_union(scr_t);
                                    std::optional<sema::SemTypeId> qualifier;
                                    if (is_union && !p.enum_name.empty()) {
                                        if (!current_pkg_.empty()) qualifier = sema_.symbols.lookup_type(current_pkg_ + "." + p.enum_name);
                                        if (!qualifier) qualifier = sema_.symbols.lookup_type(p.enum_name);
                                    }
                                    const auto found = sema_.types.find_enum_variant(scr_t, p.variant, qualifier);
                                    if (found.owner == sema::kInvalidType) return;
                                    ia.pat_kind = is_union ? IrMatchArm::PatKind::ErrorUnionVariant : IrMatchArm::PatKind::EnumVariant;
                                    ia.enum_type = found.owner;
                                    ia.union_member_idx = sema_.types.error_union_member_index(scr_t, found.owner);
                                    ia.int_val = static_cast<int64_t>(found.index);
                                    const auto& en = std::get<sema::EnumTypeSem>(sema_.types.get(found.owner).kind);
                                    ia.binding_types = en.variants[found.index].payload_types;
                                }
                            }
                        },
                        arm.pat.kind);
                    if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(arm.body.index).kind)) {
                        for (auto s : blk->stmts) lower_stmt(s, ia.body_stmts);
                        if (blk->tail.valid()) ia.body_tail = lower_expr(blk->tail);
                    } else {
                        ia.body_tail = lower_expr(arm.body);
                    }
                    m.arms.push_back(std::move(ia));
                }
                return std::make_unique<IrExpr>(IrExpr{ty, std::move(m)});
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                IrWithExpr w;
                cleanup_scopes_.emplace_back();
                const auto& slots = sema_.with_slots.at(id.index);
                for (size_t i = 0; i < slots.size(); ++i) {
                    if (slots[i].kind == sema::WithSlot::Kind::Mem) {
                        w.mem_position = w.pushes.size();
                        w.mem_push = lower_expr(e.bindings[i].value);
                        cleanup_scopes_.back().push_back(MemPopCleanup{});
                    } else if (slots[i].kind == sema::WithSlot::Kind::Key) {
                        w.pushes.push_back({slots[i].key_id, lower_expr(e.bindings[i].value)});
                        cleanup_scopes_.back().push_back(ContextPopCleanup{slots[i].key_id});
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
                emit_cleanups(defer_scope, w.body_stmts);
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
