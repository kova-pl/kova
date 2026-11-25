#include "keel/ir/analysis.hpp"

#include <algorithm>
#include <cctype>
#include <map>
#include <utility>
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
           << "\",\"kind\":\"" << (edges[i].is_unknown ? "unknown" : "may-hold")
           << "\",\"chain\":\"" << edges[i].assignment_chain << "\"}";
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

namespace {

struct ManagerOrigin {
    std::string role;
    const IrExpr* site = nullptr;
    const IrFunction* arena_owner = nullptr;
    std::string chain;
    const IrExpr* manager_site = nullptr;
};

using Origins = std::vector<ManagerOrigin>;

bool merge_origins(Origins& into, const Origins& from) {
    bool changed = false;
    for (const auto& origin : from) {
        const auto same = [&](const ManagerOrigin& known) {
            return known.role == origin.role && known.site == origin.site &&
                   known.arena_owner == origin.arena_owner && known.manager_site == origin.manager_site;
        };
        if (!std::ranges::any_of(into, same)) {
            into.push_back(origin);
            changed = true;
        }
    }
    return changed;
}

struct ManagerValue {
    Origins refs;
    Origins managers;
    Origins homes;
    std::map<std::string, ManagerValue> fields;

    bool merge(const ManagerValue& from) {
        bool changed = merge_origins(refs, from.refs);
        changed |= merge_origins(managers, from.managers);
        changed |= merge_origins(homes, from.homes);
        for (const auto& [name, field] : from.fields) changed |= fields[name].merge(field);
        return changed;
    }

    void append(std::string_view name) {
        for (auto& origin : refs) {
            if (!origin.chain.empty()) origin.chain += " -> ";
            origin.chain += name;
        }
        for (auto& [field_name, field] : fields)
            field.append(std::string(name) + "." + field_name);
    }

    void collect_refs(Origins& out) const {
        merge_origins(out, refs);
        for (const auto& [name, field] : fields) {
            (void)name;
            field.collect_refs(out);
        }
    }

};

std::string place_name(const IrExpr& node) {
    if (const auto* var = std::get_if<IrVar>(&node.kind)) return var->name;
    if (const auto* field = std::get_if<IrField>(&node.kind)) return place_name(*field->base) + "." + field->field;
    return "<expression>";
}

class ManagerFlow : public TirVisitor {
    using Scope = std::map<std::string, ManagerValue>;
    using Scopes = std::vector<Scope>;
    using HeapFields = std::unordered_map<const IrExpr*, ManagerValue>;
public:
    ManagerFlow(const IrModule& module, DiagEngine& diag, MgrGraph& graph, const MgrPolicy& policy)
        : module_(module), diag_(diag), graph_(graph), policy_(policy) {
        for (const auto& fn : module_.functions) functions_.emplace(fn.name, &fn);
    }

    void analyze(const IrFunction& fn) {
        if (fn.is_extern) return;
        heap_.clear();
        active_policy_ = policy_;
        if (active_policy_.lifetime_order.empty()) {
            if (const auto found = module_.manager_policies.find(fn.package_name); found != module_.manager_policies.end())
                active_policy_.lifetime_order = found->second;
        }
        const auto& order = active_policy_.lifetime_order;
        const std::string role = order.empty() ? "Global" : order.front();
        (void)run(fn, {}, {{role, nullptr, nullptr, role}});
    }

private:
    const IrModule& module_;
    DiagEngine& diag_;
    MgrGraph& graph_;
    const MgrPolicy& policy_;
    MgrPolicy active_policy_;
    std::unordered_map<std::string, const IrFunction*> functions_;
    std::vector<const IrFunction*> calls_;
    Scopes scopes_;
    HeapFields heap_;
    Origins ambient_;
    ManagerValue returned_;
    std::unordered_set<std::string> reported_;

    bool is_manager(sema::SemTypeId type) const {
        return module_.types->is_mem_manager(type);
    }

    bool may_contain_ref(sema::SemTypeId type) const {
        if (type >= module_.types->size()) return false;
        if (module_.types->is_heap_ref(type) || module_.types->is_dyn_trait(type)) return true;
        const auto& kind = module_.types->get(type).kind;
        if (const auto* option = std::get_if<sema::OptionTypeSem>(&kind)) return may_contain_ref(option->inner);
        if (const auto* result = std::get_if<sema::ResultTypeSem>(&kind))
            return may_contain_ref(result->ok) || may_contain_ref(result->err);
        return false;
    }

