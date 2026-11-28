#pragma once

#include "keel/sema/checker.hpp"

#include <optional>
#include <set>

namespace keel::sema {
namespace {

class OwnershipFlow {
public:
    OwnershipFlow(const AstContext& ast, DiagEngine& diag, SemaResult& sema, const std::string& fn)
        : ast_(ast), diag_(diag), sema_(sema), fn_(fn) {}

    void check(const FnDecl& fn, const FnSymbol& signature) {
        enter_scope();
        for (size_t i = 0; i < fn.params.size(); ++i) {
            const auto& param = fn.params[i];
            const bool owned = param.is_move || param.is_own || sema_.types.is_result(signature.param_types[i]);
            bind(param.name, signature.param_types[i], param.span, owned);
        }
        expr(fn.body, signature.ret_type == sema_.types.void_type() ? Use::Discard : Use::Return);
        leave_scope(ast_.exprs.get(fn.body.index).span);
        solve();
    }

private:
    enum class Use { Read, Copy, Move, Observe, Discard, Return, Escape };
    enum class Op { Nop, Init, Read, ReadParent, Copy, Move, Observe, Drop };
    enum class State : uint8_t { Uninitialized, Live, Moved, Handled };
    enum class Obligation { None, Unique, Result };
    using BindingId = size_t;
    using NodeId = size_t;
    using BorrowProjection = std::pair<BindingId, std::string>;

    struct Binding {
        std::string name;
        SemTypeId type;
        bool owned;
        bool captures_view;
        bool is_view;
        StmtId using_stmt;
        bool borrowed_using = false;
    };
    struct Node {
        Op op = Op::Nop;
        BindingId binding = 0;
        Span span{};
        std::vector<NodeId> next;
        std::string projection;
    };
    struct Deferred {
        ExprId expr;
        std::unordered_map<std::string, BindingId> captures;
        bool error_only;
    };
    struct Scope {
        std::unordered_map<std::string, BindingId> names;
        std::vector<BindingId> locals;
        std::vector<Deferred> defers;
    };
    struct Loop { NodeId head; NodeId exit; size_t scope_base; };

    const AstContext& ast_;
    DiagEngine& diag_;
    SemaResult& sema_;
    const std::string& fn_;
    std::vector<Scope> scopes_;
    std::vector<Binding> bindings_;
    std::vector<BindingId> evidence_borrows_;
    std::vector<BorrowProjection> active_borrows_;
    std::vector<Node> graph_{{}};
    std::optional<NodeId> cursor_ = 0;
    std::vector<Loop> loops_;
    std::optional<NodeId> activation_exit_;
    std::set<std::pair<std::string, uint32_t>> diagnostics_;
    std::unordered_set<uint32_t> view_closures_;
    std::optional<size_t> capture_base_;
    bool captures_view_ = false;
    bool replaying_defer_ = false;
    size_t function_base_ = 0;
    size_t trap_base_ = 0;

    void error(const char* code, Span span, const std::string& message) {
        if (diagnostics_.emplace(code, span.offset).second) diag_.error(code, span, message);
    }

    NodeId node() {
        graph_.emplace_back();
        return graph_.size() - 1;
    }

    void edge(std::optional<NodeId> from, NodeId to) {
        if (from) graph_[*from].next.push_back(to);
    }

    void event(Op op, BindingId binding, Span span, std::string projection = {}) {
        if (!cursor_) return;
        const auto next = node();
        graph_[next].op = op;
        graph_[next].binding = binding;
        graph_[next].span = span;
        graph_[next].projection = std::move(projection);
        edge(cursor_, next);
        cursor_ = next;
    }

    std::optional<BindingId> lookup(std::string_view name) const {
        for (auto scope = scopes_.rbegin(); scope != scopes_.rend(); ++scope) {
            if (auto found = scope->names.find(std::string(name)); found != scope->names.end()) return found->second;
        }
        return {};
    }

    std::optional<BindingId> place(ExprId id) const {
        if (!id.valid()) return {};
        const auto& expr = ast_.exprs.get(id.index).kind;
        if (const auto* name = std::get_if<IdentExpr>(&expr)) return lookup(name->path.back());
        if (const auto* field = std::get_if<FieldExpr>(&expr)) return place(field->base);
        return {};
    }

    std::string projection(ExprId id) const {
        if (const auto* field = std::get_if<FieldExpr>(&ast_.exprs.get(id.index).kind)) {
            return projection(field->base) + "." + field->field;
        }
        return {};
    }

