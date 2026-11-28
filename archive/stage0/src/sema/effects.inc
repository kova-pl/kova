std::vector<size_t> Checker::effect_parameters(const FnDecl& fn, const std::vector<SemTypeId>* types) {
    if (!find_annotation(fn.annotations, "effects_of")) return {};
    if (const auto cached = declared_effect_parameters_.find(&fn); cached != declared_effect_parameters_.end())
        return cached->second;

    std::vector<size_t> forwarded;
    for (const auto& annotation : fn.annotations) {
        if (annotation.name != "effects_of") continue;
        const auto name = effects_of_parameter(ast_, annotation);
        const auto parameter = std::ranges::find(fn.params, name, &Param::name);
        bool callable = false;
        if (parameter != fn.params.end() && parameter->type.valid() && !parameter->is_mut) {
            const auto index = static_cast<size_t>(parameter - fn.params.begin());
            if (types) {
                callable = res_.types.function(types->at(index)) != nullptr;
            } else {
                const auto& declared = ast_.types.get(parameter->type.index).kind;
                callable = std::holds_alternative<FnType>(declared);
                if (const auto* alias = std::get_if<NamedType>(&declared); alias && alias->type_args.empty()) {
                    if (const auto resolved = resolve_alias(join_path(alias->path), annotation.span))
                        callable = res_.types.function(*resolved) != nullptr;
                }
            }
            if (callable && std::ranges::find(forwarded, index) == forwarded.end()) {
                forwarded.push_back(index);
                continue;
            }
        }
        diag_.error("E0914", annotation.span, "`@effects_of` requires a distinct immutable callable parameter");
    }
    declared_effect_parameters_.emplace(&fn, forwarded);
    return forwarded;
}

bool Checker::requires_effect(uint8_t unavailable) {
    if (inferred_effects_) *inferred_effects_ &= ~unavailable;
    return (current_effects_ & unavailable) != 0;
}

bool Checker::forwarded_effects(ExprId callable) const {
    const auto* binding = binding_of(callable);
    return binding && binding->effect_parameter;
}

uint8_t Checker::function_value_effects(const FnSymbol& function, uint8_t guarantees) const {
    // A thin function value cannot carry a dependent effect contract.
    for (const auto index : function.effect_parameters) {
        const auto* parameter = res_.types.function(function.param_types[index]);
        guarantees &= parameter ? parameter->effects : 0;
    }
    return guarantees;
}

SemTypeId Checker::check_lambda(ExprId id, const ClosureExpr& lambda, SemTypeId expected) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto* signature = res_.types.function(expected);
    const auto expected_params = signature ? signature->params : std::vector<SemTypeId>{};
    const auto expected_result = signature ? signature->ret : kInvalidType;
    if (signature && expected_params.size() != lambda.params.size())
        diag_.error("E0202", span, "wrong number of closure parameters");
    std::vector<SemTypeId> params;
    for (size_t i = 0; i < lambda.params.size(); ++i) {
        if (lambda.param_types[i].valid()) {
            params.push_back(resolve_type(lambda.param_types[i]));
        } else if (i < expected_params.size()) {
            params.push_back(expected_params[i]);
        } else {
            diag_.error("E0202", span, "cannot infer the type of closure parameter `" + lambda.params[i] + "`");
            params.push_back(res_.types.error_type());
        }
    }
    const auto result_type = lambda.ret.valid() ? resolve_type(lambda.ret) : expected_result;
    const auto saved_ret = std::exchange(current_fn_ret_, result_type);
    const auto saved_effects = std::exchange(current_effects_, lambda.effects);
    const auto saved_inference = std::exchange(inferred_effects_, NoAlloc | NoSuspend | Pure);
    const auto saved_cleanups = std::exchange(pending_cleanups_, 0);
    const auto saved_loops = std::exchange(loop_depth_, 0);
    const auto saved_guard = std::exchange(in_match_guard_, false);
    const auto saved_defer = std::exchange(in_defer_, false);
    const auto saved_unsafe = std::exchange(in_unsafe_, false);
    const auto saved_domain = std::exchange(domain_entry_, false);
    const auto saved_ambient = std::exchange(ambient_manager_scope_, 0);
    auto saved_activations = std::exchange(activations_, {});
    auto saved_memory = std::exchange(memory_scopes_, {});
    lambda_scopes_.push_back({res_.symbols.scope_depth()});
    res_.symbols.push_scope();
    for (size_t i = 0; i < lambda.params.size(); ++i) {
        if (lambda.params[i] != "_")
            res_.symbols.define_var({lambda.params[i], params[i], false, span});
    }

    const auto body = check_expr(lambda.body, result_type);
    check_ref_return(lambda.body, span);
    const auto result = current_fn_ret_ == kInvalidType ? body : current_fn_ret_;
    if ((body != res_.types.void_type() && !value_compatible(result, body, span)) ||
        (body == res_.types.void_type() && result != body && !lambda_scopes_.back().has_return)) {
        diag_.error("E0202", span, "closure body must produce `" + res_.types.to_string(result) + "`");
    }
    const auto guarantees = *inferred_effects_;
    res_.symbols.pop_scope();
    lambda_scopes_.pop_back();
    current_fn_ret_ = saved_ret;
    current_effects_ = saved_effects;
    inferred_effects_ = saved_inference;
    pending_cleanups_ = saved_cleanups;
    loop_depth_ = saved_loops;
    in_match_guard_ = saved_guard;
    in_defer_ = saved_defer;
    in_unsafe_ = saved_unsafe;
    domain_entry_ = saved_domain;
    ambient_manager_scope_ = saved_ambient;
    activations_ = std::move(saved_activations);
    memory_scopes_ = std::move(saved_memory);
    const auto type = res_.types.make_function(params, result, guarantees);
    res_.lambdas[current_mono_fn_][id.index] = {std::move(params), result};
    return type;
}
