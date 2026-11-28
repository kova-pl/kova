#include "keel/ir/analysis.hpp"

#include <algorithm>
#include <cctype>
#include <map>
#include <utility>
#include <sstream>

namespace keel::ir {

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
            } else if constexpr (std::is_same_v<T, IrReturn>) {
                expr(s.value);
            } else if constexpr (std::is_same_v<T, IrExprStmt>) {
                expr(s.expr);
            } else if constexpr (std::is_same_v<T, IrCleanupPush>) {
                expr(s.body);
            } else if constexpr (std::is_same_v<T, IrBlock>) {
                stmts(s.stmts);
            } else if constexpr (std::is_same_v<T, IrIf>) {
                expr(s.cond); stmts(s.then_stmts); stmts(s.else_stmts);
            } else if constexpr (std::is_same_v<T, IrWhile>) {
                expr(s.cond); stmts(s.body);
            } else if constexpr (std::is_same_v<T, IrForRange>) {
                expr(s.start); expr(s.end); stmts(s.body);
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
            } else if constexpr (std::is_same_v<T, IrDisarm>) {
                expr(e.value);
            } else if constexpr (std::is_same_v<T, IrCall> || std::is_same_v<T, IrIndirectCall> ||
                                 std::is_same_v<T, IrDynCall>) {
                if constexpr (std::is_same_v<T, IrIndirectCall>) expr(e.callee);
                if constexpr (std::is_same_v<T, IrDynCall>) expr(e.receiver);
                exprs(e.args);
            } else if constexpr (std::is_same_v<T, IrSpawnClosure>) {
                expr(e.handle); exprs(e.captures); expr(e.environment);
            } else if constexpr (std::is_same_v<T, IrIsolate>) {
                exprs(e.captures);
            } else if constexpr (std::is_same_v<T, IrHeapBox> || std::is_same_v<T, IrChannelSlot>) {
                expr(e.operand);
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
            } else if constexpr (std::is_same_v<T, IrWrap> || std::is_same_v<T, IrMakeDyn> ||
                                 std::is_same_v<T, IrEvacuate>) {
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
                expr(e.island_handle);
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
        for (const auto& param : fn.params) {
            bind(param.name);
            if (param.borrowed) deferred_.insert(param.name);
        }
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
            if constexpr (std::is_same_v<T, IrForRange>)
                bind(s.binding);
        }, node.kind);
        const bool defer = std::holds_alternative<IrCleanupPush>(node.kind);
        const bool loop = std::holds_alternative<IrWhile>(node.kind) ||
                          std::holds_alternative<IrForRange>(node.kind);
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
        } else if (const auto* with = std::get_if<IrWithExpr>(&node.kind); with && with->island_handle) {
            bind(with->island.binder);
        }
        TirVisitor::expression(node);
    }
};

}  // namespace

CleanupCaptures analyze_cleanup_captures(const IrExpr& body) {
    struct Visitor final : TirVisitor {
        CleanupCaptures captures;
        void expression(const IrExpr& expr) override {
            if (const auto* var = std::get_if<IrVar>(&expr.kind)) captures.locals.insert(var->name);
            if (const auto* move = std::get_if<IrDisarm>(&expr.kind)) captures.nodes.insert(move->cleanup);
            TirVisitor::expression(expr);
        }
    } visitor;
    visitor.expression(body);
    return std::move(visitor.captures);
}

