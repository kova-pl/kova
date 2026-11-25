#pragma once

#include "keel/ir/ir.hpp"
#include "keel/sema/templates.hpp"

namespace keel::ir {

inline IrExprPtr text_literal(sema::SemTypeId type, std::string value) {
    return std::make_unique<IrExpr>(IrExpr{type, IrStringLit{std::move(value)}});
}

inline IrExprPtr sql_query(const sema::TypePool& types, sema::TemplateTypes ids, std::string sql,
                           std::vector<IrExprPtr> parameters) {
    const auto& variants = std::get<sema::EnumTypeSem>(types.get(ids.sql_param).kind).variants;
    const auto& query = std::get<sema::StructTypeSem>(types.get(ids.sql_query).kind);
    for (auto& parameter : parameters) {
        const auto tag = sema::sql_parameter_kind(types, parameter->type);
        const auto payload_type = variants[tag].payload_types[0];
        if (parameter->type != payload_type) {
            parameter = std::make_unique<IrExpr>(IrExpr{payload_type, IrCast{std::move(parameter), payload_type}});
        }
        std::vector<IrExprPtr> payload;
        payload.push_back(std::move(parameter));
        parameter = std::make_unique<IrExpr>(IrExpr{ids.sql_param,
            IrEnumLit{"SqlParam", variants[tag].name, static_cast<int32_t>(tag), std::move(payload)}});
    }
    IrStructLit result{"SqlQuery", {}, {}};
    result.fields.emplace_back("sql", text_literal(types.string_type(), std::move(sql)));
    result.fields.emplace_back("params", std::make_unique<IrExpr>(IrExpr{query.fields[1].type,
        IrSliceLit{std::move(parameters)}}));
    return std::make_unique<IrExpr>(IrExpr{ids.sql_query, std::move(result)});
}

inline IrExprPtr command_spec(const sema::TypePool& types, sema::TemplateTypes ids, std::string program,
                              std::vector<IrExprPtr> arguments) {
    const auto& command = std::get<sema::StructTypeSem>(types.get(ids.command).kind);
    IrStructLit result{"CmdSpec", {}, {}};
    result.fields.emplace_back("program", text_literal(types.string_type(), std::move(program)));
    result.fields.emplace_back("argv", std::make_unique<IrExpr>(IrExpr{command.fields[1].type,
        IrSliceLit{std::move(arguments)}}));
    return std::make_unique<IrExpr>(IrExpr{ids.command, std::move(result)});
}

}  // namespace keel::ir