    ManagerValue* lookup(const std::string& name) {
        for (auto it = scopes_.rbegin(); it != scopes_.rend(); ++it) {
            if (auto variable = it->find(name); variable != it->end()) return &variable->second;
        }
        return nullptr;
    }

    ManagerValue unknown(const IrExpr& node, std::string name) const {
        ManagerValue result;
        if (may_contain_ref(node.type)) result.refs.push_back({"", &node, nullptr, std::move(name)});
        return result;
    }

    std::string named_role(std::string_view name) const {
        for (const auto& role : active_policy_.lifetime_order) {
            if (std::ranges::equal(role, name, [](unsigned char a, unsigned char b) {
                    return std::tolower(a) == std::tolower(b);
                })) return role;
        }
        return {};
    }

    void bind(const std::string& name, ManagerValue value) {
        value.homes = ambient_;
        value.append(name);
        for (auto& manager : value.managers) {
            // Name newly created managers from the policy where possible. Aliases keep their owner.
            if (manager.chain.empty()) {
                if (auto role = named_role(name); !role.empty()) manager.role = std::move(role);
                manager.chain = name;
            }
        }
        scopes_.back().insert_or_assign(name, std::move(value));
    }

    void store(const Origins& holders, const ManagerValue& value, const std::string& place, Span span = {}) {
        Origins refs;
        value.collect_refs(refs);
        const auto dot = place.rfind('.');
        const auto field = dot == std::string::npos ? place : place.substr(dot + 1);
        const auto& fn = calls_.back()->name;
        for (const auto& holder : holders) {
            for (const auto& target : refs) {
                const bool unknown = holder.role.empty() || target.role.empty();
                if (!unknown && holder.role == target.role) continue;
                const auto from = holder.role.empty() ? "Unknown" : holder.role;
                const auto to = target.role.empty() ? "Unknown" : target.role;
                const auto chain = target.chain + " -> " + place;
                if (!reported_.insert(fn + "|" + from + "|" + to + "|" + chain).second) continue;
                graph_.edges.push_back({from, to, fn, field, unknown, chain});
                const auto hr = role_rank(active_policy_, holder.role);
                const auto tr = role_rank(active_policy_, target.role);
                if (hr >= 0 && tr > hr) {
                    diag_.error("E0241", span, "@mgr_policy violation: longer-lived `" + from +
                                "` cannot hold reference to shorter-lived `" + to +
                                "` in `" + fn + "` via " + chain,
                                "use `copy_from` into the destination MemManager");
                }
            }
        }
    }

    ManagerValue run(const IrFunction& fn, std::vector<ManagerValue> arguments, Origins ambient) {
        auto scopes = std::exchange(scopes_, Scopes(1));
        auto outer_ambient = std::exchange(ambient_, std::move(ambient));
        auto outer_returns = std::exchange(returned_, {});
        calls_.push_back(&fn);
        for (size_t i = 0; i < fn.params.size(); ++i) {
            const auto& param = fn.params[i];
            auto value = i < arguments.size() ? std::move(arguments[i]) : ManagerValue{};
            if (is_manager(param.type) && value.managers.empty())
                value.managers.push_back({named_role(param.name), nullptr, nullptr, param.name});
            if (may_contain_ref(param.type) && i >= arguments.size())
                value.refs.push_back({"", nullptr, nullptr, ""});
            value.homes = ambient_;
            bind(param.name, std::move(value));
        }
        stmts(fn.body);
        calls_.pop_back();
        scopes_ = std::move(scopes);
        ambient_ = std::move(outer_ambient);
        return std::exchange(returned_, std::move(outer_returns));
    }

    ManagerValue block(const std::vector<IrStmtPtr>& stmts, const IrExprPtr& tail = {}) {
        scopes_.emplace_back();
        this->stmts(stmts);
        auto result = value(tail);
        scopes_.pop_back();
        return result;
    }

    static bool join(Scopes& into, const Scopes& from) {
        bool changed = false;
        for (size_t i = 0; i < into.size(); ++i) {
            for (auto& [name, value] : into[i]) changed |= value.merge(from[i].at(name));
        }
        return changed;
    }

