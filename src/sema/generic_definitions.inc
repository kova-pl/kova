void Checker::check_generic_definitions(const FileAst& file) {
    const auto bounded = [](const std::vector<TypeParam>& parameters) {
        return std::ranges::any_of(parameters, [](const auto& param) { return !param.bounds.empty(); });
    };
    const auto has_body = [](const FnDecl& fn) { return fn.body.valid() && !fn.from_metadata; };
    const auto check_method = [&](const ImplDecl& impl, const FnDecl& method) {
        return has_body(method) && (bounded(impl.type_params) || bounded(method.type_params));
    };
    if (std::ranges::none_of(file.decls, [&](DeclId id) {
            const auto& kind = ast_.decls.get(id.index).kind;
            if (const auto* fn = std::get_if<FnDecl>(&kind)) return has_body(*fn) && bounded(fn->type_params);
            if (const auto* impl = std::get_if<ImplDecl>(&kind)) {
                return std::ranges::any_of(impl->methods, [&](DeclId method) {
                    return check_method(*impl, std::get<FnDecl>(ast_.decls.get(method.index).kind));
                });
            }
            return false;
        })) return;

    // Symbolic signatures and expression types must never enter executable IR
    // or package metadata. Reuse the normal body checker in an isolated copy.
    auto definition = *this;
    definition.checking_generic_definition_ = true;
    const auto define_parameters = [&](const std::vector<TypeParam>& parameters) {
        std::vector<SemTypeId> arguments;
        for (const auto& parameter : parameters) {
            const auto type = parameter.const_type.valid()
                ? definition.res_.types.make_constant(definition.const_parameter_type(parameter), 1)
                : definition.res_.types.add(SemType{TypeVariableSem{definition.res_.types.size()}});
            if (!parameter.const_type.valid()) definition.definition_bounds_[type];
            definition.active_type_subst_[parameter.name] = type;
            arguments.push_back(type);
        }
        for (size_t i = 0; i < parameters.size(); ++i) {
            const auto& parameter = parameters[i];
            for (auto bound : parameter.bounds) definition.define_generic_bound(arguments[i], bound, parameter.span);
            const auto associated = definition.definition_associated_.find(arguments[i]);
            if (associated != definition.definition_associated_.end()) {
                for (const auto& [name, type] : associated->second)
                    definition.active_type_subst_[parameter.name + "." + name] = type;
            }
        }
        return arguments;
    };
    const auto start_definition = [&](const std::string& package) {
        definition.current_pkg_ = package;
        definition.active_type_subst_.clear();
        definition.definition_bounds_.clear();
        definition.definition_associated_.clear();
    };

    for (const auto id : file.decls) {
        const auto& declaration = ast_.decls.get(id.index);
        if (const auto* fn = std::get_if<FnDecl>(&declaration.kind); fn && has_body(*fn) && bounded(fn->type_params)) {
            start_definition(declaration.package_name);
            const auto arguments = define_parameters(fn->type_params);
            const auto target = definition.instantiate_fn(fn, arguments, declaration.span);
            if (!target.empty()) definition.check_fn_body(*fn, kInvalidType, target);
        }
        const auto* impl = std::get_if<ImplDecl>(&declaration.kind);
        if (!impl) continue;
        for (const auto id : impl->methods) {
            const auto& method = std::get<FnDecl>(ast_.decls.get(id.index).kind);
            if (!check_method(*impl, method)) continue;
            start_definition(declaration.package_name);
            (void)define_parameters(impl->type_params);
            const auto receiver = definition.resolve_type(impl->target_type);
            if (definition.res_.types.is_error(receiver)) continue;
            definition.active_type_subst_["Self"] = receiver;
            for (const auto& associated : impl->associated_types) {
                const auto type = definition.resolve_type(associated.value);
                definition.active_type_subst_[associated.name] = type;
                definition.active_type_subst_["Self." + associated.name] = type;
            }
            (void)define_parameters(method.type_params);
            const auto name = "$definition." + definition.res_.types.mangle(receiver) + "." + method.name;
            FnSymbol signature;
            signature.name = name;
            signature.defining_pkg = declaration.package_name;
            signature.effects = effect_mask(method.annotations);
            for (const auto& param : method.params) {
                signature.param_names.push_back(param.name);
                signature.param_types.push_back(param.name == "self" && !param.type.valid()
                    ? receiver : definition.resolve_type(param.type));
            }
            signature.ret_type = definition.resolve_type(method.ret_type);
            signature.effect_parameters = definition.effect_parameters(method, &signature.param_types);
            definition.res_.symbols.define_fn(std::move(signature));
            definition.check_fn_body(method, receiver, name);
        }
    }
}

bool Checker::has_definition_bound(SemTypeId type, std::string_view trait) const {
    const auto found = definition_bounds_.find(type);
    return found != definition_bounds_.end() && std::ranges::any_of(found->second,
        [&](const auto& bound) { return bound.trait == trait; });
}

