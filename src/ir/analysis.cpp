#include "keel/ir/analysis.hpp"

#include <algorithm>
#include <sstream>

namespace keel::ir {

std::string MgrGraph::to_json() const {
    std::ostringstream ss;
    ss << "{\"edges\":[";
    for (size_t i = 0; i < edges.size(); ++i) {
        if (i > 0) ss << ",";
        ss << "{\"from\":\"" << edges[i].holder_role
           << "\",\"to\":\"" << edges[i].target_role
           << "\",\"fn\":\"" << edges[i].fn_name
           << "\",\"field\":\"" << edges[i].field_name
           << "\",\"kind\":\"" << (edges[i].is_unknown ? "unknown" : "may-hold") << "\"}";
    }
    ss << "]}\n";
    return ss.str();
}


std::string MgrGraph::to_dot() const {
    std::ostringstream ss;
    ss << "digraph mgr_graph {\n";
    for (const auto& e : edges) {
        ss << "  \"" << e.holder_role << "\" -> \"" << e.target_role
           << "\" [label=\"" << e.fn_name << "." << e.field_name << "\"];\n";
    }
    ss << "}\n";
    return ss.str();
}

std::string MgrGraph::to_mermaid() const {
    std::ostringstream ss;
    ss << "graph TD\n";
    for (const auto& e : edges) {
        ss << "  " << e.holder_role << " -->|" << e.fn_name << "." << e.field_name << "| " << e.target_role << "\n";
    }
    return ss.str();
}

namespace {

int role_rank(const MgrPolicy& policy, const std::string& role) {
    for (size_t i = 0; i < policy.lifetime_order.size(); ++i) {
        if (policy.lifetime_order[i] == role) return static_cast<int>(i);
    }
    return -1;
}

// Visit operands in evaluation order, including the lowered cleanup paths.
struct TirVisitor {
    virtual ~TirVisitor() = default;

    void expr(const IrExprPtr& node) { if (node) expression(*node); }
    void stmts(const std::vector<IrStmtPtr>& nodes) {
        for (const auto& node : nodes) statement(*node);
    }
    void exprs(const std::vector<IrExprPtr>& nodes) {
        for (const auto& node : nodes) expr(node);
    }

    virtual void statement(const IrStmt& node) {
        std::visit([&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, IrLet> || std::is_same_v<T, IrLetPattern>) {
                expr(s.init);
            } else if constexpr (std::is_same_v<T, IrAssign>) {
                expr(s.target); expr(s.value);
            } else if constexpr (std::is_same_v<T, IrReturn> || std::is_same_v<T, IrYield>) {
                expr(s.value);
                if constexpr (std::is_same_v<T, IrYield>) stmts(s.cleanup_on_drop);
            } else if constexpr (std::is_same_v<T, IrExprStmt>) {
                expr(s.expr);
            } else if constexpr (std::is_same_v<T, IrBlock>) {
                stmts(s.stmts);
            } else if constexpr (std::is_same_v<T, IrIf>) {
                expr(s.cond); stmts(s.then_stmts); stmts(s.else_stmts);
            } else if constexpr (std::is_same_v<T, IrWhile>) {
                expr(s.cond); stmts(s.body);
            } else if constexpr (std::is_same_v<T, IrForRange>) {
                expr(s.start); expr(s.end); stmts(s.body);
            } else if constexpr (std::is_same_v<T, IrForGenerator>) {
                exprs(s.arguments); stmts(s.body); stmts(s.cleanup_on_error);
            }
        }, node.kind);
    }

