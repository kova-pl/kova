SemTypeId Checker::const_parameter_type(const TypeParam& param) {
    const auto type = resolve_type(param.const_type);
    if (type == res_.types.bool_type() || type == res_.types.char_type() ||
        (res_.types.is_int(type) && res_.types.int_bit_width(type) <= 64)) return type;
    diag_.error("E0870", param.span, "const generic scalar must be an integer up to 64 bits, bool or char");
    return res_.types.error_type();
}

void Checker::validate_generic_array_types(const DeclNode& declaration) {
    std::visit([&](const auto& decl) {
        if constexpr (requires { decl.type_params; }) {
            if (decl.type_params.empty()) return;
            std::unordered_map<std::string, SemTypeId> scalars;
            for (const auto& param : decl.type_params) {
                if (param.const_type.valid()) scalars.emplace(param.name, const_parameter_type(param));
            }
            const auto inspect = [&](auto&& inspect, TypeId id) -> void {
                if (!id.valid()) return;
                const auto& node = ast_.types.get(id.index);
                const auto nested = [&](TypeId type) { inspect(inspect, type); };
                std::visit([&](const auto& type) {
                    using T = std::decay_t<decltype(type)>;
                    if constexpr (std::is_same_v<T, FixedArrayType>) {
                        const auto& length = ast_.exprs.get(type.length.index);
                        const auto* name = std::get_if<IdentExpr>(&length.kind);
                        const auto param = name ? scalars.find(join_path(name->path)) : scalars.end();
                        if (param == scalars.end()) {
                            (void)resolve_scalar(type.length, res_.types.usize_type(), true);
                        } else if (!res_.types.is_error(param->second) && !res_.types.is_int(param->second)) {
                            diag_.error("E0872", length.span, "array length requires an integer const parameter");
                        }
                    }
                    if constexpr (requires { type.element; }) nested(type.element);
                    if constexpr (requires { type.elem; }) nested(type.elem);
                    if constexpr (requires { type.inner; }) nested(type.inner);
                    if constexpr (requires { type.trait_type; }) nested(type.trait_type);
                    if constexpr (requires { type.ret; }) nested(type.ret);
                    if constexpr (requires { type.params; }) for (auto param : type.params) nested(param);
                    if constexpr (requires { type.members; }) for (auto member : type.members) nested(member);
                    if constexpr (requires { type.type_args; }) for (auto arg : type.type_args) nested(arg);
                }, node.kind);
            };
            const auto inspect_type = [&](TypeId id) { inspect(inspect, id); };
            if constexpr (requires { decl.fields; }) for (const auto& field : decl.fields) inspect_type(field.type);
            if constexpr (requires { decl.params; }) for (const auto& param : decl.params) inspect_type(param.type);
            if constexpr (requires { decl.ret_type; }) inspect_type(decl.ret_type);
            if constexpr (requires { decl.target; }) inspect_type(decl.target);
            if constexpr (requires { decl.variants; }) {
                for (const auto& variant : decl.variants) {
                    for (auto field : variant.tuple_fields) inspect_type(field);
                    for (const auto& field : variant.struct_fields) inspect_type(field.type);
                }
            }
        }
    }, declaration.kind);
}

SemTypeId Checker::canonical_scalar(SemTypeId type, uint64_t magnitude, bool negative, Span span) {
    const auto width = res_.types.int_bit_width(type);
    const bool signed_type = res_.types.is_signed_int(type);
    if (!width || width > 64) return res_.types.error_type();
    const uint64_t maximum = signed_type ? (uint64_t{1} << (width - 1)) - !negative
        : width == 64 ? UINT64_MAX : (uint64_t{1} << width) - 1;
    if ((negative && !signed_type) || magnitude > maximum) {
        diag_.error("E0873", span, "const scalar is out of range for " + res_.types.to_string(type));
        return res_.types.error_type();
    }
    return res_.types.make_constant(type, negative ? uint64_t{0} - magnitude : magnitude);
}

