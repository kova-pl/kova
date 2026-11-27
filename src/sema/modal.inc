const VarSymbol* Checker::binding_of(ExprId expression) const {
    if (!expression.valid()) return nullptr;
    const auto* ident = std::get_if<IdentExpr>(&ast_.exprs.get(expression.index).kind);
    return ident && ident->path.size() == 1 ? res_.symbols.lookup_var(ident->path.front()) : nullptr;
}

const Checker::Activation* Checker::activation_of(ExprId expression) const {
    const auto* binding = binding_of(expression);
    if (!binding) return nullptr;
    for (auto activation = activations_.rbegin(); activation != activations_.rend(); ++activation) {
        if (activation->handle == binding->name && activation->handle_depth == binding->scope_depth)
            return &*activation;
    }
    return nullptr;
}

const Checker::Activation* Checker::active_mut_island() const {
    for (auto activation = activations_.rbegin(); activation != activations_.rend(); ++activation) {
        if (activation->kind == IslandCall::Kind::WithMut) return &*activation;
    }
    return nullptr;
}

bool Checker::check_pinned(ExprId expression, Span span) {
    const auto* activation = activation_of(expression);
    if (!activation) return false;
    diag_.error("E0904", span, "pinned island cannot be moved, destroyed, or collected",
                "`" + activation->handle + "` is borrowed by an enclosing activation");
    return true;
}

bool Checker::mode_crossing(SemTypeId type) const {
    const auto& types = res_.types;
    return !types.contains_ref(type) && !types.contains_slice(type) && !types.contains_view(type) &&
        !types.contains_opaque_storage(type) && !types.contains_arena_handle(type);
}

void Checker::check_activation_result(ExprId value, SemTypeId type, Span span) {
    const auto& scope = activations_.back();
    if (!mode_crossing(type) || (value.valid() && local_ref_scopes_[value.index] >= scope.depth))
        diag_.error("E0905", span, "value cannot cross the activation boundary",
                    "return a ModeCrossing value and evacuate any island-bound buffer");
}

SemTypeId Checker::check_activation(ExprId id, ExprId receiver, ExprId callable,
                                   SemTypeId root, IslandCall::Kind kind, SemTypeId expected) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto* closure = std::get_if<ClosureExpr>(&ast_.exprs.get(callable.index).kind);
    const auto* handle = binding_of(receiver);
    if (!closure || closure->params.size() != 1 || !handle) {
        diag_.error("E0202", span, "island activation requires an island binding and an inline one-parameter closure");
        return res_.types.error_type();
    }
    if (in_match_guard_) diag_.error("E0845", span, "match guard cannot activate an island");
    if (kind == IslandCall::Kind::WithMut) check_pinned(receiver, span);
    const auto root_ref = res_.types.make_heap_ref(root,
        kind == IslandCall::Kind::WithMut ? RefCap::Mut : RefCap::Any);
    if (!closure->param_types.empty() && closure->param_types.front().valid() &&
        resolve_type(closure->param_types.front()) != root_ref) {
        diag_.error("E0902", span, "invalid activation root capability or target",
                    "the root binder requires `" + res_.types.to_string(root_ref) + "`");
    }
    if (res_.types.contains_any_error(root))
        diag_.error("E0907", span, "AnyError cannot be stored in an arena allocation");
    const auto declared = closure->ret.valid() ? resolve_type(closure->ret) : expected;
    const auto previous_ret = std::exchange(current_fn_ret_, declared);
    const auto previous_cleanups = std::exchange(pending_cleanups_, size_t{1});
    const auto previous_loops = std::exchange(loop_depth_, 0);
    const auto previous_ambient = ambient_manager_scope_;
    res_.symbols.push_scope();
    const auto depth = res_.symbols.scope_depth();
    activations_.push_back({kind, handle->name, handle->scope_depth, depth});
    if (kind == IslandCall::Kind::WithMut) {
        memory_scopes_.push_back({id, handle->name, handle->scope_depth, previous_ambient});
        ambient_manager_scope_ = depth;
    }
    const auto& binder = closure->params.front();
    if (binder != "_") define_local({binder, root_ref, false, span, 0, depth});
    const auto body_type = check_expr(closure->body, declared);
    const auto result = current_fn_ret_ != kInvalidType ? current_fn_ret_ : body_type;
    const auto body_span = ast_.exprs.get(closure->body.index).span;
    check_activation_result(closure->body, body_type, body_span);
    if (result != body_type && !mode_crossing(result) && mode_crossing(body_type))
        check_activation_result({}, result, span);
    if (body_type != res_.types.void_type() && !value_compatible(result, body_type, body_span)) {
        diag_.error("E0202", body_span, "activation body does not return `" + res_.types.to_string(result) + "`");
    }
    if (body_type == res_.types.void_type() && result != body_type &&
        activations_.back().inferred_ret == kInvalidType) {
        diag_.error("E0202", body_span, "activation must produce a value of type `" + res_.types.to_string(result) + "`");
    }
    activations_.pop_back();
    if (kind == IslandCall::Kind::WithMut) memory_scopes_.pop_back();
    res_.symbols.pop_scope();
    ambient_manager_scope_ = previous_ambient;
    loop_depth_ = previous_loops;
    pending_cleanups_ = previous_cleanups;
    current_fn_ret_ = previous_ret;
    res_.island_calls[current_mono_fn_][id.index] = {kind, receiver, closure->body, binder, root_ref};
    return result;
}

