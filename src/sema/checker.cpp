#include "keel/sema/checker.hpp"

#include <algorithm>

namespace keel::sema {

void Checker::register_builtins() {
    res_.symbols.define_type("void", res_.types.void_type());
    res_.symbols.define_type("bool", res_.types.bool_type());
    res_.symbols.define_type("i64", res_.types.i64_type());
    res_.symbols.define_type("i32", res_.types.i64_type());
    res_.symbols.define_type("u64", res_.types.i64_type());
    res_.symbols.define_type("usize", res_.types.i64_type());
    res_.symbols.define_type("f64", res_.types.f64_type());
    res_.symbols.define_type("f32", res_.types.f64_type());
    res_.symbols.define_type("String", res_.types.string_type());

    res_.symbols.define_fn(FnSymbol{"println", {"msg"}, {res_.types.string_type()}, res_.types.void_type(), true, {}});
    res_.symbols.define_fn(FnSymbol{"print_str", {"msg"}, {res_.types.string_type()}, res_.types.void_type(), true, {}});
    res_.symbols.define_fn(FnSymbol{"print_i64", {"v"}, {res_.types.i64_type()}, res_.types.void_type(), true, {}});
    res_.symbols.define_fn(FnSymbol{"print_bool", {"b"}, {res_.types.bool_type()}, res_.types.void_type(), true, {}});
    res_.symbols.define_fn(FnSymbol{"assert_eq", {"a", "b"}, {res_.types.i64_type(), res_.types.i64_type()}, res_.types.void_type(), true, {}});
}

SemTypeId Checker::resolve_type(TypeId id) {
    if (!id.valid()) return res_.types.void_type();
    const auto& node = ast_.types.get(id.index);
    return std::visit(
        [&](const auto& v) -> SemTypeId {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, VoidType>) {
                return res_.types.void_type();
            } else if constexpr (std::is_same_v<T, ErrorType>) {
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, NamedType>) {
                if (v.path.empty()) return res_.types.error_type();
                const std::string& name = v.path.back();
                if (name == "Option") {
                    SemTypeId inner = v.type_args.empty() ? res_.types.unknown_type()
                                                          : resolve_type(v.type_args[0]);
                    return res_.types.make_option(inner);
                }
                if (name == "Result") {
                    SemTypeId ok = v.type_args.size() >= 1 ? resolve_type(v.type_args[0])
                                                           : res_.types.unknown_type();
                    SemTypeId err = v.type_args.size() >= 2 ? resolve_type(v.type_args[1])
                                                            : res_.types.unknown_type();
                    return res_.types.make_result(ok, err);
                }
                if (auto found = res_.symbols.lookup_type(name)) {
                    return *found;
                }
                diag_.error("E0201", node.span, "unknown type `" + name + "`");
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, UnionType>) {
                // Stage-0 simplification: represent error union by its first member if uniform, else i64 tag.
                if (!v.members.empty()) return resolve_type(v.members[0]);
                return res_.types.error_type();
            } else {
                return res_.types.unknown_type();
            }
        },
        node.kind);
}

void Checker::collect_decls(const FileAst& file) {
    // First register all struct/enum names so fields & signatures can reference them in any order.
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            bool is_val = std::any_of(s->annotations.begin(), s->annotations.end(),
                                      [](const Annotation& a) { return a.name == "value"; });
            SemTypeId tid = res_.types.add(SemType{StructTypeSem{s->name, is_val, {}}});
            res_.symbols.define_type(s->name, tid);
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            EnumTypeSem es;
            es.name = e->name;
            for (const auto& v : e->variants) es.variants.push_back(v.name);
            SemTypeId tid = res_.types.add(SemType{std::move(es)});
            res_.symbols.define_type(e->name, tid);
        }
    }

    // Populate struct fields, type aliases, and function signatures.
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (auto tid = res_.symbols.lookup_type(s->name)) {
                auto& st = std::get<StructTypeSem>(res_.types.get(*tid).kind);
                for (const auto& f : s->fields) {
                    st.fields.push_back(StructFieldSem{f.name, resolve_type(f.type)});
                }
            }
        } else if (auto* ta = std::get_if<TypeAliasDecl>(&d.kind)) {
            res_.symbols.define_type(ta->name, resolve_type(ta->target));
        } else if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            FnSymbol sym;
            sym.name = fn->name;
            sym.span = d.span;
            for (const auto& p : fn->params) {
                sym.param_names.push_back(p.name);
                sym.param_types.push_back(resolve_type(p.type));
            }
            sym.ret_type = fn->ret_type.valid() ? resolve_type(fn->ret_type) : res_.types.void_type();
            res_.decl_ret_types[did.index] = sym.ret_type;
            res_.symbols.define_fn(std::move(sym));
        }
    }
}