    std::optional<BorrowProjection> borrow_projection(ExprId id) const {
        if (!id.valid()) return std::nullopt;
        const auto& kind = ast_.exprs.get(id.index).kind;
        if (const auto* field = std::get_if<FieldExpr>(&kind)) {
            auto base = borrow_projection(field->base);
            if (base) base->second += "." + field->field;
            return base;
        }
        if (const auto* index = std::get_if<IndexExpr>(&kind)) {
            auto base = borrow_projection(index->base);
            if (base) base->second += ".[]";
            return base;
        }
        if (const auto* unary = std::get_if<UnaryExpr>(&kind); unary && unary->op == TokenKind::Star) {
            auto base = borrow_projection(unary->operand);
            if (base) base->second += ".*";
            return base;
        }
        if (const auto root = place(id)) return std::pair{*root, std::string{}};
        return std::nullopt;
    }

    void borrow_call_place(const std::vector<ExprId>* places, size_t index) {
        if (!places || index >= places->size()) return;
        const auto operand = (*places)[index];
        auto place = borrow_projection(operand);
        if (!place) return;
        for (const auto& [binding, path] : active_borrows_) {
            if (binding == place->first && (covers(path, place->second) || covers(place->second, path))) {
                const auto& name = bindings_[binding].name;
                error("E0909", ast_.exprs.get(operand.index).span,
                      "overlapping mutable projections `" + name + path + "` and `" + name + place->second + "`");
                break;
            }
        }
        active_borrows_.push_back(std::move(*place));
    }

    SemTypeId type(ExprId id) const { return sema_.type_of(id, fn_); }

    Obligation obligation(SemTypeId type) const {
        if (sema_.types.is_unique(type)) return Obligation::Unique;
        if (sema_.types.is_result(type)) return Obligation::Result;
        return Obligation::None;
    }

    void bind(const std::string& name, SemTypeId id, Span span, bool owned = true,
              bool captures_view = false, StmtId using_stmt = {}) {
        if (name == "_" || name.empty()) {
            if (owned && cursor_ && obligation(id) != Obligation::None) discarded(id, span);
            return;
        }
        const auto binding = bindings_.size();
        bindings_.push_back({name, id, owned, captures_view, sema_.types.contains_view(id), using_stmt});
        auto& scope = scopes_.back();
        scope.names[name] = binding;
        scope.locals.push_back(binding);
        event(Op::Init, binding, span);
    }

    void enter_scope() { scopes_.emplace_back(); }

    enum class Exit { Normal, Error, Result, Trap };

    Exit result_exit(ExprId id) const {
        if (!id.valid() || !sema_.types.is_result(type(id))) return Exit::Normal;
        if (const auto* call = std::get_if<CallExpr>(&ast_.exprs.get(id.index).kind)) {
            if (const auto* name = std::get_if<IdentExpr>(&ast_.exprs.get(call->callee.index).kind);
                name && name->path.size() == 1) {
                if (name->path.front() == "Ok") return Exit::Normal;
                if (name->path.front() == "Err") return Exit::Error;
            }
        }
        return Exit::Result;
    }

    void exit_scopes(size_t base, Span span, Exit reason = Exit::Normal) {
        if (!cursor_) return;
        for (size_t i = scopes_.size(); i > base; --i) {
            const auto defers = scopes_[i - 1].defers;
            for (auto item = defers.rbegin(); item != defers.rend(); ++item) {
                if (item->error_only && reason == Exit::Normal) continue;
                const auto skip = item->error_only && reason == Exit::Result ? cursor_ : std::nullopt;
                enter_scope();
                scopes_.back().names = item->captures;
                const bool saved = replaying_defer_;
                replaying_defer_ = true;
                expr(item->expr, Use::Discard);
                replaying_defer_ = saved;
                scopes_.pop_back();
                if (skip) {
                    const auto join = node();
                    edge(skip, join);
                    edge(cursor_, join);
                    cursor_ = join;
                }
            }
            if (reason != Exit::Trap) {
                for (auto binding : scopes_[i - 1].locals) event(Op::Drop, binding, span);
            }
        }
    }

    void trap_edge(Span span) {
        if (!cursor_ || replaying_defer_ ||
            std::none_of(scopes_.begin() + trap_base_, scopes_.end(), [](const auto& scope) {
                return std::ranges::any_of(scope.defers, &Deferred::error_only);
            })) return;
        const auto normal = cursor_;
        exit_scopes(trap_base_, span, Exit::Trap);
        cursor_ = normal;
    }

    void leave_scope(Span span, Exit reason = Exit::Normal) {
        exit_scopes(scopes_.size() - 1, span, reason);
        scopes_.pop_back();
    }

    void discarded(SemTypeId type, Span span) {
        if (!cursor_) return;
        switch (obligation(type)) {
            case Obligation::Unique:
                error("E0709", span, "discarded an `@unique` resource");
                break;
            case Obligation::Result:
                error("E0711", span, "discarded an unobserved Result");
                break;
            case Obligation::None:
                break;
        }
    }

    bool carries_view_closure(ExprId id) const {
        if (!id.valid()) return false;
        if (view_closures_.contains(id.index)) return true;
        const auto binding = place(id);
        return binding && bindings_[*binding].captures_view;
    }

