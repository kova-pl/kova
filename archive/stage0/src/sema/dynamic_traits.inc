bool Checker::implements_bound(SemTypeId type, const std::string& trait) const {
    if (trait.empty()) return false;
    if (has_definition_bound(type, trait)) return true;
    const auto nominal = res_.types.nominal_name(type);
    if (const auto found = trait_impls_.find(trait);
        found != trait_impls_.end() && found->second.contains(res_.types.mangle(type))) return true;
    return std::ranges::any_of(external_impls_, [&](const auto& head) {
        return head.trait == trait && impl_heads_overlap(head.receiver, nominal);
    });
}

SemTypeId Checker::resolve_dynamic_type(const DynType& syntax, Span span) {
    const auto name = resolve_trait(syntax.trait_type);
    if (name.empty()) {
        diag_.error("E0883", span, "cannot resolve trait in dyn type");
        return res_.types.error_type();
    }
    const auto& source = trait_sources_.at(name);
    const auto& declaration = *source.declaration;
    const auto& named = std::get<NamedType>(ast_.types.get(syntax.trait_type.index).kind);

    std::vector<SemTypeId> arguments;
    std::vector<std::pair<std::string, SemTypeId>> associated;
    bool valid = true;
    for (const auto id : named.type_args) {
        const auto& node = ast_.types.get(id.index);
        if (const auto* binding = std::get_if<AssociatedArgumentType>(&node.kind)) {
            const auto bound = resolve_type(binding->value);
            if (std::ranges::find(declaration.associated_types, binding->name, &AssociatedType::name) ==
                    declaration.associated_types.end() ||
                std::ranges::find(associated, binding->name, &std::pair<std::string, SemTypeId>::first) !=
                    associated.end() ||
                res_.types.is_error(bound) || res_.types.is_unknown(bound) ||
                res_.types.is_symbolic(bound) || bound == res_.types.void_type()) {
                diag_.error("E0883", node.span, "cannot normalize associated binding " + binding->name);
                valid = false;
            }
            associated.emplace_back(binding->name, bound);
        } else {
            arguments.push_back(resolve_type(id));
        }
    }
    if (arguments.size() != declaration.type_params.size() ||
        std::ranges::any_of(arguments, [&](auto type) {
            return res_.types.is_symbolic(type) || res_.types.is_unknown(type) || res_.types.is_error(type);
        })) {
        diag_.error("E0881", span, "dynamic trait requires concrete generic arguments");
        valid = false;
    }
    if (!valid) return res_.types.error_type();

    const auto type = res_.types.make_dyn_trait(name, syntax.is_own, arguments, associated);
    if (res_.dynamic_methods.contains(type)) return type;
    if (invalid_dynamic_types_.contains(type)) return res_.types.error_type();
    if (!resolving_dynamic_types_.insert(type).second) return type;
    const auto saved_pkg = std::exchange(current_pkg_, source.owner);
    auto saved_subst = std::exchange(active_type_subst_, {});
    for (size_t i = 0; i < arguments.size(); ++i)
        active_type_subst_[declaration.type_params[i].name] = arguments[i];
    for (const auto& [member, binding] : associated) {
        active_type_subst_[member] = binding;
        active_type_subst_["Self." + member] = binding;
    }
    const auto verify_type = [&](auto&& verify_type, TypeId id, Span method) -> void {
        if (!id.valid()) return;
        std::visit([&](const auto& part) {
            using T = std::decay_t<decltype(part)>;
            const auto verify = [&](TypeId child) { verify_type(verify_type, child, method); };
            if constexpr (std::is_same_v<T, NamedType>) {
                const auto full = join_path(part.path);
                if (full == "Self") {
                    diag_.error("E0884", method, "bare Self is not allowed in a dynamic method signature");
                    valid = false;
                } else if (!active_type_subst_.contains(full) &&
                           (full.starts_with("Self.") || std::ranges::find(declaration.associated_types,
                               full, &AssociatedType::name) != declaration.associated_types.end())) {
                    const auto member = full.starts_with("Self.") ? full.substr(5) : full;
                    if (std::ranges::find(declaration.associated_types, member, &AssociatedType::name) ==
                        declaration.associated_types.end()) {
                        diag_.error("E0883", method, "cannot normalize projection " + full);
                    } else {
                        diag_.error("E0882", method, "missing concrete associated binding for " + member);
                    }
                    valid = false;
                }
                for (const auto arg : part.type_args) verify(arg);
            } else if constexpr (std::is_same_v<T, RefType>) {
                verify(part.inner);
            } else if constexpr (std::is_same_v<T, DynType>) {
                verify(part.trait_type);
            } else if constexpr (std::is_same_v<T, FixedArrayType>) {
                verify(part.element);
            } else if constexpr (std::is_same_v<T, SliceType>) {
                verify(part.elem);
            } else if constexpr (std::is_same_v<T, AssociatedArgumentType>) {
                verify(part.value);
            } else if constexpr (std::is_same_v<T, FnType>) {
                for (const auto param : part.params) verify(param);
                verify(part.ret);
            } else if constexpr (std::is_same_v<T, UnionType>) {
                for (const auto member : part.members) verify(member);
            }
        }, ast_.types.get(id.index).kind);
    };

    std::vector<TraitMethodSig> methods;
    for (const auto id : declaration.methods) {
        const auto& node = ast_.decls.get(id.index);
        const auto& method = std::get<FnDecl>(node.kind);
        if (method.params.empty() || method.params.front().name != "self" ||
            method.params.front().is_move || method.params.front().is_own ||
            method.params.front().type.valid() || !method.type_params.empty()) {
            diag_.error("E0884", node.span, "method " + method.name + " has no fixed object-safe signature");
            valid = false;
            continue;
        }
        const auto errors = diag_.error_count();
        verify_type(verify_type, method.ret_type, node.span);
        for (const auto& param : method.params | std::views::drop(1)) verify_type(verify_type, param.type, node.span);
        if (diag_.error_count() != errors) continue;
        TraitMethodSig signature{method.name, {}, resolve_type(method.ret_type), effect_mask(method.annotations),
            method.params.front().is_mut};
        for (const auto index : effect_parameters(method))
            if (index != 0) signature.effect_parameters.push_back(index - 1);
        for (const auto& param : method.params | std::views::drop(1))
            signature.param_types.push_back(resolve_type(param.type));
        if (diag_.error_count() != errors) {
            diag_.error("E0883", node.span, "cannot normalize dynamic method " + method.name);
            valid = false;
        } else {
            methods.push_back(std::move(signature));
        }
    }
    if (methods.empty() && valid) {
        diag_.error("E0885", span, "dynamic trait requires at least one callable method");
        valid = false;
    }
    active_type_subst_ = std::move(saved_subst);
    current_pkg_ = saved_pkg;
    resolving_dynamic_types_.erase(type);
    if (!valid) {
        invalid_dynamic_types_.insert(type);
        return res_.types.error_type();
    }
    res_.dynamic_methods.emplace(type, std::move(methods));
    return type;
}