    virtual void expression(const IrExpr& node) {
        std::visit([&](const auto& e) {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IrBinary> || std::is_same_v<T, IrIntOp>) {
                expr(e.lhs); expr(e.rhs);
            } else if constexpr (std::is_same_v<T, IrUnary>) {
                expr(e.operand);
            } else if constexpr (std::is_same_v<T, IrCast>) {
                expr(e.expr);
            } else if constexpr (std::is_same_v<T, IrCall> || std::is_same_v<T, IrIndirectCall> ||
                                 std::is_same_v<T, IrDynCall>) {
                if constexpr (std::is_same_v<T, IrIndirectCall>) expr(e.callee);
                if constexpr (std::is_same_v<T, IrDynCall>) expr(e.receiver);
                exprs(e.args);
            } else if constexpr (std::is_same_v<T, IrField> || std::is_same_v<T, IrSliceLen>) {
                expr(e.base);
            } else if constexpr (std::is_same_v<T, IrSliceByte>) {
                expr(e.base); expr(e.index);
            } else if constexpr (std::is_same_v<T, IrSliceSub>) {
                expr(e.base); expr(e.start); expr(e.end);
            } else if constexpr (std::is_same_v<T, IrSliceLit>) {
                exprs(e.elements);
            } else if constexpr (std::is_same_v<T, IrTemplate>) {
                exprs(e.values);
            } else if constexpr (std::is_same_v<T, IrEnumLit>) {
                exprs(e.payload);
            } else if constexpr (std::is_same_v<T, IrWidenError>) {
                expr(e.inner);
            } else if constexpr (std::is_same_v<T, IrWrap> || std::is_same_v<T, IrMakeDyn>) {
                expr(e.value);
            } else if constexpr (std::is_same_v<T, IrNew>) {
                expr(e.manager); expr(e.init);
            } else if constexpr (std::is_same_v<T, IrStructLit>) {
                expr(e.spread_base);
                for (const auto& field : e.fields) expr(field.second);
            } else if constexpr (std::is_same_v<T, IrTry>) {
                expr(e.expr); stmts(e.cleanup_on_err);
            } else if constexpr (std::is_same_v<T, IrOrelse>) {
                expr(e.lhs); stmts(e.fallback_stmts); expr(e.fallback);
            } else if constexpr (std::is_same_v<T, IrCatch>) {
                expr(e.lhs); stmts(e.handler_stmts); expr(e.handler_tail);
            } else if constexpr (std::is_same_v<T, IrIfExpr>) {
                expr(e.cond);
                stmts(e.then_stmts); expr(e.then_tail);
                stmts(e.else_stmts); expr(e.else_tail);
            } else if constexpr (std::is_same_v<T, IrMatch>) {
                expr(e.scrutinee);
                for (const auto& arm : e.arms) {
                    expr(arm.guard); stmts(arm.body_stmts); expr(arm.body_tail);
                }
            } else if constexpr (std::is_same_v<T, IrSelect>) {
                for (const auto& arm : e.arms) { expr(arm.operand); expr(arm.payload); }
                for (const auto& arm : e.arms) expr(arm.body);
            } else if constexpr (std::is_same_v<T, IrContextGet>) {
                expr(e.key);
            } else if constexpr (std::is_same_v<T, IrWithExpr>) {
                for (size_t i = 0; i <= e.pushes.size(); ++i) {
                    if (e.mem_position == i) expr(e.mem_push);
                    if (i < e.pushes.size()) expr(e.pushes[i].value);
                }
                stmts(e.body_stmts); expr(e.body_tail);
            }
        }, node.kind);
    }
};

class LastUseVisitor : public TirVisitor {
public:
    TirLastUses analyze(const IrFunction& fn) {
        // A generator's locals may be observed independently by its drop path.
        if (fn.generator) return {};
        for (const auto& param : fn.params) bind(param.name);
        if (fn.borrow_mut_self && !fn.params.empty()) deferred_.insert(fn.params.front().name);
        for (const auto& stmt : fn.body) {
            reads_.clear();
            statement(*stmt);
            for (const auto& [name, read] : reads_)
                final_[name] = read.count == 1 ? read.site : nullptr;
        }
        TirLastUses uses;
        for (const auto& [name, site] : final_) {
            if (site && bindings_[name] == 1 && !deferred_.contains(name)) uses.insert(site);
        }
        return uses;
    }

private:
    struct Read { const IrExpr* site = nullptr; unsigned count = 0; };
    std::unordered_map<std::string, Read> reads_;
    std::unordered_map<std::string, const IrExpr*> final_;
    std::unordered_map<std::string, unsigned> bindings_;
    std::unordered_set<std::string> deferred_;
    unsigned loop_depth_ = 0;
    unsigned defer_depth_ = 0;

    void bind(const std::string& name) { ++bindings_[name]; }