    ManagerValue branches(const std::vector<IrStmtPtr>& a, const IrExprPtr& a_tail,
                          const std::vector<IrStmtPtr>& b, const IrExprPtr& b_tail) {
        auto initial = scopes_;
        auto result = block(a, a_tail);
        auto first = std::exchange(scopes_, std::move(initial));
        result.merge(block(b, b_tail));
        join(scopes_, first);
        return result;
    }

    ManagerValue value(const IrExprPtr& node) { return node ? evaluate(*node) : ManagerValue{}; }
    void expression(const IrExpr& node) override { (void)evaluate(node); }

    ManagerValue evaluate(const IrExpr& node) {
        return std::visit([&](const auto& e) -> ManagerValue {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IrVar>) {
                if (auto* known = lookup(e.name)) return *known;
                return unknown(node, e.name);
            } else if constexpr (std::is_same_v<T, IrCall>) {
                return call(node, e);
            } else if constexpr (std::is_same_v<T, IrNew>) {
                auto placed = value(e.manager);
                const auto owners = e.manager ? placed.managers : ambient_;
                auto payload = value(e.init);
                ManagerValue result;
                for (const auto& owner : owners) {
                    const auto name = owner.chain.empty() ? owner.role : owner.chain;
                    const auto path = "new(" + name + ")";
                    merge_origins(result.refs, {{owner.role, &node, owner.arena_owner, path, owner.site}});
                }
                if (result.refs.empty()) result = unknown(node, "new(<unknown manager>)");
                for (const auto& [name, field] : payload.fields) store(result.refs, field, "new." + name);
                heap_[&node].merge(payload);
                return result;
            } else if constexpr (std::is_same_v<T, IrStructLit>) {
                auto result = value(e.spread_base);
                result.homes = ambient_;
                for (const auto& [name, expr] : e.fields) result.fields[name] = value(expr);
                return result;
            } else if constexpr (std::is_same_v<T, IrEnumLit> || std::is_same_v<T, IrSliceLit>) {
                const auto& elements = [&]() -> const auto& {
                    if constexpr (std::is_same_v<T, IrEnumLit>) return e.payload;
                    else return e.elements;
                }();
                ManagerValue result;
                for (const auto& element : elements) value(element).collect_refs(result.refs);
                return result;
            } else if constexpr (std::is_same_v<T, IrSliceByte>) {
                const auto slice = value(e.base);
                expr(e.index);
                return may_contain_ref(node.type) ? slice : ManagerValue{};
            } else if constexpr (std::is_same_v<T, IrField>) {
                auto base = value(e.base);
                ManagerValue result;
                if (auto field = base.fields.find(e.field); field != base.fields.end()) result = field->second;
                for (const auto& ref : base.refs) {
                    if (auto object = heap_.find(ref.site); object != heap_.end()) {
                        if (auto field = object->second.fields.find(e.field); field != object->second.fields.end())
                            result.merge(field->second);
                    } else {
                        result.merge(unknown(node, place_name(node)));
                    }
                }
                result.homes = base.refs.empty() ? base.homes : base.refs;
                return result;
            } else if constexpr (std::is_same_v<T, IrWrap> || std::is_same_v<T, IrMakeDyn>) {
                return value(e.value);
            } else if constexpr (std::is_same_v<T, IrWidenError>) {
                return value(e.inner);
            } else if constexpr (std::is_same_v<T, IrTry>) {
                auto result = value(e.expr);
                auto success = scopes_;
                block(e.cleanup_on_err);
                scopes_ = std::move(success);
                return result;
            } else if constexpr (std::is_same_v<T, IrOrelse>) {
                auto result = value(e.lhs);
                auto initial = scopes_;
                result.merge(block(e.fallback_stmts, e.fallback));
                join(scopes_, initial);
                return result;
            } else if constexpr (std::is_same_v<T, IrCatch>) {
                auto result = value(e.lhs);
                auto initial = scopes_;
                scopes_.emplace_back();
                bind(e.err_binding, {});
                result.merge(block(e.handler_stmts, e.handler_tail));
                scopes_.pop_back();
                join(scopes_, initial);
                return result;
            } else if constexpr (std::is_same_v<T, IrIfExpr>) {
                expr(e.cond);
                return branches(e.then_stmts, e.then_tail, e.else_stmts, e.else_tail);
            } else if constexpr (std::is_same_v<T, IrMatch>) {
                auto scrutinee = value(e.scrutinee);
                const auto initial = scopes_;
                auto merged = initial;
                ManagerValue result;
                for (const auto& arm : e.arms) {
                    scopes_ = initial;
                    scopes_.emplace_back();
                    for (const auto& name : arm.bindings) bind(name, scrutinee);
                    if (arm.plan) bind_pattern(arm.plan->pattern, scrutinee);
                    expr(arm.guard);
                    result.merge(block(arm.body_stmts, arm.body_tail));
                    scopes_.pop_back();
                    join(merged, scopes_);
                }
                scopes_ = std::move(merged);
                return result;
            } else if constexpr (std::is_same_v<T, IrWithExpr>) {
                auto outer = ambient_;
                for (size_t i = 0; i <= e.pushes.size(); ++i) {
                    if (e.mem_push && e.mem_position == i) {
                        ambient_ = value(e.mem_push).managers;
                        if (ambient_.empty()) ambient_.push_back({"", nullptr, nullptr, "context.mem"});
                    }
                    if (i < e.pushes.size()) expr(e.pushes[i].value);
                }
                auto result = block(e.body_stmts, e.body_tail);
                ambient_ = std::move(outer);
                return result;
            } else {
                TirVisitor::expression(node);
                return unknown(node, "<expression>");
            }
        }, node.kind);
    }