bool Checker::check_dynamic_coercion(SemTypeId destination, SemTypeId operand, Span span) {
    const auto dynamic = std::get<DynTraitSem>(res_.types.get(destination).kind);
    auto concrete = operand;
    if (res_.types.is_heap_ref(concrete)) concrete = std::get<HeapRefSem>(res_.types.get(concrete).kind).inner;
    if (checking_generic_definition_ && res_.types.is_symbolic(concrete))
        specialize_trait_impls(concrete);
    const auto nominal = res_.types.nominal_name(concrete);
    const auto& trait = *trait_sources_.at(dynamic.trait_name).declaration;

    const auto saved_pkg = std::exchange(current_pkg_, trait_sources_.at(dynamic.trait_name).owner);
    std::unordered_set<std::string> visited;
    const auto check_supers = [&](auto&& check_supers, const TraitDecl& parent) -> bool {
        const auto package_before = current_pkg_;
        for (const auto bound : parent.supertraits) {
            const auto required = resolve_trait(bound);
            if (!implements_bound(concrete, required)) return false;
            if (visited.insert(required).second) {
                const auto& super = trait_sources_.at(required);
                current_pkg_ = super.owner;
                const auto valid = check_supers(check_supers, *super.declaration);
                current_pkg_ = package_before;
                if (!valid) return false;
            }
        }
        return true;
    };
    bool bounds = check_supers(check_supers, trait);
    for (size_t i = 0; i < trait.type_params.size(); ++i) {
        for (const auto bound : trait.type_params[i].bounds)
            bounds &= implements_bound(dynamic.arguments[i], resolve_trait(bound));
    }
    for (const auto& [name, binding] : dynamic.associated) {
        const auto found = std::ranges::find(trait.associated_types, name, &AssociatedType::name);
        if (found != trait.associated_types.end() && found->bound.valid())
            bounds &= implements_bound(binding, resolve_trait(found->bound));
    }
    current_pkg_ = saved_pkg;
    if (!bounds) {
        diag_.error("E0881", span, "dynamic trait coercion does not satisfy a supertrait or generic bound");
        return true;
    }

    std::vector<const ConcreteImpl*> candidates;
    const auto add_candidate = [&](const ConcreteImpl& impl) {
        if (impl.trait == dynamic.trait_name && impl.receiver == concrete) candidates.push_back(&impl);
    };
    for (const auto& impl : concrete_impls_) add_candidate(impl);
    for (const auto& impl : specialized_trait_impls_) add_candidate(impl);
    if (candidates.empty() && std::ranges::any_of(generic_trait_impls_, [&](const auto& impl) {
        std::unordered_map<SemTypeId, SemTypeId> bindings;
        return impl.trait == dynamic.trait_name && match_impl_receiver(impl.receiver, concrete, bindings);
    })) {
        diag_.error("E0881", span, "dynamic trait coercion does not satisfy a generic implementation bound");
        return true;
    }
    if (candidates.size() != 1 || !candidates.front()->compliant ||
        std::ranges::any_of(ambiguous_impls_, [&](const auto& head) {
            return head.trait == dynamic.trait_name && impl_heads_overlap(head.receiver, nominal);
        })) {
        diag_.error("E0880", span, "dynamic coercion requires a unique compliant implementation of " + dynamic.trait_name);
        return true;
    }
    const auto& impl = *candidates.front();
    if (impl.trait_arguments != dynamic.arguments) {
        diag_.error("E0881", span, "implementation does not match the required trait arguments");
        return true;
    }
    for (const auto& [name, binding] : dynamic.associated) {
        if (const auto found = impl.associated_types.find(name); found == impl.associated_types.end() || found->second != binding) {
            diag_.error("E0883", span, "associated binding " + name + " does not match the implementation");
            return true;
        }
    }
    const auto dispatch = res_.types.dyn_dispatch_key(destination);
    const auto concrete_name = res_.types.mangle(concrete);
    if (std::ranges::any_of(res_.vtables, [&](const auto& vtable) {
        return vtable.trait_name == dispatch && vtable.concrete_struct == concrete_name;
    })) return true;
    VtableInfo table{dispatch, concrete_name, {}};
    for (const auto& required : res_.dynamic_methods.at(destination)) {
        const auto* method = res_.symbols.lookup_fn(impl.method_targets.at(required.name));
        if (method->ret_type != required.ret_type || method->param_types.size() != required.param_types.size() + 1 ||
            !std::ranges::equal(required.param_types, method->param_types | std::views::drop(1)) ||
            (method->effects & required.effects) != required.effects) {
            diag_.error("E0880", span, "implementation method has an incompatible erased signature");
            return true;
        }
        table.method_fns.push_back(method->name);
    }
    res_.vtables.push_back(std::move(table));
    return true;
}