FunctionReferences function_references(const IrFunction& fn) {
    struct Visitor final : TirVisitor {
        FunctionReferences refs;
        void expression(const IrExpr& expr) override {
            if (const auto* call = std::get_if<IrCall>(&expr.kind)) refs.symbols.insert(call->callee);
            if (const auto* addr = std::get_if<IrFnAddr>(&expr.kind)) refs.symbols.insert(addr->target);
            if (const auto* spawn = std::get_if<IrSpawnClosure>(&expr.kind)) refs.symbols.insert(spawn->target);
            if (const auto* isolate = std::get_if<IrIsolate>(&expr.kind)) refs.symbols.insert(isolate->target);
            if (const auto* dyn = std::get_if<IrMakeDyn>(&expr.kind))
                refs.vtables.insert(dyn->trait_name + "::" + dyn->concrete_struct);
            TirVisitor::expression(expr);
        }
    } visitor;
    visitor.stmts(fn.body);
    return std::move(visitor.refs);
}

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
                                "copy the value explicitly into the destination MemManager");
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
            } else if constexpr (std::is_same_v<T, IrEvacuate>) {
                expr(e.value);
                return {};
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
                if (e.island_handle) {
                    auto manager = value(e.island_handle);
                    if (e.island.push_manager) ambient_ = manager.managers;
                    scopes_.emplace_back();
                    bind(e.island.binder, manager);
                }
                for (size_t i = 0; i <= e.pushes.size(); ++i) {
                    if (e.mem_push && e.mem_position == i) {
                        ambient_ = value(e.mem_push).managers;
                        if (ambient_.empty()) ambient_.push_back({"", nullptr, nullptr, "context.mem"});
                    }
                    if (i < e.pushes.size()) expr(e.pushes[i].value);
                }
                auto result = block(e.body_stmts, e.body_tail);
                if (e.island_handle) scopes_.pop_back();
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
            !fn->second->is_extern &&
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
                                    fn + "` via " + ref.chain, "copy the value explicitly into the caller's MemManager");
                }
                returned_.merge(result);
            } else if constexpr (std::is_same_v<T, IrBlock>) {
                block(st.stmts);
            } else if constexpr (std::is_same_v<T, IrIf>) {
                expr(st.cond);
                branches(st.then_stmts, {}, st.else_stmts, {});
            } else if constexpr (std::is_same_v<T, IrWhile> || std::is_same_v<T, IrForRange>) {
                if constexpr (std::is_same_v<T, IrForRange>) { expr(st.start); expr(st.end); }
                bool changed;
                do {
                    auto head = scopes_;
                    if constexpr (std::is_same_v<T, IrWhile>) expr(st.cond);
                    block(st.body);
                    changed = join(head, scopes_);
                    scopes_ = std::move(head);
                } while (changed);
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

std::optional<uint64_t> context_slot_id(const IrContextGet& get, const sema::TypePool& types) {
    if (!get.key) return get.context_type_id;
    if (const auto* constant = std::get_if<IrIntLit>(&get.key->kind))
        return static_cast<uint64_t>(constant->value);
    if (const auto* key = types.key(get.key->type); key && key->nominal_id) return key->nominal_id;
    return std::nullopt;
}

namespace {

struct ContextFacts : TirVisitor {
    struct Read { const IrExpr* expr; uint64_t slot; };
    const sema::TypePool& types;
    std::unordered_map<std::string, const IrExpr*> initializers;
    std::unordered_set<std::string> writes;
    std::unordered_set<std::string> callees;
    std::unordered_set<std::string> invoked_traits;
    std::vector<const IrWithExpr::PushItem*> pushes;
    std::unordered_set<uint64_t> cleanup_pops;
    std::vector<Read> reads;
    std::vector<const IrExpr*> dyn_calls;
    std::vector<const IrMakeDyn*> coercions;
    bool mem_override = false;

    ContextFacts(const IrFunction& fn, const sema::TypePool& types) : types(types) {
        for (const auto& param : fn.params) bind(param.name);
        stmts(fn.body);
        for (const auto& name : writes) initializers.erase(name);
    }

    void bind(const std::string& name, const IrExpr* init = nullptr) {
        if (!initializers.emplace(name, init).second) initializers[name] = nullptr;
    }

    void statement(const IrStmt& stmt) override {
        std::visit([&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, IrLet>) bind(s.name, s.init.get());
            if constexpr (std::is_same_v<T, IrLetPattern>)
                for (const auto& binding : s.plan.bindings) bind(binding.first);
            if constexpr (std::is_same_v<T, IrAssign>)
                if (const auto* var = std::get_if<IrVar>(&s.target->kind)) writes.insert(var->name);
            if constexpr (std::is_same_v<T, IrForRange>) bind(s.binding);
            if constexpr (std::is_same_v<T, IrContextPop>) cleanup_pops.insert(s.context_type_id);
        }, stmt.kind);
        TirVisitor::statement(stmt);
    }

    void expression(const IrExpr& node) override {
        if (const auto* with = std::get_if<IrWithExpr>(&node.kind)) {
            mem_override |= with->mem_push != nullptr;
            for (const auto& push : with->pushes) {
                if (push.slot == IrWithExpr::PushItem::Slot::Context) pushes.push_back(&push);
                if (!push.decision.empty()) callees.insert(push.decision);
                if (!push.trap_observer.empty()) callees.insert(push.trap_observer);
            }
        } else if (const auto* get = std::get_if<IrContextGet>(&node.kind)) {
            if (auto slot = context_slot_id(*get, types)) reads.push_back({&node, *slot});
        } else if (const auto* call = std::get_if<IrDynCall>(&node.kind)) {
            invoked_traits.insert(call->trait_name);
            dyn_calls.push_back(&node);
        } else if (const auto* call = std::get_if<IrCall>(&node.kind)) {
            callees.insert(call->callee);
        } else if (const auto* isolate = std::get_if<IrIsolate>(&node.kind)) {
            callees.insert(isolate->target);
        } else if (const auto* address = std::get_if<IrFnAddr>(&node.kind)) {
            // The address may escape through a scheduler or be invoked indirectly.
            callees.insert(address->target);
        } else if (const auto* make = std::get_if<IrMakeDyn>(&node.kind)) {
            coercions.push_back(make);
        } else if (const auto* caught = std::get_if<IrCatch>(&node.kind)) {
            bind(caught->err_binding);
        } else if (const auto* match = std::get_if<IrMatch>(&node.kind)) {
            for (const auto& arm : match->arms) {
                for (const auto& name : arm.bindings)
                    bind(name, arm.pat_kind == IrMatchArm::PatKind::Some ? match->scrutinee.get() : nullptr);
                if (arm.plan) bind_pattern(arm.plan->pattern, match->scrutinee.get());
            }
        } else if (const auto* select = std::get_if<IrSelect>(&node.kind)) {
            for (const auto& arm : select->arms) bind(arm.binder);
        }
        TirVisitor::expression(node);
    }

    void bind_pattern(const sema::CheckedPattern& pattern, const IrExpr* source) {
        using Kind = sema::CheckedPattern::Kind;
        if (pattern.kind == Kind::Bind) bind(pattern.binding, source);
        const auto nested = pattern.kind == Kind::Variant && types.is_option(pattern.type) ? source : nullptr;
        for (const auto& child : pattern.children) bind_pattern(child, nested);
    }
};

struct DynSources {
    std::unordered_set<std::string> types;
    std::unordered_set<uint64_t> slots;
    bool unknown = false;

    void merge(const DynSources& other) {
        types.insert(other.types.begin(), other.types.end());
        slots.insert(other.slots.begin(), other.slots.end());
        unknown |= other.unknown;
    }
};

DynSources trace_dyn_sources(const IrExpr* node, const ContextFacts& facts,
                             std::unordered_set<const IrExpr*>& active) {
    if (!node || !active.insert(node).second) return {{}, {}, true};
    const auto trace = [&](const IrExprPtr& expr) { return trace_dyn_sources(expr.get(), facts, active); };
    const auto result = std::visit([&](const auto& e) -> DynSources {
        using T = std::decay_t<decltype(e)>;
        if constexpr (std::is_same_v<T, IrMakeDyn>) {
            return {{e.concrete_struct}, {}, false};
        } else if constexpr (std::is_same_v<T, IrVar>) {
            const auto it = facts.initializers.find(e.name);
            if (it != facts.initializers.end()) return trace_dyn_sources(it->second, facts, active);
        } else if constexpr (std::is_same_v<T, IrContextGet>) {
            if (const auto slot = context_slot_id(e, facts.types)) return {{}, {*slot}, false};
        } else if constexpr (std::is_same_v<T, IrWrap>) {
            if (e.kind == IrWrap::Kind::None) return {};
            return trace(e.value);
        } else if constexpr (std::is_same_v<T, IrOrelse>) {
            auto lhs = trace(e.lhs);
            lhs.merge(trace(e.fallback));
            return lhs;
        } else if constexpr (std::is_same_v<T, IrIfExpr>) {
            auto lhs = trace(e.then_tail);
            lhs.merge(trace(e.else_tail));
            return lhs;
        } else if constexpr (std::is_same_v<T, IrWithExpr>) {
            return trace(e.body_tail);
        } else if constexpr (std::is_same_v<T, IrMatch>) {
            DynSources sources;
            for (const auto& arm : e.arms) sources.merge(trace(arm.body_tail));
            return sources;
        }
        return {{}, {}, true};
    }, node->kind);
    active.erase(node);
    return result;
}

DynSources trace_dyn_sources(const IrExpr* node, const ContextFacts& facts) {
    std::unordered_set<const IrExpr*> active;
    return trace_dyn_sources(node, facts, active);
}

bool external_dyn_signature(const IrFunction& fn, const sema::TypePool& types) {
    std::unordered_set<sema::SemTypeId> visited;
    const auto includes_dyn = [&](auto&& self, sema::SemTypeId id) -> bool {
        if (id >= types.size() || !visited.insert(id).second) return false;
        if (types.is_dyn_trait(id)) return true;
        const auto& type = types.get(id).kind;
        if (const auto* option = std::get_if<sema::OptionTypeSem>(&type)) return self(self, option->inner);
        if (const auto* result = std::get_if<sema::ResultTypeSem>(&type))
            return self(self, result->ok) || self(self, result->err);
        if (const auto* ref = std::get_if<sema::HeapRefSem>(&type)) return self(self, ref->inner);
        if (const auto* structure = std::get_if<sema::StructTypeSem>(&type))
            return std::ranges::any_of(structure->fields, [&](const auto& field) { return self(self, field.type); });
        return false;
    };
    return includes_dyn(includes_dyn, fn.ret_type) ||
           std::ranges::any_of(fn.params, [&](const auto& param) { return includes_dyn(includes_dyn, param.type); });
}

}  // namespace