SemaResult Checker::check(const FileAst& file) {
    register_builtins();
    collect_decls(file);

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->body.valid()) {
                check_fn_body(*fn);
            }
        }
    }
    return std::move(res_);
}

void Checker::check_fn_body(const FnDecl& fn) {
    const auto* sym = res_.symbols.lookup_fn(fn.name);
    current_fn_ret_ = sym ? sym->ret_type : res_.types.void_type();

    res_.symbols.push_scope();
    for (size_t i = 0; i < fn.params.size(); ++i) {
        SemTypeId pt = (sym && i < sym->param_types.size()) ? sym->param_types[i] : res_.types.unknown_type();
        res_.symbols.define_var(VarSymbol{fn.params[i].name, pt, fn.params[i].is_mut, fn.params[i].span});
    }

    SemTypeId body_t = check_expr(fn.body, current_fn_ret_);
    if (current_fn_ret_ == res_.types.void_type() && res_.types.is_result(body_t)) {
        diag_.error("E0204", ast_.exprs.get(fn.body.index).span,
                    "unhandled `" + res_.types.to_string(body_t) + "`",
                    "handle the Result with `try`, `catch |e| { ... }`, or `return`");
    }
    if (current_fn_ret_ != res_.types.void_type() && body_t != res_.types.void_type() &&
        !res_.types.compatible(current_fn_ret_, body_t)) {
        diag_.error("E0202", ast_.exprs.get(fn.body.index).span,
                    "function `" + fn.name + "` expects return type `" +
                        res_.types.to_string(current_fn_ret_) + "`, got `" +
                        res_.types.to_string(body_t) + "`");
    }
    res_.symbols.pop_scope();
}

bool Checker::is_lvalue_mutable(ExprId id, Span span) {
    if (!id.valid()) return false;
    const auto& e = ast_.exprs.get(id.index);
    if (auto* v = std::get_if<IdentExpr>(&e.kind)) {
        if (v->path.size() == 1) {
            const auto* sym = res_.symbols.lookup_var(v->path[0]);
            if (!sym) return false;
            if (!sym->is_mut) {
                diag_.error("E0203", span,
                            "cannot assign to immutable binding `" + sym->name + "`",
                            "declare with `let mut " + sym->name + "` to allow mutation");
                return false;
            }
            return true;
        }
    } else if (auto* f = std::get_if<FieldExpr>(&e.kind)) {
        SemTypeId base_t = res_.type_of(f->base);
        if (base_t < res_.types.size()) {
            if (auto* st = std::get_if<StructTypeSem>(&res_.types.get(base_t).kind)) {
                if (st->is_value) {
                    diag_.error("E0203", span,
                                "cannot mutate field `" + f->field + "` of `@value` struct `" + st->name + "`",
                                "`@value` structs are deeply immutable; construct a new value instead");
                    return false;
                }
            }
        }
        return is_lvalue_mutable(f->base, span);
    }
    return true;
}