SemTypeId Checker::scalar_name(std::string_view name, SemTypeId expected, Span span, bool array_length) {
    auto value = res_.types.error_type();
    if (const auto found = active_type_subst_.find(std::string(name)); found != active_type_subst_.end()) {
        value = found->second;
    } else if (!res_.symbols.lookup_var(name)) {
        auto source = scalar_sources_.find(canonical_name(name));
        if (source == scalar_sources_.end()) source = scalar_sources_.find(std::string(name));
        if (source != scalar_sources_.end() && active_scalars_.insert(source->first).second) {
            const auto key = source->first;
            const auto declaration = source->second;
            const auto package = std::exchange(current_pkg_, declaration.package);
            auto substitutions = std::exchange(active_type_subst_, {});
            const auto type = declaration.type.valid() ? resolve_type(declaration.type) : res_.types.i64_type();
            value = resolve_scalar(declaration.expression, type);
            current_pkg_ = package;
            active_type_subst_ = std::move(substitutions);
            active_scalars_.erase(key);
        }
    }
    const auto* scalar = res_.types.constant(value);
    if (!scalar || (array_length ? !res_.types.is_int(scalar->declared_type) : scalar->declared_type != expected)) {
        diag_.error("E0872", span, "expected a const scalar of the declared type");
        return res_.types.error_type();
    }
    return value;
}

SemTypeId Checker::resolve_scalar(ExprId expression, SemTypeId expected, bool array_length) {
    const auto& node = ast_.exprs.get(expression.index);
    if (const auto* name = std::get_if<IdentExpr>(&node.kind); name && name->type_args.empty())
        return scalar_name(join_path(name->path), expected, node.span, array_length);
    if (const auto* folded = std::get_if<ConstantExpr>(&node.kind)) {
        if (const auto* integer = std::get_if<int64_t>(&folded->value); integer && res_.types.is_int(expected)) {
            const auto bits = std::bit_cast<uint64_t>(*integer);
            const bool negative = *integer < 0 && res_.types.is_signed_int(expected);
            return canonical_scalar(expected, negative ? uint64_t{0} - bits : bits, negative, node.span);
        }
        if (const auto* boolean = std::get_if<bool>(&folded->value); boolean && expected == res_.types.bool_type())
            return res_.types.make_constant(expected, *boolean);
        diag_.error("E0872", node.span, "const scalar initializer has the wrong type");
        return res_.types.error_type();
    }

    const IntExpr* integer = std::get_if<IntExpr>(&node.kind);
    const auto* unary = std::get_if<UnaryExpr>(&node.kind);
    const bool negative = unary && unary->op == TokenKind::Minus &&
        (integer = std::get_if<IntExpr>(&ast_.exprs.get(unary->operand.index).kind));
    if (integer && res_.types.is_int(expected)) {
        const auto parsed = parse_integer_magnitude(integer->text);
        if (parsed.error == std::errc{})
            return canonical_scalar(expected, parsed.magnitude, negative, node.span);
        diag_.error("E0873", node.span, "const scalar literal is out of range");
        return res_.types.error_type();
    }
    if (const auto* boolean = std::get_if<BoolExpr>(&node.kind); boolean && expected == res_.types.bool_type())
        return res_.types.make_constant(expected, boolean->value);
    if (const auto* character = std::get_if<CharExpr>(&node.kind); character && expected == res_.types.char_type()) {
        if (const auto decoded = decode_character_literal(character->text))
            return res_.types.make_constant(expected, *decoded);
        diag_.error("E0873", node.span, "invalid char const scalar");
        return res_.types.error_type();
    }
    const bool literal = integer || std::holds_alternative<BoolExpr>(node.kind) ||
        std::holds_alternative<CharExpr>(node.kind) || std::holds_alternative<StringExpr>(node.kind) ||
        std::holds_alternative<FloatExpr>(node.kind);
    diag_.error(literal ? "E0872" : "E0871", node.span,
        literal ? "const scalar literal has the wrong type" : "const argument must be a scalar literal or a const name");
    return res_.types.error_type();
}