ContextDevirtSummary analyze_context_devirt(const IrModule& mod, bool open_world,
                                            const std::unordered_set<std::string>& private_traits) {
    ContextDevirtSummary out;
    if (!mod.types) return out;
    std::unordered_map<std::string, ContextFacts> functions;
    bool has_main = false;
    for (const auto& fn : mod.functions) {
        if (fn.name == "main" && !fn.is_extern) has_main = true;
        open_world |= fn.from_metadata || !fn.export_symbol.empty() ||
                      (fn.is_extern && external_dyn_signature(fn, *mod.types));
        if (!fn.is_extern) functions.try_emplace(fn.name, fn, *mod.types);
    }

    std::unordered_map<uint64_t, DynSources> slots;
    for (auto& [name, facts] : functions) {
        auto& mask = out.override_masks[name];
        out.has_local_mem_override |= facts.mem_override;
        out.dyn_call_sites += static_cast<uint32_t>(facts.dyn_calls.size());
        open_world |= facts.callees.contains("keel_ctx_push") || facts.callees.contains("keel_ctx_pop");
        for (const auto& read : facts.reads) out.read_slots.insert(read.slot);
        for (const auto* dyn : facts.coercions) out.trait_bound_types[dyn->trait_name].insert(dyn->concrete_struct);
        for (const auto* push : facts.pushes) {
            mask.insert(push->context_type_id);
            const auto& value = *push->value;
            auto& slot = slots[push->context_type_id];
            if (mod.types->is_dyn_trait(value.type)) slot.merge(trace_dyn_sources(&value, facts));
            else slot.types.insert(mod.types->mangle(value.type));
        }
        for (const auto& vtable : mod.vtables) {
            if (facts.invoked_traits.contains(vtable.trait_name))
                facts.callees.insert(vtable.method_fns.begin(), vtable.method_fns.end());
        }
    }
    for (const auto& vtable : mod.vtables)
        out.trait_bound_types[vtable.trait_name].insert(vtable.concrete_struct);
    // Propagate overrides through direct calls, function values and vtable targets.
    // The masks only grow, including across recursive call cycles.
    bool changed;
    do {
        changed = false;
        for (const auto& [name, facts] : functions) {
            auto& mask = out.override_masks.at(name);
            for (const auto& callee : facts.callees) {
                if (callee == name) continue;
                const auto target = out.override_masks.find(callee);
                if (target == out.override_masks.end()) continue;
                const auto count = mask.size();
                mask.insert(target->second.begin(), target->second.end());
                changed |= count != mask.size();
            }
        }
    } while (changed);

    // A dyn value forwarded from another context slot contributes that slot's types.
    do {
        changed = false;
        for (auto& [id, slot] : slots) {
            for (uint64_t source : slot.slots) {
                if (source == id) continue;
                if (const auto input = slots.find(source); input != slots.end()) {
                    const auto count = slot.types.size();
                    const auto unknown = slot.unknown;
                    slot.types.insert(input->second.types.begin(), input->second.types.end());
                    slot.unknown |= input->second.unknown;
                    changed |= count != slot.types.size() || unknown != slot.unknown;
                }
            }
        }
    } while (changed);
    for (const auto& [slot, sources] : slots) out.slot_bound_types.emplace(slot, sources.types);

    out.closed_world = has_main && !open_world;
    out.open_world = open_world;
    for (const auto& [trait, types] : out.trait_bound_types) {
        if (types.size() == 1 && (out.closed_world || private_traits.contains(trait)))
            out.monomorphic_targets.emplace(trait, *types.begin());
    }
    if (!out.closed_world && out.monomorphic_targets.empty()) return out;
    std::unordered_set<std::string> reachable;
    std::vector<std::string> pending;
    if (out.closed_world) pending.emplace_back("main");
    while (!pending.empty()) {
        auto name = std::move(pending.back());
        pending.pop_back();
        if (!reachable.insert(name).second) continue;
        if (const auto facts = functions.find(name); facts != functions.end())
            pending.insert(pending.end(), facts->second.callees.begin(), facts->second.callees.end());
    }

    for (const auto& [name, facts] : functions) {
        // The current context ABI supplies None for an unbound key. Runtime
        // pushes are the sole source of key values in a closed-world module.
        if (out.closed_world) {
            const auto& reachable_overrides = out.override_masks.at("main");
            for (const auto& read : facts.reads) {
                if (!slots.contains(read.slot) ||
                    (reachable.contains(name) && !reachable_overrides.contains(read.slot)))
                    out.absent_reads.insert(read.expr);
                // Error and early-exit cleanup can pop the binding before an
                // outer defer reads the slot. Leave those paths to the runtime.
                if (!facts.cleanup_pops.contains(read.slot)) out.lexical_load_reads.insert(read.expr);
            }
        }
        for (const auto* site : facts.dyn_calls) {
            const auto& call = std::get<IrDynCall>(site->kind);
            if (!out.closed_world && !private_traits.contains(call.trait_name)) continue;
            auto sources = trace_dyn_sources(call.receiver.get(), facts);
            if (sources.slots.empty() || !out.closed_world) {
                if (const auto target = out.monomorphic_targets.find(call.trait_name);
                    target != out.monomorphic_targets.end())
                    out.direct_call_targets.emplace(site, target->second);
                continue;
            }
            for (uint64_t id : sources.slots) {
                if (const auto slot = slots.find(id); slot != slots.end()) {
                    sources.types.insert(slot->second.types.begin(), slot->second.types.end());
                    sources.unknown |= slot->second.unknown;
                }
            }
            if (!sources.unknown && sources.types.size() == 1)
                out.direct_call_targets.emplace(site, *sources.types.begin());
        }
    }
    return out;
}

}  // namespace keel::ir