void Checker::define_generic_bound(SemTypeId type, TypeId bound, Span span) {
    const auto* name = std::get_if<NamedType>(&ast_.types.get(bound.index).kind);
    const auto identity = resolve_trait(bound);
    const auto spelling = name ? join_path(name->path) : std::string{};
    if (identity.empty()) {
        if (spelling == "ModeCrossing" || spelling == "Eq") {
            if (!has_definition_bound(type, spelling)) definition_bounds_[type].push_back({spelling, {}});
        } else {
            diag_.error("E0913", span, "unknown trait bound `" + spelling + "`");
        }
        return;
    }
    if (has_definition_bound(type, identity)) return;
    const auto& source = trait_sources_.at(identity);
    const auto* trait = source.declaration;
    if (!trait) return;
    const auto arguments = resolve_generic_arguments(trait->type_params, name->type_args);
    if (arguments.size() != trait->type_params.size()) {
        diag_.error("E0913", span, "invalid type arguments for trait bound `" + spelling + "`");
        return;
    }
    definition_bounds_[type].push_back({identity, arguments});
    const auto saved_subst = active_type_subst_;
    const auto saved_pkg = std::exchange(current_pkg_, source.owner);
    for (size_t i = 0; i < arguments.size(); ++i)
        active_type_subst_[trait->type_params[i].name] = arguments[i];
    active_type_subst_["Self"] = type;
    for (auto super : trait->supertraits) define_generic_bound(type, super, span);
    for (const auto& associated : trait->associated_types) {
        auto& bindings = definition_associated_[type];
        if (!bindings.contains(associated.name)) {
            const auto item = res_.types.add(SemType{TypeVariableSem{res_.types.size()}});
            bindings[associated.name] = item;
            definition_bounds_[item];
            if (associated.bound.valid()) define_generic_bound(item, associated.bound, associated.span);
        }
    }
    current_pkg_ = saved_pkg;
    active_type_subst_ = saved_subst;
}

SemTypeId Checker::check_bound_method(const CallExpr& call, const FieldExpr& field, SemTypeId receiver,
                                      bool static_call, Span span) {
    const DefinitionBound* selected = nullptr;
    const FnDecl* method = nullptr;
    for (const auto& bound : definition_bounds_.at(receiver)) {
        const auto source = trait_sources_.find(bound.trait);
        if (source == trait_sources_.end() || !source->second.declaration) continue;
        for (auto member : source->second.declaration->methods) {
            const auto& candidate = std::get<FnDecl>(ast_.decls.get(member.index).kind);
            const bool instance = !candidate.params.empty() && candidate.params.front().name == "self";
            if (candidate.name != field.field || static_call == instance) continue;
            if (selected) {
                diag_.error("E0913", span, "more than one declared trait bound provides `" + field.field + "`");
                return res_.types.error_type();
            }
            selected = &bound;
            method = &candidate;
        }
    }
    if (!selected) {
        diag_.error("E0913", span, "no declared trait bound provides `" + field.field + "`");
        for (const auto argument : call.args) (void)check_expr(argument);
        return res_.types.error_type();
    }
    const auto offset = static_cast<size_t>(!static_call);
    if (offset && method->params.front().is_mut && !dynamic_receiver_mutable(field.base))
        diag_.error("E0913", span, "method `" + field.field + "` needs a mutable receiver");
    check_call_effects(effect_mask(method->annotations), field.field, span);
    std::vector<SemTypeId> arguments;
    if (!field.type_args.empty()) {
        arguments = resolve_generic_arguments(method->type_params, field.type_args);
    } else if (!method->type_params.empty()) {
        std::vector<SemTypeId> actual;
        if (offset) actual.push_back(receiver);
        for (const auto arg : call.args) actual.push_back(check_expr(arg));
        arguments = deduce_generic_arguments(*method, actual, kInvalidType, span);
    }
    if (arguments.size() != method->type_params.size()) {
        diag_.error("E0913", span, "incorrect type argument count for bound method `" + field.field + "`");
        return res_.types.error_type();
    }

    const auto& source = trait_sources_.at(selected->trait);
    const auto saved = std::exchange(active_type_subst_, {});
    const auto saved_pkg = std::exchange(current_pkg_, source.owner);
    active_type_subst_["Self"] = receiver;
    for (size_t i = 0; i < selected->arguments.size(); ++i)
        active_type_subst_[source.declaration->type_params[i].name] = selected->arguments[i];
    if (const auto found = definition_associated_.find(receiver); found != definition_associated_.end()) {
        for (const auto& [name, type] : found->second) {
            active_type_subst_[name] = type;
            active_type_subst_["Self." + name] = type;
        }
    }
    for (size_t i = 0; i < arguments.size(); ++i)
        active_type_subst_[method->type_params[i].name] = arguments[i];

    std::vector<SemTypeId> params;
    for (size_t i = offset; i < method->params.size(); ++i)
        params.push_back(resolve_type(method->params[i].type));
    const auto result = resolve_type(method->ret_type);
    current_pkg_ = saved_pkg;
    active_type_subst_ = saved;
    std::vector<size_t> forwarded;
    for (const auto index : effect_parameters(*method))
        if (index >= offset) forwarded.push_back(index - offset);
    check_call_args(call, params, 0, field.field, span, forwarded);
    return result;
}