void Checker::validate_imported_dynamic_contracts(const FileAst& file) {
    for (const auto& contract : file.imported_dyn_contracts) {
        const auto package = std::exchange(current_pkg_, contract.package);
        const auto type = resolve_type(contract.type);
        const auto actual = res_.dynamic_methods.find(type);
        bool compatible = actual != res_.dynamic_methods.end() && actual->second.size() == contract.slots.size();
        if (compatible) {
            const auto methods = actual->second;
            for (size_t i = 0; compatible && i < methods.size(); ++i) {
                const auto& expected = std::get<FnDecl>(ast_.decls.get(contract.slots[i].index).kind);
                const auto& method = methods[i];
                compatible = !expected.params.empty() && expected.params.size() == method.param_types.size() + 1 &&
                    expected.name == method.name && expected.params.front().is_mut == method.mut_receiver &&
                    !expected.params.front().is_move && effect_mask(expected.annotations) == method.effects &&
                    resolve_type(expected.ret_type) == method.ret_type;
                for (size_t arg = 0; compatible && arg < method.param_types.size(); ++arg)
                    compatible = resolve_type(expected.params[arg + 1].type) == method.param_types[arg];
            }
        }
        if (!compatible) diag_.error("E0891", {}, "imported dynamic slot signature or effects differ from the trait declaration");
        current_pkg_ = package;
    }
}

bool Checker::dynamic_receiver_mutable(ExprId id) const {
    if (const auto access = reference_access(id)) return *access == RefCap::Mut;
    const auto& kind = ast_.exprs.get(id.index).kind;
    if (const auto* ident = std::get_if<IdentExpr>(&kind)) {
        const auto* variable = res_.symbols.lookup_var(ident->path.front());
        return variable && variable->is_mut;
    }
    if (const auto* field = std::get_if<FieldExpr>(&kind))
        return !res_.types.is_heap_ref(res_.type_of(field->base, current_mono_fn_)) &&
            dynamic_receiver_mutable(field->base);
    if (const auto* index = std::get_if<IndexExpr>(&kind)) {
        const auto type = res_.type_of(index->base, current_mono_fn_);
        if (const auto* slice = res_.types.slice(type)) return slice->is_mut;
        return dynamic_receiver_mutable(index->base);
    }
    if (const auto* unary = std::get_if<UnaryExpr>(&kind); unary && unary->op == TokenKind::Star) {
        const auto* pointer = res_.types.raw_pointer(res_.type_of(unary->operand, current_mono_fn_));
        return pointer && pointer->is_mut;
    }
    return false;
}