SemTypeId Checker::check_freeze(ExprId id, ExprId operand) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto type = check_expr(operand);
    const auto* island = res_.types.island(type);
    const auto* move = std::get_if<UnaryExpr>(&ast_.exprs.get(operand.index).kind);
    if (!island || island->generic_name != "MutIsland" || !move || move->op != TokenKind::KwMove) {
        diag_.error("E0713", span, "`freeze` requires `move` of a mutable island");
        return res_.types.error_type();
    }
    if (res_.types.contains_unsafe_cell(island->type_arguments.front())) {
        diag_.error("E0908", span, "cannot freeze an island containing an UnsafeCell",
                    "freezing requires permanently read-only storage");
        return res_.types.error_type();
    }
    const auto frozen = generic_structs_.find("FrozenIsland");
    if (frozen == generic_structs_.end()) return res_.types.error_type();
    const auto arguments = island->type_arguments;
    const auto out = instantiate_struct(frozen->second, arguments, span);
    res_.island_calls[current_mono_fn_][id.index] = {IslandCall::Kind::Freeze, {}, operand};
    return out;
}

SemTypeId Checker::check_evacuate(ExprId id, ExprId receiver, ExprId operand, SemTypeId expected) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto type = check_expr(operand, expected);
    const auto* binding = binding_of(receiver);
    const auto* memory = memory_scopes_.empty() ? nullptr : &memory_scopes_.back();
    const bool outer = binding && memory && memory->handle == binding->name &&
        memory->handle_depth == binding->scope_depth;
    const auto* read = activation_of(receiver);
    if (!outer && (!read || read->kind != IslandCall::Kind::WithRef)) {
        diag_.error("E0905", span, "evacuation requires an active source island",
                    "call `evacuate` while the source memory is live and activated");
        return res_.types.error_type();
    }
    if (!mode_crossing(type) || res_.types.is_unique(type) || res_.types.contains_any_error(type)) {
        diag_.error("E0905", span, "evacuate requires an Evacuable value",
                    "the value tree must contain copyable data with no references or opaque storage");
        return res_.types.error_type();
    }
    if (res_.types.contains_island_buffer(type)) {
        if (current_effects_ & NoAlloc) diag_.error("E0219", span, "`evacuate` may allocate in the destination");
        if (outer) {
            res_.evacuation_scopes[current_mono_fn_].insert(memory->expression.index);
            local_ref_scopes_[id.index] = memory->destination_depth;
        } else {
            local_ref_scopes_[id.index] = ambient_manager_scope_;
        }
    }
    res_.island_calls[current_mono_fn_][id.index] = {IslandCall::Kind::Evacuate, receiver, operand,
        {}, kInvalidType, outer && res_.types.contains_island_buffer(type)};
    return type;
}

