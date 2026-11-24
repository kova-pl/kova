#include "keel/ir/lower.hpp"

#include <cstdlib>

namespace keel::ir {

std::string Lowerer::fresh_tmp(std::string_view prefix) {
    return std::string(prefix) + "_" + std::to_string(++tmp_counter_);
}

void Lowerer::emit_defers(size_t from_scope_idx, std::vector<IrStmtPtr>& out) {
    for (size_t s = defer_scopes_.size(); s > from_scope_idx; --s) {
        const auto& defers = defer_scopes_[s - 1];
        for (auto it = defers.rbegin(); it != defers.rend(); ++it) {
            out.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(*it)}}));
        }
    }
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
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (auto tid = sema_.symbols.lookup_type(s->name)) {
                mod.struct_types.push_back(*tid);
            }
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            if (auto tid = sema_.symbols.lookup_type(e->name)) {
                mod.enum_types.push_back(*tid);
            }
        } else if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->body.valid()) {
                mod.functions.push_back(lower_fn(*fn));
            }
        }
    }
    return mod;
}

IrFunction Lowerer::lower_fn(const FnDecl& fn) {
    IrFunction out;
    out.name = fn.name;
    const auto* sym = sema_.symbols.lookup_fn(fn.name);
    out.ret_type = sym ? sym->ret_type : sema_.types.void_type();
    for (size_t i = 0; i < fn.params.size(); ++i) {
        sema::SemTypeId pt = (sym && i < sym->param_types.size()) ? sym->param_types[i] : sema_.types.i64_type();
        out.params.push_back(IrParam{fn.params[i].name, pt});
    }

    defer_scopes_.clear();
    if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(fn.body.index).kind)) {
        out.body = lower_block_stmts(*blk, true);
    }
    return out;
}

std::vector<IrStmtPtr> Lowerer::lower_block_stmts(const BlockExpr& blk, bool is_fn_root) {
    std::vector<IrStmtPtr> stmts;
    const size_t my_scope = defer_scopes_.size();
    defer_scopes_.emplace_back();

    bool ended_with_return = false;
    for (auto sid : blk.stmts) {
        if (std::holds_alternative<ReturnStmt>(ast_.stmts.get(sid.index).kind)) {
            ended_with_return = true;
        }
        lower_stmt(sid, stmts);
    }

    if (blk.tail.valid()) {
        if (is_fn_root) {
            if (!defer_scopes_.back().empty()) {
                const std::string tmp = fresh_tmp("_ret");
                const auto rt = sema_.type_of(blk.tail);
                stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrLet{tmp, rt, false, lower_expr(blk.tail)}}));
                emit_defers(0, stmts);
                stmts.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrReturn{std::make_unique<IrExpr>(IrExpr{rt, IrVar{tmp}})}}));
            } else {
                stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrReturn{lower_expr(blk.tail)}}));
            }
            ended_with_return = true;
        } else {
            stmts.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(blk.tail)}}));
        }
    }

    if (!ended_with_return) {
        emit_defers(my_scope, stmts);
    }
    defer_scopes_.pop_back();
    return stmts;
}

void Lowerer::lower_stmt(StmtId id, std::vector<IrStmtPtr>& out) {
    const auto& node = ast_.stmts.get(id.index);
    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrLet{s.name, sema_.type_of(s.init), s.is_mut, lower_expr(s.init)}}));
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                out.push_back(std::make_unique<IrStmt>(
                    IrStmt{IrAssign{s.op, lower_expr(s.target), lower_expr(s.value)}}));
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                if (!defer_scopes_.empty()) {
                    defer_scopes_.back().push_back(s.expr);
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                bool any_defer = false;
                for (const auto& sc : defer_scopes_) {
                    if (!sc.empty()) { any_defer = true; break; }
                }
                if (s.value.valid() && any_defer) {
                    const std::string tmp = fresh_tmp("_ret");
                    const auto rt = sema_.type_of(s.value);
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrLet{tmp, rt, false, lower_expr(s.value)}}));
                    emit_defers(0, out);
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrReturn{std::make_unique<IrExpr>(IrExpr{rt, IrVar{tmp}})}}));
                } else {
                    emit_defers(0, out);
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrReturn{s.value.valid() ? lower_expr(s.value) : nullptr}}));
                }
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                std::vector<IrStmtPtr> body;
                if (auto* blk = std::get_if<BlockExpr>(&ast_.exprs.get(s.body.index).kind)) {
                    body = lower_block_stmts(*blk, false);
                }
                out.push_back(std::make_unique<IrStmt>(IrStmt{IrWhile{lower_expr(s.cond), std::move(body)}}));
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
                        }
                    }
                    out.push_back(std::make_unique<IrStmt>(
                        IrStmt{IrIf{lower_expr(ie->cond), std::move(then_s), std::move(else_s)}}));
                } else if (auto* we = std::get_if<WithExpr>(&ex.kind)) {
                    if (auto* wb = std::get_if<BlockExpr>(&ast_.exprs.get(we->body.index).kind)) {
                        out.push_back(std::make_unique<IrStmt>(IrStmt{IrBlock{lower_block_stmts(*wb, false)}}));
                    }
                } else if (auto* be = std::get_if<BlockExpr>(&ex.kind)) {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrBlock{lower_block_stmts(*be, false)}}));
                } else {
                    out.push_back(std::make_unique<IrStmt>(IrStmt{IrExprStmt{lower_expr(s.expr)}}));
                }
            } else {
                // Break / Continue / For (minimal Stage-0)
            }
        },
        node.kind);
}