    void statement(const IrStmt& node) override {
        std::visit([&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, IrLet>) bind(s.name);
            if constexpr (std::is_same_v<T, IrLetPattern>) {
                for (const auto& entry : s.plan.bindings) bind(entry.first);
            }
            if constexpr (std::is_same_v<T, IrForRange> || std::is_same_v<T, IrForGenerator>)
                bind(s.binding);
        }, node.kind);
        const auto* block = std::get_if<IrBlock>(&node.kind);
        const bool defer = block && !block->defer_capture.empty();
        const bool loop = std::holds_alternative<IrWhile>(node.kind) ||
                          std::holds_alternative<IrForRange>(node.kind) ||
                          std::holds_alternative<IrForGenerator>(node.kind);
        defer_depth_ += defer;
        loop_depth_ += loop;
        TirVisitor::statement(node);
        loop_depth_ -= loop;
        defer_depth_ -= defer;
    }

    void expression(const IrExpr& node) override {
        if (const auto* var = std::get_if<IrVar>(&node.kind)) {
            if (defer_depth_ != 0) deferred_.insert(var->name);
            auto& read = reads_[var->name];
            ++read.count;
            read.site = loop_depth_ == 0 && defer_depth_ == 0 ? &node : nullptr;
        } else if (const auto* caught = std::get_if<IrCatch>(&node.kind)) {
            bind(caught->err_binding);
        } else if (const auto* match = std::get_if<IrMatch>(&node.kind)) {
            for (const auto& arm : match->arms) {
                for (const auto& name : arm.bindings) bind(name);
                if (arm.plan) for (const auto& entry : arm.plan->bindings) bind(entry.first);
            }
        } else if (const auto* select = std::get_if<IrSelect>(&node.kind)) {
            for (const auto& arm : select->arms) bind(arm.binder);
        }
        TirVisitor::expression(node);
    }
};

}  // namespace

TirLastUses analyze_last_uses(const IrFunction& fn) {
    return LastUseVisitor().analyze(fn);
}