std::optional<SemTypeId> Checker::check_island_method(ExprId id, const CallExpr& call,
        const FieldExpr& field, SemTypeId receiver, SemTypeId expected) {
    const auto* island = res_.types.island(receiver);
    if (!island) return std::nullopt;
    const auto span = ast_.exprs.get(id.index).span;
    const auto root = island->type_arguments.front();
    const bool frozen = island->generic_name == "FrozenIsland";
    const auto error = res_.types.error_type();
    using Kind = IslandCall::Kind;
    if (field.field == "evacuate" && call.args.size() == 1 && !frozen)
        return check_evacuate(id, field.base, call.args.front(), expected);
    if (field.field == "create" && res_.types.contains_any_error(root))
        diag_.error("E0907", span, "AnyError cannot be stored in an arena allocation");
    if ((field.field == "root" || field.field == "set_root" || field.field == "import_frozen") &&
        (!mode_crossing(root) || res_.types.contains_island_buffer(root))) {
        diag_.error("E0905", span, "island-bound roots require lexical activation",
                    "use `with_mut` or `with_ref` to access the root");
        return error;
    }
    if (field.field == "with_mut" || field.field == "with_ref") {
        if (call.args.size() != 1) {
            diag_.error("E0202", span, "island activation takes one closure");
            return error;
        }
        if (field.field == "with_mut" && frozen) {
            diag_.error("E0908", span, "`with_mut` requires a mutable island");
            return error;
        }
        const auto kind = field.field == "with_mut" ? Kind::WithMut : frozen ? Kind::WithFrozen : Kind::WithRef;
        return check_activation(id, field.base, call.args.front(), root, kind, expected);
    }
    if (field.field == "destroy" || field.field == "collect" || field.field == "freeze") {
        if (check_pinned(field.base, span)) return error;
    }
    if (field.field == "freeze" && res_.types.contains_unsafe_cell(root)) {
        diag_.error("E0908", span, "cannot freeze an island containing an UnsafeCell");
        return error;
    }
    if (field.field != "import" && field.field != "adopt") return std::nullopt;
    if (field.field == "adopt" && legacy_island_snapshot_ && !activation_of(field.base)) return std::nullopt;
    if (call.args.size() != 1) {
        diag_.error("E0202", span, "island transfer takes one argument");
        return error;
    }
    const auto operand = call.args.front();
    const auto* unary = std::get_if<UnaryExpr>(&ast_.exprs.get(operand.index).kind);
    const bool importing = field.field == "import";
    const auto source_type = importing && unary && unary->op == TokenKind::Amp
        ? check_expr(unary->operand) : check_expr(operand);
    if (importing && unary && unary->op == TokenKind::Amp) record_expr_type(operand, source_type);
    const auto* source = res_.types.island(source_type);
    if (!source || (source->generic_name == "FrozenIsland") != importing ||
        !unary || unary->op != (importing ? TokenKind::Amp : TokenKind::KwMove)) {
        diag_.error(importing ? "E0908" : "E0713", span, importing
            ? "`import` requires a borrowed frozen island"
            : "`adopt` requires `move` of a distinct mutable island");
        return error;
    }
    const auto* destination = activation_of(field.base);
    if (frozen || !destination || destination != active_mut_island()) {
        diag_.error("E0908", span, "island transfer requires the active mutable destination",
                    "import or adopt inside the destination's `with_mut`");
        return error;
    }
    local_ref_scopes_[id.index] = destination->depth;
    res_.island_calls[current_mono_fn_][id.index] = {importing ? Kind::Import : Kind::Adopt, field.base, operand};
    return res_.types.make_heap_ref(source->type_arguments.front(), importing ? RefCap::Frozen : RefCap::Mut);
}

void Checker::check_modal_store(ExprId target, ExprId value, SemTypeId type, Span span) {
    if (activations_.empty()) return;
    const bool temp = res_.types.contains_temp_ref(type) || downgraded_places_.contains(value.index);
    const auto source = local_ref_scopes_[value.index];
    const auto destination = local_ref_scopes_[target.index];
    if (temp) {
        diag_.error("E0903", span, "cannot store a downgraded outer reference",
                    "the inner `with_mut` activation suspends the outer capability");
    } else if (destination && res_.types.contains_universal_ref(type)) {
        diag_.error("E0901", span, "read-only universal reference cannot be stored in a field");
    } else if (destination && source != destination && res_.types.contains_ref(type)) {
        diag_.error("E0908", span, "cross-island or parallel-pool reference write",
                    "import frozen references into the destination or adopt the source island");
    } else if (destination && source && source != destination && res_.types.contains_island_buffer(type)) {
        diag_.error("E0905", span, "island-bound buffer belongs to a different memory scope",
                    "evacuate the value into the destination");
    }
}