IrExprPtr Lowerer::lower_expr(ExprId id) {
    const auto& node = ast_.exprs.get(id.index);
    const auto ty = sema_.type_of(id);

    return std::visit(
        [&](const auto& e) -> IrExprPtr {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                std::string clean;
                for (char c : e.text) if (c != '_') clean += c;
                return std::make_unique<IrExpr>(IrExpr{ty, IrIntLit{std::strtoll(clean.c_str(), nullptr, 0)}});
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrFloatLit{std::strtod(e.text.c_str(), nullptr)}});
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrStringLit{e.text}});
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrBoolLit{e.value}});
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                const std::string name = e.path.empty() ? "_" : e.path.back();
                if (name == "None") {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::None, nullptr}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVar{name}});
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwTry) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrTry{lower_expr(e.operand)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrUnary{e.op, lower_expr(e.operand)}});
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    return std::make_unique<IrExpr>(IrExpr{ty, IrOrelse{lower_expr(e.lhs), lower_expr(e.rhs)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrBinary{e.op, lower_expr(e.lhs), lower_expr(e.rhs)}});
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                if (auto* id_e = std::get_if<IdentExpr>(&ast_.exprs.get(e.callee.index).kind)) {
                    const std::string name = id_e->path.empty() ? "" : id_e->path.back();
                    if (name == "Ok" && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Ok, lower_expr(e.args[0])}});
                    }
                    if (name == "Err" && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Err, lower_expr(e.args[0])}});
                    }
                    if (name == "Some" && e.args.size() == 1) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrWrap{IrWrap::Kind::Some, lower_expr(e.args[0])}});
                    }
                    std::vector<IrExprPtr> args;
                    for (auto a : e.args) args.push_back(lower_expr(a));
                    return std::make_unique<IrExpr>(IrExpr{ty, IrCall{name, std::move(args)}});
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                const auto base_ty = sema_.type_of(e.base);
                if (base_ty < sema_.types.size()) {
                    if (auto* en = std::get_if<sema::EnumTypeSem>(&sema_.types.get(base_ty).kind)) {
                        return std::make_unique<IrExpr>(IrExpr{ty, IrEnumLit{en->name, e.field}});
                    }
                }
                return std::make_unique<IrExpr>(IrExpr{ty, IrField{lower_expr(e.base), e.field}});
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                IrStructLit sl;
                sl.struct_name = e.path.empty() ? "" : e.path.back();
                for (const auto& f : e.fields) {
                    sl.fields.emplace_back(f.name, lower_expr(f.value));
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
            } else {
                return std::make_unique<IrExpr>(IrExpr{ty, IrVoidLit{}});
            }
        },
        node.kind);
}

// ---------------- IR Dumper ----------------