TirAnalysisResult TirAnalyzer::analyze(const IrModule& mod, const MgrPolicy& policy) {
    TirAnalysisResult res;

    for (const auto& fn : mod.functions) {
        TirCfgFunc cfg;
        cfg.fn_name = fn.name;
        TirCfgBlock entry{0, "entry", {}, {}};
        TirValueId next_val = 0;
        for (const auto& st : fn.body) {
            (void)st;
            entry.ops.push_back(next_val++);
        }
        cfg.blocks.push_back(std::move(entry));
        res.cfgs.push_back(std::move(cfg));
        // 2. Provenance tracking: var_name -> manager role ("Global", "Request", or local arena var name)
        std::unordered_map<std::string, std::string> var_role;
        std::unordered_set<std::string> local_arenas;
        const auto local_arena = [&](const IrExpr& expr) {
            const auto* variable = std::get_if<IrVar>(&expr.kind);
            return variable && local_arenas.contains(variable->name);
        };
        const auto allocation_role = [&](const IrNew& allocation, const std::string& ambient) {
            if (!allocation.manager) return ambient;
            return local_arena(*allocation.manager) ? std::string("Request") : std::string("Global");
        };
        const auto stored_role = [&](auto&& self, const IrExpr& value, const std::string& ambient) -> std::string {
            if (auto* variable = std::get_if<IrVar>(&value.kind)) {
                if (auto role = var_role.find(variable->name); role != var_role.end()) return role->second;
            } else if (auto* allocation = std::get_if<IrNew>(&value.kind)) {
                return allocation_role(*allocation, ambient);
            } else if (auto* wrapped = std::get_if<IrWrap>(&value.kind); wrapped && wrapped->value) {
                return self(self, *wrapped->value, ambient);
            }
            return "Global";
        };

        auto analyze_stmts = [&](auto& self, const std::vector<IrStmtPtr>& stmts, const std::string& active_role) -> void {
            for (const auto& s : stmts) {
                std::visit(
                    [&](const auto& st) {
                        using T = std::decay_t<decltype(st)>;
                        if constexpr (std::is_same_v<T, IrLet>) {
                            if (st.init) {
                                if (auto* c = std::get_if<IrCall>(&st.init->kind)) {
                                    if (c->callee == "arena_create" || c->callee == "ArenaMgr__create") {
                                        local_arenas.insert(st.name);
                                        var_role[st.name] = "Request";
                                    }
                                } else if (const auto* allocation = std::get_if<IrNew>(&st.init->kind)) {
                                    var_role[st.name] = allocation_role(*allocation, active_role);
                                } else if (auto* w = std::get_if<IrWithExpr>(&st.init->kind)) {
                                    std::string inner_role = active_role;
                                    if (w->mem_push) {
                                        if (auto* mv = std::get_if<IrVar>(&w->mem_push->kind)) {
                                            if (local_arenas.contains(mv->name)) inner_role = "Request";
                                        }
                                    }
                                    self(self, w->body_stmts, inner_role);
                                    var_role[st.name] = inner_role;
                                }
                            }
                        } else if constexpr (std::is_same_v<T, IrAssign>) {
                            // Track cross-mgr field assignment `holder.field = rhs`
                            if (auto* fe = std::get_if<IrField>(&st.target->kind)) {
                                if (auto* hv = std::get_if<IrVar>(&fe->base->kind)) {
                                    std::string hrole = var_role.contains(hv->name) ? var_role[hv->name] : "Global";
                                    const auto trole = stored_role(stored_role, *st.value, active_role);
                                    if (hrole != trole) {
                                        res.mgr_graph.edges.push_back(MgrHoldEdge{hrole, trole, fn.name, fe->field, false});
                                    }
                                }
                            }
                        } else if constexpr (std::is_same_v<T, IrReturn>) {
                            if (st.value) {
                                if (auto* rv = std::get_if<IrVar>(&st.value->kind)) {
                                    if (var_role.contains(rv->name) && var_role[rv->name] == "Request" &&
                                        !local_arenas.empty() && mod.types && mod.types->is_heap_ref(st.value->type)) {
                                        diag_.error("E0240", Span{0, 0},
                                                    "cannot return managed reference `" + rv->name +
                                                        "` allocated in local arena from `" + fn.name + "`",
                                                    "use `copy_from` into the caller's MemManager");
                                    }
                                }
                            }
                        } else if constexpr (std::is_same_v<T, IrExprStmt>) {
                            if (st.expr) {
                                if (auto* w = std::get_if<IrWithExpr>(&st.expr->kind)) {
                                    std::string inner_role = active_role;
                                    if (w->mem_push) {
                                        if (auto* mv = std::get_if<IrVar>(&w->mem_push->kind)) {
                                            if (local_arenas.contains(mv->name)) inner_role = "Request";
                                        }
                                    }
                                    self(self, w->body_stmts, inner_role);
                                }
                            }
                        } else if constexpr (std::is_same_v<T, IrBlock>) {
                            self(self, st.stmts, active_role);
                        } else if constexpr (std::is_same_v<T, IrIf>) {
                            self(self, st.then_stmts, active_role);
                            self(self, st.else_stmts, active_role);
                        } else if constexpr (std::is_same_v<T, IrWhile>) {
                            self(self, st.body, active_role);
                        } else if constexpr (std::is_same_v<T, IrForRange>) {
                            self(self, st.body, active_role);
                        }
                    },
                    s->kind);
            }
        };

        analyze_stmts(analyze_stmts, fn.body, "Global");

        for (const auto* site : analyze_last_uses(fn)) {
            res.last_use_vars.insert(fn.name + "::" + std::get<IrVar>(site->kind).name);
        }
    }

    // 3. Enforce @mgr_policy partial order (longer-lived role cannot hold shorter-lived role)
    if (!policy.lifetime_order.empty()) {
        for (const auto& edge : res.mgr_graph.edges) {
            int hr = role_rank(policy, edge.holder_role);
            int tr = role_rank(policy, edge.target_role);
            if (hr >= 0 && tr >= 0 && hr < tr) {
                diag_.error("E0241", Span{0, 0},
                            "@mgr_policy violation: longer-lived `" + edge.holder_role +
                                "` cannot hold reference to shorter-lived `" + edge.target_role +
                                "` via `" + edge.fn_name + "." + edge.field_name + "`",
                            "copy across managers with `copy_from`");
            }
        }
    }

    return res;
}