    void use_place(BindingId binding, Use use, SemTypeId type, Span span, std::string projection = {}) {
        if (bindings_[binding].borrowed_using && (use == Use::Move || use == Use::Copy || use == Use::Escape))
            error("E0911", span, "isolate cannot transfer an outer `using` resource");
        if (use == Use::Move && std::ranges::find(evidence_borrows_, binding) != evidence_borrows_.end())
            error("E0910", span, "cannot consume a `using` binding while it supplies evidence");
        const auto kind = obligation(type);
        if (use == Use::Return && sema_.types.is_result(type)) use = Use::Move;
        if (use == Use::Observe && kind == Obligation::Unique) use = Use::Move;
        if (use == Use::Discard && kind != Obligation::None && !bindings_[binding].using_stmt.valid()) {
            event(Op::Drop, binding, span, std::move(projection));
            return;
        }
        Op op = Op::Read;
        if (use == Use::Move) op = Op::Move;
        else if (use == Use::Observe && kind == Obligation::Result) op = Op::Observe;
        else if (use == Use::Copy || use == Use::Return || use == Use::Escape) op = Op::Copy;
        event(op, binding, span, std::move(projection));
    }

    void exit_function(Span span, Exit reason) {
        if (!replaying_defer_) exit_scopes(function_base_, span, reason);
        if (activation_exit_) edge(cursor_, *activation_exit_);
        cursor_.reset();
    }

    void jump_loop(bool is_break, Span span) {
        if (loops_.empty()) return;
        const auto loop = loops_.back();
        exit_scopes(loop.scope_base, span);
        edge(cursor_, is_break ? loop.exit : loop.head);
        cursor_.reset();
    }

    void branch(ExprId yes, ExprId no, Use use, const std::string& binding = {},
                SemTypeId payload = kInvalidType) {
        const auto start = cursor_;
        const auto join = this->node();
        enter_scope();
        if (!binding.empty()) bind(binding, payload, ast_.exprs.get(yes.index).span);
        expr(yes, use);
        leave_scope(ast_.exprs.get(yes.index).span);
        edge(cursor_, join);
        cursor_ = start;
        expr(no, use);
        edge(cursor_, join);
        cursor_ = start ? std::optional<NodeId>{join} : std::nullopt;
    }

    SemTypeId payload_type(SemTypeId ty, const std::string& tag, size_t i) const {
        if (ty >= sema_.types.size()) return kInvalidType;
        const auto& kind = sema_.types.get(ty).kind;
        if (const auto* opt = std::get_if<OptionTypeSem>(&kind)) return tag == "Some" ? opt->inner : kInvalidType;
        if (const auto* result = std::get_if<ResultTypeSem>(&kind)) return tag == "Ok" ? result->ok : result->err;
        if (const auto* en = std::get_if<EnumTypeSem>(&kind)) {
            auto variant = std::ranges::find(en->variants, tag, &EnumVariantSem::name);
            if (variant != en->variants.end() && i < variant->payload_types.size()) return variant->payload_types[i];
        }
        return kInvalidType;
    }

    void loop(ExprId test, ExprId body, Span span, std::string binding = {}) {
        const auto start = cursor_;
        const auto head = node();
        const auto exit = node();
        edge(cursor_, head);
        cursor_ = head;
        if (test.valid()) expr(test, Use::Read);
        const auto* literal = test.valid() ? std::get_if<BoolExpr>(&ast_.exprs.get(test.index).kind) : nullptr;
        if (!literal || !literal->value) edge(cursor_, exit);
        if (literal && !literal->value) cursor_.reset();

        loops_.push_back({head, exit, scopes_.size()});
        enter_scope();
        if (!binding.empty()) bind(binding, sema_.types.i64_type(), span);
        expr(body, Use::Discard);
        leave_scope(span);
        loops_.pop_back();
        edge(cursor_, head);
        cursor_ = start ? std::optional<NodeId>{exit} : std::nullopt;
    }

    using MovePath = std::pair<std::string, SemTypeId>;
    using PatternMoves = std::vector<std::vector<MovePath>>;

