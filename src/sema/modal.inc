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
        if (activation->kind == IslandCall::Kind::Isolate) return nullptr;
        if (activation->kind == IslandCall::Kind::WithMut) return &*activation;
    }
    return nullptr;
}

bool Checker::check_pinned(ExprId expression, Span span) {
    const auto* activation = activation_of(expression);
    if (!activation) return false;
    diag_.error("E0904", span, "operation is forbidden while the island is pinned",
                "`" + activation->handle + "` is borrowed by an enclosing activation");
    return true;
}

bool Checker::mode_crossing(SemTypeId type) const {
    const auto& types = res_.types;
    if (definition_bounds_.contains(type)) return has_definition_bound(type, "ModeCrossing");
    return !types.contains_ref(type) && !types.contains_slice(type) && !types.contains_view(type) &&
        !types.contains_opaque_storage(type) && !types.contains_arena_handle(type);
}

void Checker::check_activation_result(ExprId value, SemTypeId type, Span span) {
    check_viewpoint_value(value, type, span);
    const auto& scope = activations_.back();
    if (!mode_crossing(type) || (value.valid() && local_ref_scopes_[value.index] >= scope.depth))
        diag_.error(scope.kind == IslandCall::Kind::Isolate ? "E0911" : "E0905",
                    span, "value cannot cross the activation boundary",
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

void Checker::instantiate_evacuation_methods(SemTypeId type) {
    std::unordered_set<SemTypeId> visited;
    const auto visit = [&](auto&& self, SemTypeId nested) -> void {
        if (!res_.types.contains_island_buffer(nested) || !visited.insert(nested).second) return;
        const auto layout = res_.types.get(nested).kind;
        if (const auto* structure = std::get_if<StructTypeSem>(&layout)) {
            if (res_.types.heap_collection(nested)) {
                const auto insert = evacuation_insert_method(structure->generic_name);
                if (!insert.empty()) {
                    for (const auto method : {std::string_view("with_capacity"), std::string_view("iter_len"),
                                              std::string_view("iter_get"), insert})
                        (void)instantiate_generic_impl_method(nested, std::string(method));
                }
                for (const auto argument : structure->type_arguments) self(self, argument);
            }
            for (const auto& field : structure->fields) self(self, field.type);
        } else if (const auto* array = std::get_if<FixedArraySem>(&layout)) {
            self(self, array->element);
        } else if (const auto* option = std::get_if<OptionTypeSem>(&layout)) {
            self(self, option->inner);
        } else if (const auto* result = std::get_if<ResultTypeSem>(&layout)) {
            self(self, result->ok);
            self(self, result->err);
        } else if (const auto* enumeration = std::get_if<EnumTypeSem>(&layout)) {
            for (const auto& variant : enumeration->variants)
                for (const auto payload : variant.payload_types) self(self, payload);
        } else if (const auto* errors = std::get_if<ErrorUnionTypeSem>(&layout)) {
            for (const auto member : errors->members) self(self, member);
        }
    };
    visit(visit, type);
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
        if (requires_effect(NoAlloc)) diag_.error("E0219", span, "`evacuate` may allocate in the destination");
        if (outer) {
            res_.evacuation_scopes[current_mono_fn_].insert(memory->expression.index);
            local_ref_scopes_[id.index] = memory->destination_depth;
        } else {
            local_ref_scopes_[id.index] = ambient_manager_scope_;
        }
        instantiate_evacuation_methods(type);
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
    if (field.field == "destroy" || field.field == "collect" || field.field == "freeze" ||
        field.field == "pin_mut" || field.field == "unpin_mut") {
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

void Checker::check_modal_store(ExprId target, ExprId value, SemTypeId type, Span span, bool heap_storage) {
    if (activations_.empty() && (!heap_storage || memory_scopes_.empty())) return;
    const bool temp = res_.types.contains_temp_ref(type) || downgraded_places_.contains(value.index);
    const auto source = local_ref_scopes_[value.index];
    const auto destination = local_ref_scopes_[target.index];
    if ((destination || heap_storage) && source && source != destination && res_.types.contains_ref(type)) {
        diag_.error("E0908", span, "cross-island or parallel-pool reference write",
                    "import frozen references into the destination or adopt the source island");
    } else if (temp && (res_.types.contains_ref(type) || res_.types.contains_unsafe_cell(type))) {
        diag_.error("E0903", span, "cannot store a downgraded outer reference",
                    "the inner `with_mut` activation suspends the outer capability");
    } else if (destination && res_.types.contains_universal_ref(type)) {
        diag_.error("E0901", span, "read-only universal reference cannot be stored in a field");
    } else if (destination && source != destination && res_.types.contains_ref(type)) {
        diag_.error("E0908", span, "cross-island or parallel-pool reference write",
                    "import frozen references into the destination or adopt the source island");
    } else if ((destination || heap_storage) && source && source != destination && res_.types.contains_island_buffer(type)) {
        diag_.error("E0905", span, "island-bound buffer belongs to a different memory scope",
                    "evacuate the value into the destination");
    }
}

void Checker::register_trap_types() {
    // The bootstrap std.err may predate the v1 declarations. Use the same
    // nominal names so explicit signatures can refer to the v1 types.
    auto enumerate = [&](const std::string& name, std::initializer_list<const char*> variants) {
        const auto qualified = "std.err." + name;
        if (const auto type = res_.symbols.lookup_type(qualified)) return *type;
        EnumTypeSem enumeration;
        enumeration.name = name;
        enumeration.defining_pkg = "std.err";
        enumeration.explicit_repr = true;
        for (const auto* variant : variants) enumeration.variants.push_back({variant, {}});
        const auto type = res_.types.add(SemType{std::move(enumeration)});
        res_.symbols.define_type(qualified, type);
        if (!res_.symbols.lookup_type(name)) res_.symbols.define_type(name, type);
        return type;
    };
    const auto kind = enumerate("TrapKind", {"RuntimeTrap", "QuotaExceeded", "BoundsOutOfRange",
        "ArithmeticOverflow", "DivByZero", "PoisonedLock", "ReentrantIter", "IslandViolation", "ExplicitPanic"});
    (void)enumerate("TrapDecision", {"IsolateTask", "AbortProcess", "PoisonAndAbort"});

    if (const auto type = res_.symbols.lookup_type("std.err.TrapInfo")) {
        trap_info_ = *type;
        return;
    }
    StructTypeSem info;
    info.name = "TrapInfo";
    info.defining_pkg = "std.err";
    info.fields = {{"kind", kind}, {"pcs", res_.types.make_fixed_array(res_.types.usize_type(), 8)},
                   {"pc_count", res_.types.u32_type()}, {"holding_shared_lock", res_.types.bool_type()}};
    trap_info_ = res_.types.add(SemType{std::move(info)});
    res_.symbols.define_type("std.err.TrapInfo", trap_info_);
    if (!res_.symbols.lookup_type("TrapInfo")) res_.symbols.define_type("TrapInfo", trap_info_);
}

bool Checker::trap_info_compatible(SemTypeId type) const {
    if (type >= res_.types.size()) return false;
    const auto& types = res_.types;
    const auto* info = std::get_if<StructTypeSem>(&types.get(type).kind);
    if (!info || info->name != "TrapInfo") return false;
    return std::ranges::all_of(info->fields, [&](const auto& field) {
        if (field.name == "kind") {
            const auto* kind = std::get_if<EnumTypeSem>(&types.get(field.type).kind);
            return types.is_int(field.type) || (kind && std::ranges::all_of(kind->variants,
                [](const auto& variant) { return variant.payload_types.empty(); }));
        }
        if (field.name == "pc_count") return types.is_int(field.type);
        if (field.name == "holding_shared_lock") return field.type == types.bool_type();
        if (field.name == "message") return field.type == types.string_type();
        if (field.name == "pcs") {
            const auto* array = types.fixed_array(field.type);
            return array && array->length == 8 && array->element == types.usize_type();
        }
        return false;
    });
}

std::optional<Checker::FunctionReference> Checker::function_reference(ExprId callee) const {
    const auto& target = ast_.exprs.get(callee.index).kind;
    const std::vector<TypeId>* type_args = nullptr;
    if (const auto* suffix = std::get_if<IndexExpr>(&target); suffix && !suffix->type_args.empty()) {
        type_args = &suffix->type_args;
        callee = suffix->base;
    }
    std::vector<std::string> fields;
    while (const auto* field = std::get_if<FieldExpr>(&ast_.exprs.get(callee.index).kind)) {
        if (fields.empty() && !type_args) type_args = &field->type_args;
        else if (!field->type_args.empty()) return {};
        fields.push_back(field->field);
        callee = field->base;
    }
    const auto* root = std::get_if<IdentExpr>(&ast_.exprs.get(callee.index).kind);
    if (!root || root->path.empty() || lookup_variable(root->path.front())) return {};
    if ((!fields.empty() || !root->imported_path.empty()) &&
        (lookup_type(root->path.front()) || active_type_subst_.contains(root->path.front()))) return {};
    if (!fields.empty() && !root->type_args.empty()) return {};
    if (!type_args) type_args = &root->type_args;
    auto path = root->imported_path.empty() ? root->path : root->imported_path;
    if (!root->imported_path.empty()) path.insert(path.end(), root->path.begin() + 1, root->path.end());
    path.insert(path.end(), fields.rbegin(), fields.rend());
    auto name = std::move(path.back());
    path.pop_back();
    return FunctionReference{join_path(path), std::move(name), *type_args};
}

bool Checker::match_isolate(const FunctionReference& reference) const {
    if (reference.name != "isolate") return false;
    if (!reference.package.empty())
        return reference.package == "std.err" && qualified_functions_.contains("std.err.isolate");
    const auto* fn = res_.symbols.lookup_fn(reference.name);
    if (fn && fn->defining_pkg == current_pkg_) return fn->defining_pkg == "std.err";
    if (const auto generic = generic_fns_.find(reference.name); generic != generic_fns_.end())
        return fn_owners_.at(generic->second) == "std.err";
    if (fn) return fn->defining_pkg == "std.err";
    // The unqualified intrinsic is available without importing std.err.
    return true;
}

void Checker::record_isolate_capture(const VarSymbol& var, Span use) {
    for (auto& scope : isolate_captures_) {
        if (var.scope_depth == 0 || var.scope_depth > scope.depth || var.type == res_.types.void_type() ||
            std::ranges::any_of(scope.bindings, [&](const auto& binding) {
                return binding.name == var.name;
            })) continue;
        if (var.is_mut)
            diag_.error("E0911", use, "isolate cannot capture the outer mutable binding `" + var.name + "`");
        scope.bindings.push_back(var);
    }
}

SemTypeId Checker::check_isolate(ExprId id, const CallExpr& call,
                               const std::vector<TypeId>& type_args, SemTypeId expected) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto* closure = call.args.size() == 1
        ? std::get_if<ClosureExpr>(&ast_.exprs.get(call.args.front().index).kind) : nullptr;
    if (!closure || !closure->params.empty()) {
        diag_.error("E0911", span, "`isolate` requires an inline zero-parameter closure");
        return res_.types.error_type();
    }
    if (in_match_guard_) diag_.error("E0845", span, "match guard cannot establish a trap boundary");
    if (!trap_info_compatible(trap_info_)) {
        diag_.error("E0911", span, "std.err.TrapInfo has an incompatible trap payload");
        return res_.types.error_type();
    }
    const auto& trap_fields = std::get<StructTypeSem>(res_.types.get(trap_info_).kind).fields;
    if (std::ranges::find(trap_fields, "message", &StructFieldSem::name) != trap_fields.end()) {
        if (requires_effect(NoAlloc))
            diag_.error("E0219", span, "`isolate` with an owned trap message can allocate on recovery");
        local_ref_scopes_[id.index] = ambient_manager_scope_;
    }
    auto declared = closure->ret.valid() ? resolve_type(closure->ret) : kInvalidType;
    if (!type_args.empty()) {
        if (type_args.size() != 1) {
            diag_.error("E0202", span, "`isolate` expects a single result type argument");
            return res_.types.error_type();
        }
        const auto explicit_type = resolve_type(type_args.front());
        if (!mode_crossing(explicit_type)) {
            diag_.error("E0911", span, "`isolate` result type must satisfy ModeCrossing");
            return res_.types.error_type();
        }
        if (declared != kInvalidType && !value_compatible(explicit_type, declared, span))
            diag_.error("E0202", span, "closure return annotation does not match the explicit isolate result type");
        declared = explicit_type;
    }
    if (declared == kInvalidType && res_.types.is_result(expected))
        declared = std::get<ResultTypeSem>(res_.types.get(expected).kind).ok;
    const auto saved_ret = std::exchange(current_fn_ret_, declared);
    const auto saved_cleanups = std::exchange(pending_cleanups_, size_t{1});
    const auto saved_loops = std::exchange(loop_depth_, 0);
    const auto saved_defer = std::exchange(in_defer_, false);
    isolate_captures_.push_back({res_.symbols.scope_depth(), {}});
    res_.symbols.push_scope();
    activations_.push_back({IslandCall::Kind::Isolate, "", 0, res_.symbols.scope_depth()});

    const auto body_type = check_expr(closure->body, declared);
    const auto result = current_fn_ret_ == kInvalidType ? body_type : current_fn_ret_;
    check_activation_result(closure->body, body_type, span);
    if (!mode_crossing(result) && result != body_type) check_activation_result({}, result, span);
    if ((body_type != res_.types.void_type() && !value_compatible(result, body_type, span)) ||
        (body_type == res_.types.void_type() && result != body_type &&
         activations_.back().inferred_ret == kInvalidType))
        diag_.error("E0202", span, "isolate body must produce `" + res_.types.to_string(result) + "`");

    auto captures = std::move(isolate_captures_.back().bindings);
    isolate_captures_.pop_back();
    activations_.pop_back();
    res_.symbols.pop_scope();
    in_defer_ = saved_defer;
    loop_depth_ = saved_loops;
    pending_cleanups_ = saved_cleanups;
    current_fn_ret_ = saved_ret;
    res_.isolates[current_mono_fn_][id.index] = {closure->body, result, std::move(captures)};
    return res_.types.make_result(result, trap_info_);
}

WithSlot Checker::check_error_evidence(SemTypeId receiver, Span span) {
    WithSlot slot{WithSlot::Kind::Err, WithSlot::err_id};
    const auto check_method = [&](std::string_view method) -> const FnSymbol* {
        const auto target = res_.types.mangle(receiver) + "__" + std::string(method);
        if (const auto* inherent = res_.symbols.lookup_fn(target)) return inherent;
        const auto candidates = trait_method_targets_.find(res_.types.nominal_name(receiver) + "." + std::string(method));
        if (candidates == trait_method_targets_.end()) return nullptr;
        const auto prefix = res_.types.mangle(receiver) + "__";
        const auto suffix = "__" + std::string(method);
        for (const auto trait : {std::string_view("ErrorManagerV1"), std::string_view("ErrorManager")}) {
            for (const auto& candidate : candidates->second) {
                if (candidate.starts_with(prefix) && candidate.ends_with(suffix) &&
                    short_trait_name(std::string_view(candidate).substr(prefix.size(),
                        candidate.size() - prefix.size() - suffix.size())) == trait)
                    return res_.symbols.lookup_fn(candidate);
            }
        }
        return nullptr;
    };
    const auto matches = [&](const FnSymbol* method, size_t arity, std::string_view result) {
        if (!method || method->param_types.size() != arity || method->param_names.front() != "self" ||
            method->param_types.front() != receiver || method->param_moves.front() ||
            res_.trait_mut_receivers.contains(method->name)) return false;
        const auto* enumeration = std::get_if<EnumTypeSem>(&res_.types.get(method->ret_type).kind);
        return enumeration && enumeration->name == result && std::ranges::all_of(enumeration->variants,
            [](const auto& variant) { return variant.payload_types.empty(); });
    };
    if (res_.types.is_error(receiver)) return slot;
    const auto* legacy = check_method("on_trap");
    const bool has_legacy = matches(legacy, 2, "TrapAction") && legacy->param_types[1] == res_.types.string_type();
    if (const auto* decide = check_method("decide")) {
        if (!matches(decide, 3, "TrapDecision") || !(decide->effects & NoSuspend) ||
            !trap_info_compatible(decide->param_types[1]) || decide->param_types[2] != res_.types.bool_type()) {
            diag_.error("E0912", span, "ErrorManager.decide must be `@no_suspend fn(self, TrapInfo, bool) -> TrapDecision`");
        } else {
            slot.decision = decide->name;
            // The std managers keep trap counters and messages in their legacy hook.
            if (has_legacy && (res_.symbols.lookup_type("std.err.ServiceErrMgr") == receiver ||
                               res_.symbols.lookup_type("std.err.StrictErrMgr") == receiver))
                slot.trap_observer = legacy->name;
        }
    } else if (has_legacy) {
        slot.decision = legacy->name;
        slot.legacy_decision = true;
    } else {
        diag_.error("E0202", span, "`with (err: ...)` requires an ErrorManager");
    }
    return slot;
}