    ManagerValue call(const IrExpr& node, const IrCall& call) {
        std::vector<ManagerValue> arguments;
        for (const auto& arg : call.args) arguments.push_back(value(arg));
        if (is_manager(node.type) && (call.callee == "arena_create" || call.callee == "ArenaMgr__create" ||
                                     call.callee.ends_with(".ArenaMgr__create"))) {
            const auto& order = active_policy_.lifetime_order;
            ManagerValue result;
            result.managers.push_back({order.empty() ? "Request" : order.back(), &node, calls_.back(), ""});
            return result;
        }
        const auto local = [](const ManagerOrigin& origin) { return origin.arena_owner != nullptr; };
        const bool local_context = std::ranges::any_of(ambient_, local) ||
            std::ranges::any_of(arguments, [&](const auto& arg) {
                return std::ranges::any_of(arg.refs, local) || std::ranges::any_of(arg.managers, local);
            });
        const auto fn = functions_.find(call.callee);
        if ((local_context || !active_policy_.lifetime_order.empty()) && fn != functions_.end() &&
            !fn->second->is_extern && !fn->second->generator &&
            std::ranges::find(calls_, fn->second) == calls_.end() &&
            (may_contain_ref(node.type) || is_manager(node.type) ||
             std::ranges::any_of(arguments, [](const auto& arg) { return !arg.refs.empty(); }))) {
            auto result = run(*fn->second, std::move(arguments), ambient_);
            result.append(call.callee + "()");
            return result;
        }
        return unknown(node, call.callee + "()");
    }

    void bind_pattern(const sema::CheckedPattern& pattern, const ManagerValue& incoming) {
        using Kind = sema::CheckedPattern::Kind;
        if (pattern.kind == Kind::Bind) {
            if (may_contain_ref(pattern.type) || is_manager(pattern.type) ||
                (pattern.type < module_.types->size() &&
                 std::holds_alternative<sema::StructTypeSem>(module_.types->get(pattern.type).kind)))
                bind(pattern.binding, incoming);
            else bind(pattern.binding, {});
        } else if (pattern.kind == Kind::Struct) {
            const auto& structure = std::get<sema::StructTypeSem>(module_.types->get(pattern.type).kind);
            for (size_t i = 0; i < pattern.children.size(); ++i) {
                const auto field = incoming.fields.find(structure.fields[i].name);
                bind_pattern(pattern.children[i], field == incoming.fields.end() ? ManagerValue{} : field->second);
            }
        } else {
            for (const auto& child : pattern.children) bind_pattern(child, incoming);
        }
    }