    PatternMoves pattern_moves(const CheckedPattern& pattern, const std::string& path) const {
        using Kind = CheckedPattern::Kind;
        if (pattern.kind == Kind::Bind && pattern.mode == BindingMode::Move) return {{{path, pattern.type}}};
        if (pattern.kind == Kind::Or) {
            PatternMoves alternatives;
            for (const auto& child : pattern.children) {
                auto branch = pattern_moves(child, path);
                alternatives.insert(alternatives.end(), std::make_move_iterator(branch.begin()),
                                    std::make_move_iterator(branch.end()));
            }
            return alternatives;
        }
        if (pattern.kind == Kind::Struct) {
            const auto& fields = std::get<StructTypeSem>(sema_.types.get(pattern.type).kind).fields;
            PatternMoves combinations{{}};
            for (size_t index = 0; index < pattern.children.size(); ++index) {
                auto projections = pattern_moves(pattern.children[index], path + "." + fields[index].name);
                PatternMoves next;
                for (const auto& prior : combinations) {
                    for (const auto& projection : projections) {
                        auto joined = prior;
                        joined.insert(joined.end(), projection.begin(), projection.end());
                        next.push_back(std::move(joined));
                    }
                }
                combinations = std::move(next);
            }
            return combinations;
        }
        for (const auto& child : pattern.children) {
            const auto nested = pattern_moves(child, path);
            if (std::ranges::any_of(nested, [](const auto& locations) { return !locations.empty(); }))
                return {{{path, pattern.type}}};
        }
        return {{}};
    }

    void commit_pattern_moves(const CheckedPattern& pattern, ExprId subject, Span span) {
        const auto original = place(subject);
        if (!original || !cursor_) return;
        const auto paths = pattern_moves(pattern, projection(subject));
        if (paths.size() == 1) {
            for (const auto& [name, type] : paths.front())
                if (bindings_[*original].using_stmt.valid())
                    error("E0910", span, "use `move` on the entire `using` binding before destructuring");
                else
                    use_place(*original, Use::Move, type, span, name);
            return;
        }
        const auto start = cursor_;
        const auto join = node();
        for (const auto& alternative : paths) {
            cursor_ = start;
            for (const auto& [name, type] : alternative)
                if (bindings_[*original].using_stmt.valid())
                    error("E0910", span, "use `move` on the entire `using` binding before destructuring");
                else
                    use_place(*original, Use::Move, type, span, name);
            edge(cursor_, join);
        }
        cursor_ = join;
    }

    void stmt(StmtId id) {
        const auto& node = ast_.stmts.get(id.index);
        std::visit([&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                if (const auto* plan = sema_.pattern(s.pattern, fn_)) {
                    expr(s.init, Use::Read);
                    commit_pattern_moves(plan->pattern, s.init, node.span);
                    for (const auto& [name, binding] : plan->bindings)
                        bind(name, binding.type, node.span, binding.mode == BindingMode::Move);
                    return;
                }
                expr(s.init, s.name == "_" ? Use::Discard : Use::Copy);
                if (s.name != "_") bind(s.name, type(s.init), node.span, true, carries_view_closure(s.init),
                                         s.is_using ? id : StmtId{});
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                const auto binding = place(s.target);
                const auto path = projection(s.target);
                const bool replaces_place = binding && s.op == TokenKind::Eq;
                if (replaces_place) {
                    if (path.empty() && bindings_[*binding].using_stmt.valid())
                        error("E0910", node.span, "cannot replace an armed `using` binding");
                    if (!path.empty()) event(Op::ReadParent, *binding, node.span, path);
                } else {
                    expr(s.target, Use::Read);
                }
                expr(s.value, path.empty() ? Use::Copy : Use::Escape);
                if (replaces_place) {
                    event(Op::Drop, *binding, node.span, path);
                    event(Op::Init, *binding, node.span, path);
                    bindings_[*binding].captures_view |= carries_view_closure(s.value);
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                expr(s.value, Use::Return);
                exit_function(node.span, result_exit(s.value));
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                Deferred item{s.expr, {}, s.error_only};
                for (const auto& scope : scopes_) {
                    for (const auto& [name, binding] : scope.names) item.captures[name] = binding;
                }
                scopes_.back().defers.push_back(std::move(item));
                if (s.error_only) trap_edge(node.span);
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                loop(s.cond, s.body, node.span);
            } else if constexpr (std::is_same_v<T, ForStmt>) {
                expr(s.iter, Use::Read);
                loop({}, s.body, node.span, s.binding);
            } else if constexpr (std::is_same_v<T, BreakStmt> || std::is_same_v<T, ContinueStmt>) {
                jump_loop(std::is_same_v<T, BreakStmt>, node.span);
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                expr(s.expr, Use::Discard);
            }
        }, node.kind);
    }