SemTypeId Checker::resolve_const_argument(TypeId argument, SemTypeId expected) {
    if (res_.types.is_error(expected)) return expected;
    const auto& node = ast_.types.get(argument.index);
    if (const auto* value = std::get_if<ConstArgumentType>(&node.kind))
        return resolve_scalar(value->value, expected);
    if (const auto* name = std::get_if<NamedType>(&node.kind); name && name->type_args.empty())
        return scalar_name(join_path(name->path), expected, node.span);
    diag_.error("E0872", node.span, "const generic argument must be a scalar value");
    return res_.types.error_type();
}

std::vector<SemTypeId> Checker::resolve_generic_arguments(const std::vector<TypeParam>& params,
                                                         const std::vector<TypeId>& args) {
    std::vector<SemTypeId> result;
    for (size_t i = 0; i < args.size(); ++i) {
        result.push_back(i < params.size() && params[i].const_type.valid()
            ? resolve_const_argument(args[i], const_parameter_type(params[i])) : resolve_type(args[i]));
    }
    return result;
}

bool Checker::concrete_generic_argument(SemTypeId id) const {
    if (id >= res_.types.size() || res_.types.is_unknown(id) || res_.types.is_error(id)) return false;
    const auto concrete = [&](auto type) { return concrete_generic_argument(type); };
    return std::visit([&](const auto& type) {
        using T = std::decay_t<decltype(type)>;
        if constexpr (std::is_same_v<T, TypeVariableSem>) return false;
        else if constexpr (requires { type.type_arguments; }) return std::ranges::all_of(type.type_arguments, concrete);
        else if constexpr (requires { type.inner; }) return concrete(type.inner);
        else if constexpr (requires { type.element; }) return concrete(type.element);
        else if constexpr (requires { type.pointee; }) return concrete(type.pointee);
        else if constexpr (std::is_same_v<T, KeyTypeSem>) return concrete(type.payload);
        else if constexpr (std::is_same_v<T, ResultTypeSem>) return concrete(type.ok) && concrete(type.err);
        else if constexpr (std::is_same_v<T, FnTypeSem>)
            return concrete(type.ret) && std::ranges::all_of(type.params, concrete);
        return true;
    }, res_.types.get(id).kind);
}

