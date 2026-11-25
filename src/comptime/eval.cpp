#include "keel/comptime/eval.hpp"
#include "annotation_pipeline.hpp"

#include <cstdlib>
#include <limits>

namespace keel::comptime {
void ComptimeEngine::run_annotation_pipeline(FileAst& file) {
    AnnotationPipeline(ast_, diag_, cfg_).run(file);
}

std::vector<std::string> ComptimeEngine::meta_fields(const FileAst& file, const std::string& struct_name) const {
    std::vector<std::string> out;
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (s->name == struct_name) {
                for (const auto& f : s->fields) out.push_back(f.name);
                return out;
            }
        }
    }
    return out;
}

bool ComptimeEngine::check_step(Span span) {
    if (++steps_ > cfg_.max_steps) {
        diag_.error("E0234", span, "comptime evaluation exceeded step budget (" + std::to_string(cfg_.max_steps) + ")");
        return false;
    }
    return true;
}

ComptimeValue ComptimeEngine::eval_fn(const FileAst& file, const std::string& fn_name,
                                      const std::vector<ComptimeValue>& args) {
    steps_ = 0;
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->name == fn_name && fn->body.valid()) {
                std::unordered_map<std::string, ComptimeValue> env;
                for (size_t i = 0; i < fn->params.size() && i < args.size(); ++i) {
                    env[fn->params[i].name] = args[i];
                }
                bool returned = false;
                ComptimeValue ret_val;
                ComptimeValue tail = eval_expr(fn->body, env, returned, ret_val, 0);
                return returned ? ret_val : tail;
            }
        }
    }
    return std::monostate{};
}

void ComptimeEngine::eval_stmt(StmtId id, std::unordered_map<std::string, ComptimeValue>& env,
                               bool& returned, ComptimeValue& ret_val, uint32_t depth) {
    if (!id.valid() || returned) return;
    const auto& node = ast_.stmts.get(id.index);
    if (!check_step(node.span)) { returned = true; return; }

    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                env[s.name] = eval_expr(s.init, env, returned, ret_val, depth);
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                ComptimeValue v = eval_expr(s.value, env, returned, ret_val, depth);
                if (auto* id_e = std::get_if<IdentExpr>(&ast_.exprs.get(s.target.index).kind)) {
                    if (id_e->path.size() == 1) {
                        if (s.op == TokenKind::Eq) {
                            env[id_e->path[0]] = v;
                        } else if (s.op == TokenKind::PlusEq && std::holds_alternative<int64_t>(env[id_e->path[0]]) &&
                                   std::holds_alternative<int64_t>(v)) {
                            env[id_e->path[0]] = std::get<int64_t>(env[id_e->path[0]]) + std::get<int64_t>(v);
                        }
                    }
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                ret_val = s.value.valid() ? eval_expr(s.value, env, returned, ret_val, depth) : ComptimeValue{};
                returned = true;
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                while (!returned) {
                    if (!check_step(node.span)) { returned = true; return; }
                    ComptimeValue c = eval_expr(s.cond, env, returned, ret_val, depth);
                    if (!std::holds_alternative<bool>(c) || !std::get<bool>(c)) break;
                    (void)eval_expr(s.body, env, returned, ret_val, depth);
                }
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                (void)eval_expr(s.expr, env, returned, ret_val, depth);
            }
        },
        node.kind);
}