    void expr(ExprId id, Use use) {
        if (!id.valid()) return;
        const auto& node = ast_.exprs.get(id.index);
        const auto ty = type(id);
        if (use == Use::Return && sema_.types.contains_view(ty)) {
            error("E0712", node.span, "cannot return an `@view` value");
        }
        std::visit([&](const auto& e) {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IdentExpr>) {
                if (const auto binding = lookup(e.path.back())) {
                    if (capture_base_ && *binding < *capture_base_) {
                        captures_view_ |= bindings_[*binding].is_view || bindings_[*binding].captures_view;
                    }
                    if (use == Use::Move && bindings_[*binding].using_stmt.valid())
                        sema_.using_moves[sema_.using_destructors.contains(fn_) ? fn_ : std::string{}][id.index] =
                            bindings_[*binding].using_stmt;
                    use_place(*binding, use, ty, node.span);
                } else if (use == Use::Discard) {
                    discarded(ty, node.span);
                }
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                if (const auto binding = place(id)) {
                    if (capture_base_ && *binding < *capture_base_) captures_view_ |= bindings_[*binding].is_view;
                    if (use == Use::Move && bindings_[*binding].using_stmt.valid())
                        error("E0910", node.span, "move the entire `using` binding before moving a field");
                    use_place(*binding, use, ty, node.span, projection(id));
                } else {
                    expr(e.base, Use::Read);
                    if (use == Use::Discard) discarded(ty, node.span);
                }
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                expr(e.base, Use::Read);
                expr(e.index, Use::Read);
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwMove) {
                    expr(e.operand, Use::Move);
                    if (use == Use::Discard) discarded(ty, node.span);
                } else if (e.op == TokenKind::KwTry) {
                    expr(e.operand, Use::Observe);
                    const auto ok = cursor_;
                    exit_function(node.span, Exit::Error);
                    cursor_ = ok;
                    if (use == Use::Discard) discarded(ty, node.span);
                } else {
                    expr(e.operand, Use::Read);
                }
            } else if constexpr (std::is_same_v<T, NewExpr>) {
                expr(e.manager, Use::Read);
                expr(e.operand, Use::Escape);
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    expr(e.lhs, Use::Read);
                    branch(e.rhs, {}, use);
                    if (use == Use::Discard) discarded(ty, node.span);
                } else {
                    expr(e.lhs, Use::Read);
                    expr(e.rhs, Use::Read);
                }
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                if (sema_.types.is_dyn_trait(ty) && sema_.types.contains_view(type(e.expr))) {
                    error("E0712", node.span, "cannot erase an `@view` value as `dyn`");
                }
                expr(e.expr, use);
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                expr(e.spread_base, Use::Copy);
                const auto field_use = sema_.types.contains_view(ty) ? Use::Copy : Use::Escape;
                for (const auto& field : e.fields) expr(field.value, field_use);
                if (use == Use::Discard) discarded(ty, node.span);
            } else if constexpr (std::is_same_v<T, BranchHintExpr>) {
                expr(e.condition, Use::Read);
            } else if constexpr (std::is_same_v<T, TemplateExpr>) {
                const auto start = cursor_;
                for (const auto& hole : e.holes) expr(hole.expr, Use::Read);
                if (start && e.tag == TemplateTag::Log) {
                    const auto join = this->node();
                    edge(start, join);
                    edge(cursor_, join);
                    cursor_ = join;
                }
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                for (auto item : e.elems) expr(item, Use::Escape);
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                const auto& callee = ast_.exprs.get(e.callee.index).kind;
                if (const auto* island = sema_.island_call(id, fn_)) {
                    expr(island->receiver, Use::Read);
                    using Kind = IslandCall::Kind;
                    if (island->kind == Kind::WithMut || island->kind == Kind::WithRef ||
                        island->kind == Kind::WithFrozen) {
                        const auto start = cursor_;
                        const auto join = this->node();
                        const auto previous_exit = std::exchange(activation_exit_, join);
                        const auto base = std::exchange(function_base_, scopes_.size());
                        auto loops = std::exchange(loops_, {});
                        enter_scope();
                        if (island->root_binding != "_")
                            bind(island->root_binding, island->root_ref, node.span);
                        expr(island->operand, ty == sema_.types.void_type() ? Use::Discard : Use::Return);
                        leave_scope(node.span);
                        edge(cursor_, join);
                        cursor_ = start ? std::optional<NodeId>{join} : std::nullopt;
                        loops_ = std::move(loops);
                        function_base_ = base;
                        activation_exit_ = previous_exit;
                    } else {
                        expr(island->operand, island->kind == Kind::Evacuate ? Use::Observe : Use::Read);
                    }
                    if (use == Use::Discard) discarded(ty, node.span);
                    return;
                }
                if (const auto* isolate = sema_.isolate(id, fn_)) {
                    for (const auto& capture : isolate->captures) {
                        if (const auto binding = lookup(capture.name))
                            use_place(*binding, Use::Read, capture.type, node.span);
                    }
                    const auto caller = cursor_;
                    const auto body = this->node();
                    edge(caller, body);
                    cursor_ = body;
                    const auto base = std::exchange(function_base_, scopes_.size());
                    const auto trap_base = std::exchange(trap_base_, scopes_.size());
                    const auto previous_exit = std::exchange(activation_exit_, {});
                    auto loops = std::exchange(loops_, {});
                    const auto replay = std::exchange(replaying_defer_, false);
                    enter_scope();
                    for (const auto& capture : isolate->captures) {
                        const auto original = lookup(capture.name);
                        const auto managed = original && bindings_[*original].using_stmt.valid();
                        bind(capture.name, capture.type, capture.span, false);
                        if (managed) bindings_.back().borrowed_using = true;
                    }
                    expr(isolate->body, isolate->result == sema_.types.void_type() ? Use::Discard : Use::Return);
                    leave_scope(node.span);
                    replaying_defer_ = replay;
                    loops_ = std::move(loops);
                    function_base_ = base;
                    trap_base_ = trap_base;
                    activation_exit_ = previous_exit;
                    cursor_ = caller;
                    if (use == Use::Discard) discarded(ty, node.span);
                    return;
                }
                if (const auto* spawn = sema_.spawn_closure(id, fn_)) {
                    expr(std::get<FieldExpr>(callee).base, Use::Read);
                    if (spawn->body.valid()) {
                        for (const auto& capture : spawn->captures) {
                            if (const auto binding = lookup(capture.name))
                                use_place(*binding, sema_.types.is_result(capture.type) ||
                                          sema_.types.is_unique(capture.type) ? Use::Move : Use::Read,
                                          capture.type, node.span);
                        }
                        const auto caller = cursor_;
                        const auto body = this->node();
                        edge(caller, body);
                        cursor_ = body;
                        const auto base = std::exchange(function_base_, scopes_.size());
                        const auto trap_base = std::exchange(trap_base_, scopes_.size());
                        const auto previous_exit = std::exchange(activation_exit_, {});
                        auto loops = std::exchange(loops_, {});
                        const auto replay = std::exchange(replaying_defer_, false);
                        enter_scope();
                        for (const auto& capture : spawn->captures)
                            bind(capture.name, capture.type, capture.span, true);
                        expr(spawn->body, Use::Discard);
                        leave_scope(node.span);
                        replaying_defer_ = replay;
                        loops_ = std::move(loops);
                        function_base_ = base;
                        trap_base_ = trap_base;
                        activation_exit_ = previous_exit;
                        cursor_ = caller;
                    } else {
                        expr(spawn->callable, Use::Read);
                    }
                    if (use == Use::Discard) discarded(ty, node.span);
                    return;
                }
                const auto target = sema_.call_target(id, fn_);
                const auto* signature = sema_.symbols.lookup_fn(target);
                const auto* places = sema_.borrowed_places(id, fn_);
                const auto borrow_base = active_borrows_.size();
                size_t receiver = 0;
                if (const auto* field = std::get_if<FieldExpr>(&callee)) {
                    if (signature && !signature->param_names.empty() && signature->param_names.front() == "self") {
                        receiver = 1;
                        const auto binding = place(field->base);
                        const bool moves_self = field->field == "destroy" ||
                            (field->field == "close" && binding &&
                             (bindings_[*binding].using_stmt.valid() || bindings_[*binding].borrowed_using)) ||
                            (!signature->param_moves.empty() && signature->param_moves.front());
                        expr(field->base, moves_self ? Use::Move : Use::Read);
                        borrow_call_place(places, 0);
                    } else {
                        expr(field->base, Use::Read);
                    }
                } else {
                    expr(e.callee, Use::Read);
                }
                for (size_t i = 0; i < e.args.size(); ++i) {
                    const bool move = signature && i + receiver < signature->param_moves.size() &&
                        signature->param_moves[i + receiver];
                    expr(e.args[i], move ? Use::Move : Use::Escape);
                    borrow_call_place(places, i + receiver);
                }
                active_borrows_.resize(borrow_base);
                if (use == Use::Discard) discarded(ty, node.span);
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                enter_scope();
                for (auto statement : e.stmts) stmt(statement);
                expr(e.tail, use);
                if (carries_view_closure(e.tail)) view_closures_.insert(id.index);
                leave_scope(node.span, result_exit(e.tail));
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                expr(e.cond, Use::Read);
                branch(e.then_branch, e.else_branch, use);
                if (carries_view_closure(e.then_branch) || carries_view_closure(e.else_branch)) view_closures_.insert(id.index);
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                expr(e.lhs, Use::Observe);
                branch(e.handler, {}, use, e.err_binding, payload_type(type(e.lhs), "Err", 0));
            } else if constexpr (std::is_same_v<T, SelectExpr>) {
                for (const auto& arm : e.arms) {
                    expr(arm.operand, Use::Read);
                    expr(arm.payload, Use::Read);
                }
                const auto start = cursor_;
                const auto join = this->node();
                for (const auto& arm : e.arms) {
                    const auto entry = this->node();
                    edge(start, entry);
                    cursor_ = entry;
                    enter_scope();
                    if (!arm.binder.empty() && arm.binder != "_")
                        bind(arm.binder, sema_.select_recv_type(arm.operand, fn_), arm.span, true);
                    expr(arm.body, use);
                    if (carries_view_closure(arm.body)) view_closures_.insert(id.index);
                    leave_scope(arm.span);
                    edge(cursor_, join);
                }
                cursor_ = start && !e.arms.empty() ? std::optional<NodeId>{join} : std::nullopt;
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                const auto subject_use = sema_.types.is_result(type(e.scrutinee)) ? Use::Observe : Use::Read;
                expr(e.scrutinee, subject_use);
                const auto start = cursor_;
                const auto join = this->node();
                auto next = start;
                for (const auto& arm : e.arms) {
                    const auto entry = this->node();
                    edge(next, entry);
                    const auto* plan = sema_.pattern(arm.pat, fn_);
                    const auto failure = this->node();
                    if (!plan || !plan->pattern.unconstrained()) edge(next, failure);
                    cursor_ = entry;
                    if (arm.guard.valid()) {
                        enter_scope();
                        if (plan) for (const auto& [name, binding] : plan->bindings)
                            bind(name, binding.type, arm.span, false);
                        expr(arm.guard, Use::Read);
                        leave_scope(arm.span);
                        edge(cursor_, failure);
                        const auto success = this->node();
                        edge(cursor_, success);
                        cursor_ = success;
                    }
                    enter_scope();
                    if (plan) {
                        commit_pattern_moves(plan->pattern, e.scrutinee, arm.span);
                        for (const auto& [name, binding] : plan->bindings)
                            bind(name, binding.type, arm.span, binding.mode == BindingMode::Move ||
                                sema_.types.is_result(binding.type));
                    }
                    expr(arm.body, use);
                    if (carries_view_closure(arm.body)) view_closures_.insert(id.index);
                    leave_scope(arm.span);
                    edge(cursor_, join);
                    next = failure;
                }
                cursor_ = start ? std::optional<NodeId>{join} : std::nullopt;
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                const auto borrowed = evidence_borrows_.size();
                for (const auto& binding : e.bindings) {
                    const bool builtin = binding.name.empty() || binding.name == "mem" ||
                        binding.name == "task" || binding.name == "err";
                    expr(binding.value, builtin ? Use::Read : Use::Escape);
                    if (builtin) {
                        if (const auto resource = place(binding.value);
                            resource && bindings_[*resource].using_stmt.valid())
                            evidence_borrows_.push_back(*resource);
                    }
                }
                expr(e.body, use);
                evidence_borrows_.resize(borrowed);
                if (carries_view_closure(e.body)) view_closures_.insert(id.index);
            } else if constexpr (std::is_same_v<T, ClosureExpr>) {
                const auto start = cursor_;
                const auto outer_capture = std::exchange(capture_base_, bindings_.size());
                const auto outer_view = std::exchange(captures_view_, false);
                const auto* signature = sema_.types.function(ty);
                const auto base = std::exchange(function_base_, scopes_.size());
                const auto trap_base = std::exchange(trap_base_, scopes_.size());
                const auto previous_exit = std::exchange(activation_exit_, {});
                auto loops = std::exchange(loops_, {});
                if (start && signature) {
                    cursor_ = this->node();
                    edge(start, *cursor_);
                } else {
                    cursor_.reset();
                }
                enter_scope();
                for (size_t i = 0; i < e.params.size(); ++i)
                    bind(e.params[i], signature ? signature->params[i] : kInvalidType, node.span, false);
                expr(e.body, signature && signature->ret != sema_.types.void_type() ? Use::Return : Use::Read);
                leave_scope(node.span);
                cursor_ = start;
                if (captures_view_) view_closures_.insert(id.index);
                captures_view_ = outer_view || captures_view_;
                capture_base_ = outer_capture;
                loops_ = std::move(loops);
                function_base_ = base;
                trap_base_ = trap_base;
                activation_exit_ = previous_exit;
            }
        }, node.kind);
        const auto* binary = std::get_if<BinaryExpr>(&node.kind);
        const auto* unary = std::get_if<UnaryExpr>(&node.kind);
        if (std::holds_alternative<CallExpr>(node.kind) || std::holds_alternative<NewExpr>(node.kind) ||
            std::holds_alternative<IndexExpr>(node.kind) || std::holds_alternative<CastExpr>(node.kind) ||
            std::holds_alternative<SelectExpr>(node.kind) ||
            (unary && (unary->op == TokenKind::Minus || unary->op == TokenKind::Star)) ||
            (binary && (binary->op == TokenKind::Plus || binary->op == TokenKind::Minus ||
                        binary->op == TokenKind::Star || binary->op == TokenKind::Slash ||
                        binary->op == TokenKind::Percent || binary->op == TokenKind::PlusPlus ||
                        binary->op == TokenKind::Shl || binary->op == TokenKind::Shr))) {
            trap_edge(node.span);
        }
        if ((use == Use::Return || use == Use::Escape) && carries_view_closure(id)) {
            error("E0712", node.span, "an escaping closure cannot capture an `@view` value");
        }
    }

    struct TrackedPlace {
        std::string projection;
        Obligation kind;
    };

    static bool covers(std::string_view outer, std::string_view inner) {
        return outer.empty() || inner == outer ||
            (inner.starts_with(outer) && inner.size() > outer.size() && inner[outer.size()] == '.');
    }

    static Op relevant_operation(const Node& node, const TrackedPlace& location) {
        const bool same_or_outer = covers(node.projection, location.projection);
        const bool parent = node.projection != location.projection && covers(location.projection, node.projection);
        if (node.op == Op::ReadParent) return parent ? Op::Read : Op::Nop;
        if (same_or_outer) return node.op;
        if (parent && (node.op == Op::Read || node.op == Op::Copy || node.op == Op::Move || node.op == Op::Observe)) {
            return Op::Read;
        }
        return Op::Nop;
    }

    void collect_places(SemTypeId type, const std::string& path, std::vector<TrackedPlace>& locations,
                        std::unordered_set<SemTypeId>& active) const {
        if (type >= sema_.types.size() || !active.insert(type).second) return;
        const auto* structure = std::get_if<StructTypeSem>(&sema_.types.get(type).kind);
        const auto kind = structure && !structure->is_unique ? Obligation::None : obligation(type);
        if (kind != Obligation::None) locations.push_back({path, kind});
        if (structure) {
            for (const auto& field : structure->fields) collect_places(field.type, path + "." + field.name, locations, active);
        }
        active.erase(type);
    }

    State transition(Op operation, Span span, State state, const Binding& binding, const TrackedPlace& location) {
        if (operation == Op::Init) return State::Live;
        if (state == State::Uninitialized) return state;
        const auto name = binding.name + location.projection;
        if (operation == Op::Drop) {
            if (state == State::Live && binding.owned && !binding.using_stmt.valid()) {
                if (location.kind == Obligation::Unique) {
                    error("E0709", span, "live `@unique` resource `" + name + "` would be lost");
                } else if (location.kind == Obligation::Result) {
                    error("E0711", span, "unobserved Result `" + name + "` would be lost");
                }
            }
            return state;
        }
        if (state == State::Moved) {
            error(binding.using_stmt.valid() ? "E0910" : "E0208", span, "use of moved value `" + name + "`");
            return state;
        }
        if (operation == Op::Move) {
            if (location.kind == Obligation::Unique && !binding.owned) {
                error("E0713", span, "cannot move borrowed `@unique` value `" + name + "`");
            }
            return State::Moved;
        }
        if (operation == Op::Observe && location.kind == Obligation::Result) return State::Handled;
        if (operation == Op::Copy && state == State::Live) {
            if (location.kind == Obligation::Unique) {
                error("E0713", span, "implicit copy of `@unique` value `" + name + "`; use `move`");
            } else if (location.kind == Obligation::Result) {
                error("E0710", span, "implicit copy of unobserved Result `" + name + "`");
            }
        }
        return state;
    }

    void solve() {
        std::vector<std::vector<TrackedPlace>> locations(bindings_.size());
        for (BindingId id = 0; id < bindings_.size(); ++id) {
            std::unordered_set<SemTypeId> active;
            collect_places(bindings_[id].type, {}, locations[id], active);
            if (bindings_[id].using_stmt.valid() &&
                std::ranges::none_of(locations[id], [](const auto& place) { return place.projection.empty(); }))
                locations[id].push_back({{}, Obligation::Unique});
        }
        for (const auto& node : graph_) {
            if (node.op != Op::Move) continue;
            auto& paths = locations[node.binding];
            if (std::ranges::none_of(paths, [&](const auto& slot) { return slot.projection == node.projection; })) {
                paths.push_back({node.projection, Obligation::None});
            }
        }
        for (BindingId id = 0; id < bindings_.size(); ++id) {
            for (const auto& location : locations[id]) {
                std::vector<uint8_t> visited(graph_.size());
                std::vector<std::pair<NodeId, State>> pending{{0, State::Uninitialized}};
                while (!pending.empty()) {
                    const auto [index, input] = pending.back();
                    pending.pop_back();
                    const auto bit = static_cast<uint8_t>(1u << static_cast<unsigned>(input));
                    if (visited[index] & bit) continue;
                    visited[index] |= bit;
                    const auto& node = graph_[index];
                    const auto op = node.binding == id ? relevant_operation(node, location) : Op::Nop;
                    const auto output = op == Op::Nop ? input : transition(op, node.span, input, bindings_[id], location);
                    for (auto next : node.next) pending.emplace_back(next, output);
                }
            }
        }
    }

};

void check_ownership(const AstContext& ast, DiagEngine& diag, SemaResult& sema,
                     const FnDecl& fn, const std::string& name) {
    if (const auto* signature = sema.symbols.lookup_fn(name)) {
        OwnershipFlow(ast, diag, sema, name).check(fn, *signature);
    }
}

}  // namespace
}  // namespace keel::sema