std::vector<SemTypeId> Checker::deduce_generic_arguments(const FnDecl& fn, const std::vector<SemTypeId>& actual,
                                                         SemTypeId expected, Span span) {
    std::vector<SemTypeId> result(fn.type_params.size(), kInvalidType);
    const auto parameter = [&](std::string_view name, bool scalar) {
        for (size_t i = 0; i < fn.type_params.size(); ++i) {
            if (fn.type_params[i].name == name && fn.type_params[i].const_type.valid() == scalar) return i;
        }
        return fn.type_params.size();
    };
    const auto bind = [&](size_t index, SemTypeId type) {
        if (index == result.size() ||
            (!concrete_generic_argument(type) && !(checking_generic_definition_ && res_.types.is_symbolic(type)))) return;
        if (result[index] == kInvalidType) result[index] = type;
        else if (result[index] != type && fn.type_params[index].const_type.valid()) {
            diag_.error("E0874", span, "conflicting deduction for const parameter " + fn.type_params[index].name);
            result[index] = res_.types.error_type();
        }
    };
    const auto match = [&](auto&& match, TypeId pattern, SemTypeId actual_type) -> void {
        if (!pattern.valid() || actual_type >= res_.types.size()) return;
        const auto& node = ast_.types.get(pattern.index).kind;
        if (const auto* sized = std::get_if<FixedArrayType>(&node)) {
            const auto* array_type = res_.types.fixed_array(actual_type);
            if (!array_type) return;
            const auto [element, length] = *array_type;
            if (const auto* name = std::get_if<IdentExpr>(&ast_.exprs.get(sized->length.index).kind);
                name && name->path.size() == 1) {
                const auto i = parameter(name->path.front(), true);
                if (i < result.size()) bind(i, canonical_scalar(const_parameter_type(fn.type_params[i]), length, false, span));
            }
            match(match, sized->element, element);
        } else if (const auto* named = std::get_if<NamedType>(&node)) {
            if (named->path.size() != 1) return;
            if (named->type_args.empty()) {
                const bool scalar = res_.types.constant(actual_type) != nullptr;
                bind(parameter(named->path.front(), scalar), actual_type);
                return;
            }
            const auto nested = [&](const std::string& generic, const std::vector<SemTypeId>& args) {
                if (generic != named->path.front() || args.size() != named->type_args.size()) return;
                for (size_t i = 0; i < args.size(); ++i) match(match, named->type_args[i], args[i]);
            };
            const auto actual_kind = res_.types.get(actual_type).kind;
            if (const auto* record = std::get_if<StructTypeSem>(&actual_kind))
                nested(record->generic_name, record->type_arguments);
            else if (const auto* enumeration = std::get_if<EnumTypeSem>(&actual_kind))
                nested(enumeration->generic_name, enumeration->type_arguments);
            else if (const auto* option = std::get_if<OptionTypeSem>(&actual_kind)) nested("Option", {option->inner});
            else if (const auto* value = std::get_if<ResultTypeSem>(&actual_kind)) nested("Result", {value->ok, value->err});
            else if (const auto* pointer = std::get_if<RawPointerSem>(&actual_kind))
                nested(std::string(pointer->is_mut ? mut_raw_pointer_name : raw_pointer_name), {pointer->pointee});
        } else if (const auto* slice = std::get_if<SliceType>(&node)) {
            if (const auto* actual_slice = res_.types.slice(actual_type)) match(match, slice->elem, actual_slice->element);
        } else if (const auto* function = std::get_if<FnType>(&node)) {
            const auto* signature = res_.types.function(actual_type);
            if (!signature || signature->params.size() != function->params.size()) return;
            for (size_t i = 0; i < function->params.size(); ++i)
                match(match, function->params[i], signature->params[i]);
            match(match, function->ret, signature->ret);
        } else if (const auto* ref = std::get_if<RefType>(&node)) {
            if (const auto* actual_ref = std::get_if<HeapRefSem>(&res_.types.get(actual_type).kind))
                match(match, ref->inner, actual_ref->inner);
        }
    };
    for (size_t i = 0; i < std::min(fn.params.size(), actual.size()); ++i)
        match(match, fn.params[i].type, actual[i]);
    match(match, fn.ret_type, expected);
    for (size_t i = 0; i < result.size(); ++i) {
        if (result[i] != kInvalidType) continue;
        if (fn.type_params[i].const_type.valid()) {
            diag_.error("E0872", span, "cannot deduce const argument " + fn.type_params[i].name);
        } else {
            diag_.error("E0202", span, "cannot infer generic type parameter `" + fn.type_params[i].name + "`",
                        "supply an explicit type argument");
        }
        result[i] = res_.types.error_type();
    }
    return result;
}

const IdentExpr* Checker::generic_bracket_base(const IndexExpr& suffix, Span span) {
    if (suffix.type_args.empty()) return nullptr;
    const auto* name = std::get_if<IdentExpr>(&ast_.exprs.get(suffix.base.index).kind);
    if (!name || name->path.size() != 1) return nullptr;
    const auto& base = name->path.front();
    const auto* value = res_.symbols.lookup_var(base);
    if (!value) return name;
    const auto function = generic_fns_.find(base);
    if (function == generic_fns_.end() || function->second->type_params.size() != suffix.type_args.size() ||
        !(res_.types.slice(value->type) || res_.types.fixed_array(value->type) ||
          value->type == res_.types.string_type())) return nullptr;

    const auto& operand = ast_.exprs.get(suffix.index.index).kind;
    const auto* ident = std::get_if<IdentExpr>(&operand);
    const bool integer = std::holds_alternative<IntExpr>(operand) ||
        (ident && res_.symbols.lookup_var(ident->path.front()) &&
         res_.types.is_int(res_.symbols.lookup_var(ident->path.front())->type));
    const auto& param = function->second->type_params.front();
    const bool specialized = param.const_type.valid() ?
        std::holds_alternative<IntExpr>(operand) && res_.types.is_int(const_parameter_type(param)) :
        ident && (lookup_type(ident->path.front()) || active_type_subst_.contains(ident->path.front()));
    if (integer && specialized) {
        diag_.error("E0875", span, "bracket suffix can index a value or specialize a generic function");
    }
    return nullptr;
}