void Checker::check_stmt(StmtId id) {
    if (!id.valid()) return;
    const auto& node = ast_.stmts.get(id.index);
    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                SemTypeId declared = s.type.valid() ? resolve_type(s.type) : kInvalidType;
                SemTypeId init_t = check_expr(s.init, declared);
                SemTypeId final_t = (declared != kInvalidType) ? declared : init_t;
                if (declared != kInvalidType && !res_.types.compatible(declared, init_t)) {
                    diag_.error("E0202", node.span,
                                "type mismatch in `let " + s.name + "`: expected `" +
                                    res_.types.to_string(declared) + "`, found `" +
                                    res_.types.to_string(init_t) + "`");
                }
                if (s.name != "_") {
                    res_.symbols.define_var(VarSymbol{s.name, final_t, s.is_mut, node.span});
                }
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                SemTypeId lhs_t = check_expr(s.target);
                (void)is_lvalue_mutable(s.target, node.span);
                SemTypeId rhs_t = check_expr(s.value, lhs_t);
                if (!res_.types.compatible(lhs_t, rhs_t)) {
                    diag_.error("E0202", node.span,
                                "cannot assign `" + res_.types.to_string(rhs_t) + "` to `" +
                                    res_.types.to_string(lhs_t) + "`");
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                SemTypeId val_t = s.value.valid() ? check_expr(s.value, current_fn_ret_)
                                                  : res_.types.void_type();
                if (!res_.types.compatible(current_fn_ret_, val_t)) {
                    diag_.error("E0202", node.span,
                                "return type mismatch: expected `" + res_.types.to_string(current_fn_ret_) +
                                    "`, found `" + res_.types.to_string(val_t) + "`");
                }
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                (void)check_expr(s.expr);
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                SemTypeId cond_t = check_expr(s.cond, res_.types.bool_type());
                if (!res_.types.compatible(cond_t, res_.types.bool_type())) {
                    diag_.error("E0202", ast_.exprs.get(s.cond.index).span,
                                "`while` condition must be `bool`, found `" + res_.types.to_string(cond_t) + "`");
                }
                (void)check_expr(s.body);
            } else if constexpr (std::is_same_v<T, ForStmt>) {
                (void)check_expr(s.iter);
                res_.symbols.push_scope();
                if (s.binding != "_") {
                    res_.symbols.define_var(VarSymbol{s.binding, res_.types.i64_type(), false, node.span});
                }
                (void)check_expr(s.body);
                res_.symbols.pop_scope();
            } else if constexpr (std::is_same_v<T, BreakStmt> || std::is_same_v<T, ContinueStmt>) {
                // ok
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                SemTypeId et = check_expr(s.expr);
                if (res_.types.is_result(et)) {
                    diag_.error("E0204", node.span,
                                "unhandled `" + res_.types.to_string(et) + "`",
                                "handle the Result with `try`, `catch |e| { ... }`, or `return`");
                }
            }
        },
        node.kind);
}

