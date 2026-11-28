#pragma once

#include "keel/frontend/ast.hpp"

#include <optional>
#include <string_view>

namespace keel::comptime {

inline std::string reflection_path(const AstContext& ast, ExprId id) {
    const auto& expression = ast.exprs.get(id.index).kind;
    if (const auto* ident = std::get_if<IdentExpr>(&expression)) {
        std::string name;
        for (const auto& component : ident->path) {
            if (!name.empty()) name += '.';
            name += component;
        }
        return name;
    }
    if (const auto* field = std::get_if<FieldExpr>(&expression)) {
        auto package = reflection_path(ast, field->base);
        if (!package.empty()) return package + "." + field->field;
    }
    return {};
}

inline bool is_fields_call(const AstContext& ast, ExprId callee) {
    const auto path = reflection_path(ast, callee);
    return path == "std.meta.fields" || path == "fields_of" || path == "std.meta.fields_of";
}

struct ReflectionTarget {
    std::string name;
    std::vector<TypeId> type_arguments;
};

inline std::optional<ReflectionTarget> reflection_target(const AstContext& ast, ExprId id) {
    const auto* comptime = std::get_if<ComptimeExpr>(&ast.exprs.get(id.index).kind);
    if (!comptime) return {};
    const auto& operand = ast.exprs.get(comptime->operand.index).kind;
    if (const auto* generic = std::get_if<IndexExpr>(&operand); generic && !generic->type_args.empty()) {
        auto path = reflection_path(ast, generic->base);
        if (!path.empty()) return ReflectionTarget{std::move(path), generic->type_args};
    }
    auto name = reflection_path(ast, comptime->operand);
    if (name.empty()) return {};
    ReflectionTarget target{std::move(name), {}};
    if (const auto* ident = std::get_if<IdentExpr>(&operand)) target.type_arguments = ident->type_args;
    if (const auto* field = std::get_if<FieldExpr>(&operand)) target.type_arguments = field->type_args;
    return target;
}

struct ReflectedFields {
    enum class Status { Visible, Missing, Private };
    std::vector<std::string> names;
    Status status = Status::Visible;
};

template <class Field>
ReflectedFields reflect_fields(const std::vector<Field>& fields, bool same_package,
                               std::optional<std::string_view> requested = {}) {
    ReflectedFields result;
    if (requested) {
        for (const auto& field : fields) {
            if (field.name != *requested) continue;
            if (!same_package && !field.is_pub) return {{}, ReflectedFields::Status::Private};
            return {{field.name}};
        }
        return {{}, ReflectedFields::Status::Missing};
    }
    for (const auto& field : fields) {
        if (same_package || field.is_pub) result.names.push_back(field.name);
    }
    return result;
}

}  // namespace keel::comptime