ComptimeValue ComptimeEngine::eval_expr(ExprId id, std::unordered_map<std::string, ComptimeValue>& env,
                                        bool& returned, ComptimeValue& ret_val, uint32_t depth) {
    if (!id.valid() || returned) return {};
    const auto& node = ast_.exprs.get(id.index);
    if (!check_step(node.span)) { returned = true; return {}; }
    if (depth > cfg_.max_depth) {
        diag_.error("E0234", node.span, "comptime recursion depth limit exceeded");
        returned = true;
        return {};
    }

    return std::visit(
        [&](const auto& e) -> ComptimeValue {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                return static_cast<int64_t>(std::strtoll(e.text.c_str(), nullptr, 0));
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return e.value;
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                if (e.text.size() >= 2 && e.text.front() == '"' && e.text.back() == '"')
                    return e.text.substr(1, e.text.size() - 2);
                return e.text;
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (e.path.size() == 1 && env.contains(e.path[0])) return env[e.path[0]];
                return {};
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                ComptimeValue lv = eval_expr(e.lhs, env, returned, ret_val, depth + 1);
                ComptimeValue rv = eval_expr(e.rhs, env, returned, ret_val, depth + 1);
                if (returned) return {};
                if (e.op == TokenKind::PlusPlus && std::holds_alternative<std::string>(lv) &&
                    std::holds_alternative<std::string>(rv)) {
                    return std::get<std::string>(lv) + std::get<std::string>(rv);
                }
                if (std::holds_alternative<int64_t>(lv) && std::holds_alternative<int64_t>(rv)) {
                    int64_t a = std::get<int64_t>(lv), b = std::get<int64_t>(rv);
                    int64_t res = 0;
                    auto add_ovf = [](int64_t x, int64_t y, int64_t* out) -> bool {
#if defined(_MSC_VER) && !defined(__clang__)
                        if ((y > 0 && x > INT64_MAX - y) || (y < 0 && x < INT64_MIN - y)) return true;
                        *out = x + y;
                        return false;
#else
                        return __builtin_add_overflow(x, y, out);
#endif
                    };
                    auto sub_ovf = [](int64_t x, int64_t y, int64_t* out) -> bool {
#if defined(_MSC_VER) && !defined(__clang__)
                        if ((y < 0 && x > INT64_MAX + y) || (y > 0 && x < INT64_MIN + y)) return true;
                        *out = x - y;
                        return false;
#else
                        return __builtin_sub_overflow(x, y, out);
#endif
                    };
                    auto mul_ovf = [](int64_t x, int64_t y, int64_t* out) -> bool {
#if defined(_MSC_VER) && !defined(__clang__)
                        if (x == 0 || y == 0) { *out = 0; return false; }
                        if (x == -1 && y == INT64_MIN) return true;
                        if (y == -1 && x == INT64_MIN) return true;
                        if (x > 0) {
                            if (y > 0 && x > INT64_MAX / y) return true;
                            if (y < 0 && y < INT64_MIN / x) return true;
                        } else {
                            if (y > 0 && x < INT64_MIN / y) return true;
                            if (y < 0 && x < INT64_MAX / y) return true;
                        }
                        *out = x * y;
                        return false;
#else
                        return __builtin_mul_overflow(x, y, out);
#endif
                    };
                    switch (e.op) {
                        case TokenKind::Plus:
                            if (add_ovf(a, b, &res)) {
                                diag_.error("E0233", node.span, "comptime integer addition overflow");
                                returned = true;
                                return {};
                            }
                            return res;
                        case TokenKind::Minus:
                            if (sub_ovf(a, b, &res)) {
                                diag_.error("E0233", node.span, "comptime integer subtraction overflow");
                                returned = true;
                                return {};
                            }
                            return res;
                        case TokenKind::Star:
                            if (mul_ovf(a, b, &res)) {
                                diag_.error("E0233", node.span, "comptime integer multiplication overflow");
                                returned = true;
                                return {};
                            }
                            return res;
                        case TokenKind::Slash:
                            if (b == 0) {
                                diag_.error("E0232", node.span, "comptime division by zero");
                                returned = true;
                                return {};
                            }
                            return a / b;
                        case TokenKind::Lt: return a < b;
                        case TokenKind::Le: return a <= b;
                        case TokenKind::Gt: return a > b;
                        case TokenKind::Ge: return a >= b;
                        case TokenKind::EqEq: return a == b;
                        case TokenKind::BangEq: return a != b;
                        default: break;
                    }
                }
                return {};
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                for (auto s : e.stmts) {
                    eval_stmt(s, env, returned, ret_val, depth + 1);
                    if (returned) return ret_val;
                }
                return e.tail.valid() ? eval_expr(e.tail, env, returned, ret_val, depth + 1) : ComptimeValue{};
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                ComptimeValue c = eval_expr(e.cond, env, returned, ret_val, depth + 1);
                if (std::holds_alternative<bool>(c) && std::get<bool>(c)) {
                    return eval_expr(e.then_branch, env, returned, ret_val, depth + 1);
                }
                if (e.else_branch.valid()) return eval_expr(e.else_branch, env, returned, ret_val, depth + 1);
                return {};
            } else {
                return {};
            }
        },
        node.kind);
}