SemTypeId Checker::check_expr(ExprId id, SemTypeId expected) {
    if (!id.valid()) return res_.types.void_type();
    const auto& node = ast_.exprs.get(id.index);

    SemTypeId out = std::visit(
        [&](const auto& e) -> SemTypeId {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                return res_.types.i64_type();
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                return res_.types.f64_type();
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                return res_.types.string_type();
            } else if constexpr (std::is_same_v<T, CharExpr>) {
                return res_.types.i64_type();
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return res_.types.bool_type();
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                return res_.types.void_type();
            } else if constexpr (std::is_same_v<T, ContextExpr>) {
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (e.path.size() == 1) {
                    const auto& name = e.path[0];
                    if (name == "None") {
                        if (expected != kInvalidType && res_.types.is_option(expected)) {
                            return expected;
                        }
                        return res_.types.make_option(res_.types.unknown_type());
                    }
                    if (const auto* var = res_.symbols.lookup_var(name)) {
                        return var->type;
                    }
                    if (const auto* fn = res_.symbols.lookup_fn(name)) {
                        return res_.types.add(SemType{FnTypeSem{fn->param_types, fn->ret_type}});
                    }
                    if (auto tid = res_.symbols.lookup_type(name)) {
                        return *tid;
                    }
                    diag_.error("E0201", node.span, "undefined identifier `" + name + "`");
                    return res_.types.error_type();
                }
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwTry) {
                    SemTypeId inner = check_expr(e.operand);
                    if (!res_.types.is_result(inner)) {
                        if (!res_.types.is_error(inner)) {
                            diag_.error("E0205", node.span,
                                        "`try` requires a `Result[T, E]` operand, found `" +
                                            res_.types.to_string(inner) + "`");
                        }
                        return res_.types.error_type();
                    }
                    if (!res_.types.is_result(current_fn_ret_)) {
                        diag_.error("E0205", node.span,
                                    "`try` can only be used inside a function returning `Result[T, E]`");
                    }
                    return std::get<ResultTypeSem>(res_.types.get(inner).kind).ok;
                }
                SemTypeId op_t = check_expr(e.operand, expected);
                if (e.op == TokenKind::Bang) return res_.types.bool_type();
                return op_t;
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    SemTypeId lt = check_expr(e.lhs);
                    if (!res_.types.is_option(lt)) {
                        if (!res_.types.is_error(lt)) {
                            diag_.error("E0206", node.span,
                                        "`orelse` requires an `Option[T]` left-hand side, found `" +
                                            res_.types.to_string(lt) + "`");
                        }
                        return res_.types.error_type();
                    }
                    SemTypeId inner = std::get<OptionTypeSem>(res_.types.get(lt).kind).inner;
                    SemTypeId rt = check_expr(e.rhs, inner);
                    if (!res_.types.compatible(inner, rt)) {
                        diag_.error("E0202", node.span,
                                    "`orelse` fallback type `" + res_.types.to_string(rt) +
                                        "` does not match `" + res_.types.to_string(inner) + "`");
                    }
                    return inner != res_.types.unknown_type() ? inner : rt;
                }
                SemTypeId lt = check_expr(e.lhs);
                SemTypeId rt = check_expr(e.rhs, lt);
                switch (e.op) {
                    case TokenKind::EqEq:
                    case TokenKind::BangEq:
                    case TokenKind::Lt:
                    case TokenKind::Le:
                    case TokenKind::Gt:
                    case TokenKind::Ge:
                    case TokenKind::AmpAmp:
                    case TokenKind::PipePipe:
                        return res_.types.bool_type();
                    default:
                        if (!res_.types.compatible(lt, rt)) {
                            diag_.error("E0202", node.span,
                                        "binary operator `" + std::string(token_kind_name(e.op)) +
                                            "` type mismatch: `" + res_.types.to_string(lt) +
                                            "` vs `" + res_.types.to_string(rt) + "`");
                        }
                        return lt;
                }
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                (void)check_expr(e.expr);
                return resolve_type(e.target);
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                // Builtin algebraic constructors: Ok(v), Err(e), Some(v)
                if (auto* id_e = std::get_if<IdentExpr>(&ast_.exprs.get(e.callee.index).kind)) {
                    if (id_e->path.size() == 1) {
                        const auto& name = id_e->path[0];
                        if (name == "Ok" && e.args.size() == 1) {
                            SemTypeId ok_exp = (expected != kInvalidType && res_.types.is_result(expected))
                                                   ? std::get<ResultTypeSem>(res_.types.get(expected).kind).ok
                                                   : kInvalidType;
                            SemTypeId err_t = (expected != kInvalidType && res_.types.is_result(expected))
                                                  ? std::get<ResultTypeSem>(res_.types.get(expected).kind).err
                                                  : res_.types.unknown_type();
                            SemTypeId vt = check_expr(e.args[0], ok_exp);
                            return res_.types.make_result(vt, err_t);
                        }
                        if (name == "Err" && e.args.size() == 1) {
                            SemTypeId ok_t = (expected != kInvalidType && res_.types.is_result(expected))
                                                 ? std::get<ResultTypeSem>(res_.types.get(expected).kind).ok
                                                 : res_.types.unknown_type();
                            SemTypeId err_exp = (expected != kInvalidType && res_.types.is_result(expected))
                                                    ? std::get<ResultTypeSem>(res_.types.get(expected).kind).err
                                                    : kInvalidType;
                            SemTypeId et = check_expr(e.args[0], err_exp);
                            return res_.types.make_result(ok_t, et);
                        }
                        if (name == "Some" && e.args.size() == 1) {
                            SemTypeId in_exp = (expected != kInvalidType && res_.types.is_option(expected))
                                                   ? std::get<OptionTypeSem>(res_.types.get(expected).kind).inner
                                                   : kInvalidType;
                            SemTypeId vt = check_expr(e.args[0], in_exp);
                            return res_.types.make_option(vt);
                        }
                        if (const auto* fn = res_.symbols.lookup_fn(name)) {
                            if (e.args.size() != fn->param_types.size()) {
                                diag_.error("E0202", node.span,
                                            "function `" + name + "` expects " +
                                                std::to_string(fn->param_types.size()) + " arg(s), got " +
                                                std::to_string(e.args.size()));
                            }
                            for (size_t i = 0; i < e.args.size(); ++i) {
                                SemTypeId pexp = i < fn->param_types.size() ? fn->param_types[i] : kInvalidType;
                                SemTypeId at = check_expr(e.args[i], pexp);
                                if (pexp != kInvalidType && !res_.types.compatible(pexp, at)) {
                                    diag_.error("E0202", ast_.exprs.get(e.args[i].index).span,
                                                "argument " + std::to_string(i + 1) + " of `" + name +
                                                    "` expects `" + res_.types.to_string(pexp) + "`, got `" +
                                                    res_.types.to_string(at) + "`");
                                }
                            }
                            return fn->ret_type;
                        }
                        diag_.error("E0201", node.span, "undefined function `" + name + "`");
                        return res_.types.error_type();
                    }
                }
                (void)check_expr(e.callee);
                for (auto a : e.args) (void)check_expr(a);
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                SemTypeId base_t = check_expr(e.base);
                if (base_t < res_.types.size()) {
                    if (auto* st = std::get_if<StructTypeSem>(&res_.types.get(base_t).kind)) {
                        for (const auto& f : st->fields) {
                            if (f.name == e.field) return f.type;
                        }
                        diag_.error("E0201", node.span,
                                    "struct `" + st->name + "` has no field `" + e.field + "`");
                        return res_.types.error_type();
                    }
                    if (auto* en = std::get_if<EnumTypeSem>(&res_.types.get(base_t).kind)) {
                        if (std::find(en->variants.begin(), en->variants.end(), e.field) != en->variants.end()) {
                            return base_t;
                        }
                        diag_.error("E0201", node.span,
                                    "enum `" + en->name + "` has no variant `" + e.field + "`");
                        return res_.types.error_type();
                    }
                }
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                if (e.path.empty()) return res_.types.error_type();
                auto tid = res_.symbols.lookup_type(e.path.back());
                if (!tid) {
                    diag_.error("E0201", node.span, "unknown struct `" + e.path.back() + "`");
                    return res_.types.error_type();
                }
                const auto* st = std::get_if<StructTypeSem>(&res_.types.get(*tid).kind);
                for (const auto& f : e.fields) {
                    SemTypeId fexp = kInvalidType;
                    if (st) {
                        for (const auto& sf : st->fields) {
                            if (sf.name == f.name) fexp = sf.type;
                        }
                    }
                    SemTypeId vt = check_expr(f.value, fexp);
                    if (fexp != kInvalidType && !res_.types.compatible(fexp, vt)) {
                        diag_.error("E0202", node.span,
                                    "field `" + f.name + "` expects `" + res_.types.to_string(fexp) +
                                        "`, got `" + res_.types.to_string(vt) + "`");
                    }
                }
                return *tid;
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                SemTypeId lt = check_expr(e.lhs);
                if (!res_.types.is_result(lt)) {
                    if (!res_.types.is_error(lt)) {
                        diag_.error("E0207", node.span,
                                    "`catch` requires a `Result[T, E]` left-hand side, found `" +
                                        res_.types.to_string(lt) + "`");
                    }
                    return res_.types.error_type();
                }
                const auto rt = std::get<ResultTypeSem>(res_.types.get(lt).kind);
                res_.symbols.push_scope();
                if (!e.err_binding.empty() && e.err_binding != "_") {
                    res_.symbols.define_var(VarSymbol{e.err_binding, rt.err, false, node.span});
                }
                (void)check_expr(e.handler, rt.ok);
                res_.symbols.pop_scope();
                return rt.ok;
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                res_.symbols.push_scope();
                for (auto s : e.stmts) check_stmt(s);
                SemTypeId tail_t = e.tail.valid() ? check_expr(e.tail, expected) : res_.types.void_type();
                res_.symbols.pop_scope();
                return tail_t;
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                SemTypeId ct = check_expr(e.cond, res_.types.bool_type());
                if (!res_.types.compatible(ct, res_.types.bool_type())) {
                    diag_.error("E0202", ast_.exprs.get(e.cond.index).span,
                                "`if` condition must be `bool`, found `" + res_.types.to_string(ct) + "`");
                }
                SemTypeId tt = check_expr(e.then_branch, expected);
                if (e.else_branch.valid()) {
                    (void)check_expr(e.else_branch, tt);
                }
                return tt;
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                res_.symbols.push_scope();
                for (const auto& b : e.bindings) {
                    (void)check_expr(b.value);
                }
                SemTypeId bt = check_expr(e.body, expected);
                res_.symbols.pop_scope();
                return bt;
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                (void)check_expr(e.scrutinee);
                SemTypeId arm_t = res_.types.void_type();
                for (const auto& arm : e.arms) {
                    arm_t = check_expr(arm.body, expected);
                }
                return arm_t;
            } else {
                return res_.types.unknown_type();
            }
        },
        node.kind);

    res_.expr_types[id.index] = out;
    return out;
}

}  // namespace keel::sema