    void update_field(const IrExpr& place, ManagerValue input) {
        const auto* field = std::get_if<IrField>(&place.kind);
        if (!field) return;
        auto base = value(field->base);
        input.append(place_name(place));
        for (const auto& owner : base.refs) {
            if (owner.site) heap_[owner.site].fields[field->field].merge(input);
        }
        if (const auto* var = std::get_if<IrVar>(&field->base->kind)) {
            if (auto* home = lookup(var->name)) home->fields[field->field] = std::move(input);
        } else if (base.refs.empty()) {
            base.fields[field->field] = std::move(input);
            update_field(*field->base, std::move(base));
        }
    }

    void statement(const IrStmt& node) override {
        std::visit([&](const auto& st) {
            using T = std::decay_t<decltype(st)>;
            if constexpr (std::is_same_v<T, IrLet>) {
                auto init = value(st.init);
                if (st.init && std::holds_alternative<IrStructLit>(st.init->kind))
                    for (const auto& [name, field] : init.fields) store(ambient_, field, st.name + "." + name);
                bind(st.name, std::move(init));
            } else if constexpr (std::is_same_v<T, IrLetPattern>) {
                bind_pattern(st.plan.pattern, value(st.init));
            } else if constexpr (std::is_same_v<T, IrAssign>) {
                auto input = value(st.value);
                if (const auto* var = std::get_if<IrVar>(&st.target->kind)) {
                    if (auto* slot = lookup(var->name)) {
                        input.homes = slot->homes;
                        input.append(var->name);
                        *slot = std::move(input);
                    }
                } else if (const auto* field = std::get_if<IrField>(&st.target->kind)) {
                    auto holder = value(field->base);
                    const auto& homes = holder.refs.empty() ? holder.homes : holder.refs;
                    store(homes, input, place_name(*st.target), st.span);
                    update_field(*st.target, std::move(input));
                } else {
                    expr(st.target);
                }
            } else if constexpr (std::is_same_v<T, IrReturn>) {
                auto result = value(st.value);
                Origins refs;
                result.collect_refs(refs);
                for (const auto& ref : refs) {
                    if (ref.arena_owner != calls_.back()) continue;
                    const auto& fn = calls_.back()->name;
                    if (reported_.insert(fn + "|return|" + ref.chain).second)
                        diag_.error("E0240", {}, "cannot return managed reference allocated in local arena from `" +
                                    fn + "` via " + ref.chain, "use `copy_from` into the caller's MemManager");
                }
                returned_.merge(result);
            } else if constexpr (std::is_same_v<T, IrBlock>) {
                block(st.stmts);
            } else if constexpr (std::is_same_v<T, IrIf>) {
                expr(st.cond);
                branches(st.then_stmts, {}, st.else_stmts, {});
            } else if constexpr (std::is_same_v<T, IrWhile> || std::is_same_v<T, IrForRange> ||
                                 std::is_same_v<T, IrForGenerator>) {
                if constexpr (std::is_same_v<T, IrForRange>) { expr(st.start); expr(st.end); }
                if constexpr (std::is_same_v<T, IrForGenerator>) exprs(st.arguments);
                bool changed;
                do {
                    auto head = scopes_;
                    if constexpr (std::is_same_v<T, IrWhile>) expr(st.cond);
                    block(st.body);
                    changed = join(head, scopes_);
                    scopes_ = std::move(head);
                } while (changed);
                if constexpr (std::is_same_v<T, IrForGenerator>) block(st.cleanup_on_error);
            } else {
                TirVisitor::statement(node);
            }
        }, node.kind);
    }
};

}  // namespace

TirAnalysisResult TirAnalyzer::analyze(const IrModule& mod, const MgrPolicy& policy) {
    TirAnalysisResult result;
    ManagerFlow managers(mod, diag_, result.mgr_graph, policy);
    for (const auto& fn : mod.functions) {
        TirCfgFunc cfg;
        cfg.fn_name = fn.name;
        TirCfgBlock entry{0, "entry", {}, {}};
        for (TirValueId i = 0; i < fn.body.size(); ++i) entry.ops.push_back(i);
        cfg.blocks.push_back(std::move(entry));
        result.cfgs.push_back(std::move(cfg));
        for (const auto* site : analyze_last_uses(fn)) {
            result.last_use_vars.insert(fn.name + "::" + std::get<IrVar>(site->kind).name);
        }
        if (mod.types) managers.analyze(fn);
    }
    return result;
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