bool ComptimeEngine::MetaBuilder::set_field(const std::string& name, std::string& err) {
    bool known = false;
    for (const auto& f : required_fields) {
        if (f == name) { known = true; break; }
    }
    if (!known) {
        err = "meta.builder[" + struct_name + "]: unknown field `" + name + "`";
        return false;
    }
    if (!initialized_fields.insert(name).second) {
        err = "meta.builder[" + struct_name + "]: duplicate initialization of field `" + name + "`";
        return false;
    }
    return true;
}

bool ComptimeEngine::MetaBuilder::finish(std::string& err) const {
    for (const auto& f : required_fields) {
        if (!initialized_fields.contains(f)) {
            err = "meta.builder[" + struct_name + "]: missing initialization for field `" + f + "`";
            return false;
        }
    }
    return true;
}

ComptimeEngine::MetaBuilder ComptimeEngine::make_builder(const FileAst& file,
                                                         const std::string& struct_name) const {
    MetaBuilder b;
    b.struct_name = struct_name;
    b.required_fields = meta_fields(file, struct_name);
    return b;
}

std::string ComptimeEngine::expand_derive_copy_from(const FileAst& file,
                                                    const std::string& struct_name) const {
    auto fields = meta_fields(file, struct_name);
    if (fields.empty()) return {};
    std::string out = "impl " + struct_name + " {\n    pub fn copy_from(self) " + struct_name + " {\n        return " + struct_name + " {\n";
    for (const auto& f : fields) {
        out += "            " + f + ": self." + f + ",\n";
    }
    out += "        }\n    }\n}\n";
    return out;
}

bool ComptimeEngine::validate_sql_identifier(std::string_view ident) noexcept {
    if (ident.empty()) return false;
    unsigned char first = static_cast<unsigned char>(ident[0]);
    if (!((first >= 'a' && first <= 'z') || (first >= 'A' && first <= 'Z') || first == '_')) return false;
    for (size_t i = 1; i < ident.size(); ++i) {
        unsigned char ch = static_cast<unsigned char>(ident[i]);
        bool ok = (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                  (ch >= '0' && ch <= '9') || ch == '_';
        if (!ok) return false;
    }
    return true;
}

std::string ComptimeEngine::build_static_sql_select(const FileAst& file,
                                                    const std::string& struct_name,
                                                    std::string_view table_name,
                                                    std::string& err) const {
    if (!validate_sql_identifier(table_name)) {
        err = "invalid SQL table identifier `" + std::string(table_name) + "`";
        return {};
    }
    auto fields = meta_fields(file, struct_name);
    if (fields.empty()) {
        err = "struct `" + struct_name + "` has no fields for SQL projection";
        return {};
    }
    std::string sql = "SELECT ";
    for (size_t i = 0; i < fields.size(); ++i) {
        if (!validate_sql_identifier(fields[i])) {
            err = "invalid SQL column identifier `" + fields[i] + "`";
            return {};
        }
        if (i > 0) sql += ", ";
        sql += fields[i];
    }
    sql += " FROM " + std::string(table_name);
    return sql;
}

}  // namespace keel::comptime