namespace {
void scan_devirt_expr(const IrExpr& expr, ContextDevirtSummary& out);
void scan_devirt_stmt(const IrStmt& stmt, ContextDevirtSummary& out) {
    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, IrLet>) {
                if (s.init) scan_devirt_expr(*s.init, out);
            } else if constexpr (std::is_same_v<T, IrAssign>) {
                if (s.target) scan_devirt_expr(*s.target, out);
                if (s.value) scan_devirt_expr(*s.value, out);
            } else if constexpr (std::is_same_v<T, IrReturn>) {
                if (s.value) scan_devirt_expr(*s.value, out);
            } else if constexpr (std::is_same_v<T, IrExprStmt>) {
                if (s.expr) scan_devirt_expr(*s.expr, out);
            } else if constexpr (std::is_same_v<T, IrBlock>) {
                for (const auto& st : s.stmts) scan_devirt_stmt(*st, out);
            } else if constexpr (std::is_same_v<T, IrIf>) {
                if (s.cond) scan_devirt_expr(*s.cond, out);
                for (const auto& st : s.then_stmts) scan_devirt_stmt(*st, out);
                for (const auto& st : s.else_stmts) scan_devirt_stmt(*st, out);
            } else if constexpr (std::is_same_v<T, IrWhile>) {
                if (s.cond) scan_devirt_expr(*s.cond, out);
                for (const auto& st : s.body) scan_devirt_stmt(*st, out);
            } else if constexpr (std::is_same_v<T, IrForRange>) {
                if (s.start) scan_devirt_expr(*s.start, out);
                if (s.end) scan_devirt_expr(*s.end, out);
                for (const auto& st : s.body) scan_devirt_stmt(*st, out);
            } else if constexpr (std::is_same_v<T, IrForGenerator>) {
                for (const auto& argument : s.arguments) scan_devirt_expr(*argument, out);
                for (const auto& st : s.body) scan_devirt_stmt(*st, out);
                for (const auto& st : s.cleanup_on_error) scan_devirt_stmt(*st, out);
            } else if constexpr (std::is_same_v<T, IrYield>) {
                scan_devirt_expr(*s.value, out);
                for (const auto& st : s.cleanup_on_drop) scan_devirt_stmt(*st, out);
            }
        },
        stmt.kind);
}

void scan_devirt_expr(const IrExpr& expr, ContextDevirtSummary& out) {
    std::visit(
        [&](const auto& e) {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IrMakeDyn>) {
                out.trait_bound_types[e.trait_name].insert(e.concrete_struct);
                if (e.value) scan_devirt_expr(*e.value, out);
            } else if constexpr (std::is_same_v<T, IrDynCall>) {
                out.dyn_call_sites++;
                if (e.receiver) scan_devirt_expr(*e.receiver, out);
                for (const auto& a : e.args) if (a) scan_devirt_expr(*a, out);
            } else if constexpr (std::is_same_v<T, IrCall>) {
                for (const auto& a : e.args) if (a) scan_devirt_expr(*a, out);
            } else if constexpr (std::is_same_v<T, IrUnary>) {
                if (e.operand) scan_devirt_expr(*e.operand, out);
            } else if constexpr (std::is_same_v<T, IrBinary>) {
                if (e.lhs) scan_devirt_expr(*e.lhs, out);
                if (e.rhs) scan_devirt_expr(*e.rhs, out);
            } else if constexpr (std::is_same_v<T, IrSelect>) {
                for (const auto& arm : e.arms) {
                    if (arm.operand) scan_devirt_expr(*arm.operand, out);
                    if (arm.payload) scan_devirt_expr(*arm.payload, out);
                    scan_devirt_expr(*arm.body, out);
                }
            } else if constexpr (std::is_same_v<T, IrWithExpr>) {
                if (e.mem_push) {
                    out.has_local_mem_override = true;
                    scan_devirt_expr(*e.mem_push, out);
                }
                for (const auto& p : e.pushes) if (p.value) scan_devirt_expr(*p.value, out);
                for (const auto& st : e.body_stmts) scan_devirt_stmt(*st, out);
                if (e.body_tail) scan_devirt_expr(*e.body_tail, out);
            } else if constexpr (std::is_same_v<T, IrIfExpr>) {
                if (e.cond) scan_devirt_expr(*e.cond, out);
                for (const auto& st : e.then_stmts) scan_devirt_stmt(*st, out);
                if (e.then_tail) scan_devirt_expr(*e.then_tail, out);
                for (const auto& st : e.else_stmts) scan_devirt_stmt(*st, out);
                if (e.else_tail) scan_devirt_expr(*e.else_tail, out);
            }
        },
        expr.kind);
}
}  // namespace

ContextDevirtSummary analyze_context_devirt(const IrModule& mod) {
    ContextDevirtSummary out;
    for (const auto& fn : mod.functions) {
        for (const auto& st : fn.body) scan_devirt_stmt(*st, out);
    }
    for (const auto& vtable : mod.vtables)
        out.trait_bound_types[vtable.trait_name].insert(vtable.concrete_struct);
    if (std::ranges::any_of(mod.functions, &IrFunction::from_metadata)) return out;
    for (const auto& [tr, types] : out.trait_bound_types) {
        if (types.size() == 1) {
            out.monomorphic_targets[tr] = *types.begin();
        }
    }
    return out;
}

}  // namespace keel::ir
