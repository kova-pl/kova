SemTypeId Checker::check_field_reflection(ExprId id, const CallExpr& call) {
    const auto error = res_.types.error_type();
    if (call.args.empty() || call.args.size() > 2) {
        diag_.error("E0915", ast_.exprs.get(id.index).span,
                    "field reflection requires `comptime T` and an optional field name");
        return error;
    }
    const auto span = ast_.exprs.get(call.args.front().index).span;
    const auto target = comptime::reflection_target(ast_, call.args.front());
    if (!target || lookup_variable(target->name)) {
        diag_.error("E0915", span, "field reflection requires an explicit `comptime T` type");
        return error;
    }
    SemTypeId type = kInvalidType;
    if (!target->type_arguments.empty()) {
        type = instantiate_named_type(target->name, target->type_arguments, span).value_or(kInvalidType);
    } else if (const auto substitution = active_type_subst_.find(target->name); substitution != active_type_subst_.end()) {
        type = substitution->second;
    } else if (const auto known = lookup_type(target->name)) {
        type = *known;
    } else if (const auto alias = resolve_alias(target->name, span)) {
        type = *alias;
    }
    const auto* record = type < res_.types.size() ? std::get_if<StructTypeSem>(&res_.types.get(type).kind) : nullptr;
    if (!record || res_.types.is_symbolic(type)) {
        diag_.error("E0915", span, "field reflection requires a concrete record type");
        return error;
    }
    const bool same_package = record->defining_pkg == current_pkg_;
    const auto& record_name = record->generic_name.empty() ? record->name : record->generic_name;
    const auto qualified = record->defining_pkg.empty() ? record_name : record->defining_pkg + "." + record_name;
    if (!same_package && private_records_.contains(qualified)) {
        diag_.error("E0915", span, "cannot reflect a private record across packages");
        return error;
    }
    std::optional<std::string> selector;
    if (call.args.size() == 2) {
        const auto& expression = ast_.exprs.get(call.args[1].index);
        selector = annotation_text(&expression);
        if (!selector) {
            diag_.error("E0915", expression.span, "field name must be a comptime String");
            return error;
        }
    }
    auto reflected = comptime::reflect_fields(record->fields, same_package,
        selector ? std::optional<std::string_view>(*selector) : std::nullopt);
    if (reflected.status != comptime::ReflectedFields::Status::Visible) {
        const auto where = ast_.exprs.get(call.args[1].index).span;
        if (reflected.status == comptime::ReflectedFields::Status::Private)
            diag_.error("E0915", where, "cannot reflect private field `" + *selector + "` across packages");
        else
            diag_.error("E0201", where, "unknown reflected field `" + *selector + "`");
        return error;
    }
    const auto result = selector ? res_.types.string_type() :
        res_.types.make_fixed_array(res_.types.string_type(), reflected.names.size());
    res_.reflected_fields[current_mono_fn_][id.index] = std::move(reflected.names);
    return result;
}