namespace {

void pad(std::ostream& out, int d) {
    for (int i = 0; i < d; ++i) out << "  ";
}

void dump_ir_expr(const sema::TypePool& tp, const IrExpr& e, std::ostream& out) {
    std::visit(
        [&](const auto& v) {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, IrIntLit>) out << v.value;
            else if constexpr (std::is_same_v<T, IrFloatLit>) out << v.value;
            else if constexpr (std::is_same_v<T, IrStringLit>) out << v.value;
            else if constexpr (std::is_same_v<T, IrBoolLit>) out << (v.value ? "true" : "false");
            else if constexpr (std::is_same_v<T, IrVoidLit>) out << "void";
            else if constexpr (std::is_same_v<T, IrVar>) out << v.name;
            else if constexpr (std::is_same_v<T, IrEnumLit>) out << v.enum_name << "." << v.variant;
            else if constexpr (std::is_same_v<T, IrUnary>) {
                out << "(" << token_kind_name(v.op) << " ";
                dump_ir_expr(tp, *v.operand, out);
                out << ")";
            } else if constexpr (std::is_same_v<T, IrBinary>) {
                out << "(" << token_kind_name(v.op) << " ";
                dump_ir_expr(tp, *v.lhs, out);
                out << " ";
                dump_ir_expr(tp, *v.rhs, out);
                out << ")";
            } else if constexpr (std::is_same_v<T, IrCall>) {
                out << v.callee << "(";
                for (size_t i = 0; i < v.args.size(); ++i) {
                    if (i > 0) out << ", ";
                    dump_ir_expr(tp, *v.args[i], out);
                }
                out << ")";
            } else if constexpr (std::is_same_v<T, IrField>) {
                dump_ir_expr(tp, *v.base, out);
                out << "." << v.field;
            } else if constexpr (std::is_same_v<T, IrStructLit>) {
                out << v.struct_name << "{...}";
            } else if constexpr (std::is_same_v<T, IrWrap>) {
                const char* tag = v.kind == IrWrap::Kind::Ok ? "Ok"
                                : v.kind == IrWrap::Kind::Err ? "Err"
                                : v.kind == IrWrap::Kind::Some ? "Some" : "None";
                out << tag;
                if (v.value) {
                    out << "(";
                    dump_ir_expr(tp, *v.value, out);
                    out << ")";
                }
            } else if constexpr (std::is_same_v<T, IrTry>) {
                out << "try(";
                dump_ir_expr(tp, *v.expr, out);
                out << ")";
            } else if constexpr (std::is_same_v<T, IrOrelse>) {
                out << "orelse(";
                dump_ir_expr(tp, *v.lhs, out);
                out << ", ";
                dump_ir_expr(tp, *v.fallback, out);
                out << ")";
            } else if constexpr (std::is_same_v<T, IrCatch>) {
                out << "catch(";
                dump_ir_expr(tp, *v.lhs, out);
                out << " |" << v.err_binding << "| ...)";
            }
        },
        e.kind);
}

void dump_ir_stmts(const sema::TypePool& tp, const std::vector<IrStmtPtr>& stmts, std::ostream& out, int d) {
    for (const auto& s : stmts) {
        pad(out, d);
        std::visit(
            [&](const auto& v) {
                using T = std::decay_t<decltype(v)>;
                if constexpr (std::is_same_v<T, IrLet>) {
                    out << "let " << (v.is_mut ? "mut " : "") << v.name << ": " << tp.to_string(v.type) << " = ";
                    dump_ir_expr(tp, *v.init, out);
                    out << "\n";
                } else if constexpr (std::is_same_v<T, IrAssign>) {
                    dump_ir_expr(tp, *v.target, out);
                    out << " " << token_kind_name(v.op) << " ";
                    dump_ir_expr(tp, *v.value, out);
                    out << "\n";
                } else if constexpr (std::is_same_v<T, IrReturn>) {
                    out << "return";
                    if (v.value) {
                        out << " ";
                        dump_ir_expr(tp, *v.value, out);
                    }
                    out << "\n";
                } else if constexpr (std::is_same_v<T, IrExprStmt>) {
                    dump_ir_expr(tp, *v.expr, out);
                    out << "\n";
                } else if constexpr (std::is_same_v<T, IrBlock>) {
                    out << "block {\n";
                    dump_ir_stmts(tp, v.stmts, out, d + 1);
                    pad(out, d);
                    out << "}\n";
                } else if constexpr (std::is_same_v<T, IrIf>) {
                    out << "if ";
                    dump_ir_expr(tp, *v.cond, out);
                    out << " {\n";
                    dump_ir_stmts(tp, v.then_stmts, out, d + 1);
                    pad(out, d);
                    out << "}";
                    if (!v.else_stmts.empty()) {
                        out << " else {\n";
                        dump_ir_stmts(tp, v.else_stmts, out, d + 1);
                        pad(out, d);
                        out << "}";
                    }
                    out << "\n";
                } else if constexpr (std::is_same_v<T, IrWhile>) {
                    out << "while ";
                    dump_ir_expr(tp, *v.cond, out);
                    out << " {\n";
                    dump_ir_stmts(tp, v.body, out, d + 1);
                    pad(out, d);
                    out << "}\n";
                }
            },
            s->kind);
    }
}

}  // namespace

void dump_ir(const IrModule& mod, std::ostream& out) {
    out << "module " << (mod.package_name.empty() ? "<anon>" : mod.package_name) << "\n";
    for (const auto& fn : mod.functions) {
        out << "fn " << fn.name << "(";
        for (size_t i = 0; i < fn.params.size(); ++i) {
            if (i > 0) out << ", ";
            out << fn.params[i].name << ": " << mod.types->to_string(fn.params[i].type);
        }
        out << ") -> " << mod.types->to_string(fn.ret_type) << " {\n";
        dump_ir_stmts(*mod.types, fn.body, out, 1);
        out << "}\n";
    }
}

}  // namespace keel::ir
