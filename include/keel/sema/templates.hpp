#pragma once

#include "keel/sema/type.hpp"

namespace keel::sema {

struct TemplateTypes {
    SemTypeId sql_param;
    SemTypeId sql_query;
    SemTypeId command;
};

inline TemplateTypes register_template_types(TypePool& types) {
    EnumTypeSem parameter;
    parameter.name = "SqlParam";
    parameter.variants = {{"Signed", {types.i64_type()}}, {"Unsigned", {types.u64_type()}},
        {"Real", {types.f64_type()}}, {"Bool", {types.bool_type()}}, {"Text", {types.string_type()}},
        {"Character", {types.char_type()}}};
    const auto param = types.add(SemType{std::move(parameter)});
    StructTypeSem query;
    query.name = "SqlQuery";
    query.fields = {{"sql", types.string_type()}, {"params", types.make_slice(param)}};
    StructTypeSem command;
    command.name = "CmdSpec";
    command.fields = {{"program", types.string_type()}, {"argv", types.make_slice(types.string_type())}};
    return {param, types.add(SemType{std::move(query)}), types.add(SemType{std::move(command)})};
}

inline bool template_accepts(const TypePool& types, SemTypeId id, std::string_view spec) {
    const bool integer = types.is_int_type(id) && types.int_bit_width(id) <= 64;
    if (spec == "x" || spec == "X") return integer;
    if (!spec.empty() && spec.front() == '.') return types.is_float_type(id);
    return integer || types.is_float_type(id) || id == types.bool_type() ||
        id == types.char_type() || id == types.string_type();
}

inline unsigned sql_parameter_kind(const TypePool& types, SemTypeId id) {
    if (types.is_int_type(id)) return types.is_signed_int(id) ? 0 : 1;
    if (types.is_float_type(id)) return 2;
    if (id == types.bool_type()) return 3;
    if (id == types.string_type()) return 4;
    return 5;
}

}  // namespace keel::sema
