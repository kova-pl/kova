#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/frontend/literals.hpp"

#include <algorithm>
#include <optional>
#include <string_view>

namespace keel::sema {

enum class AnnotationTier { Gate, Layout, Hint, Policy, Recipe };
enum AnnotationTarget : unsigned {
    StructTarget = 1 << 0, EnumTarget = 1 << 1, FieldTarget = 1 << 2,
    VariantTarget = 1 << 3, FunctionTarget = 1 << 4, ImplTarget = 1 << 5,
    TraitTarget = 1 << 6, StatementTarget = 1 << 7, ReturnTarget = 1 << 8,
    PackageTarget = 1 << 9, OtherDeclTarget = 1 << 10,
};

struct AnnotationSpec {
    std::string_view name;
    AnnotationTier tier;
    unsigned targets;
    bool repeatable = false;
    std::string_view conflict_group{};
};

inline constexpr unsigned DeclarationTargets = StructTarget | EnumTarget | FunctionTarget |
    ImplTarget | TraitTarget | OtherDeclTarget;
inline constexpr unsigned PolicyTargets = DeclarationTargets | PackageTarget | StatementTarget | ReturnTarget;

inline constexpr AnnotationSpec annotation_registry[] = {
    {"cfg", AnnotationTier::Gate, DeclarationTargets | FieldTarget | VariantTarget | PackageTarget, true},
    {"preview", AnnotationTier::Gate, DeclarationTargets | FieldTarget | VariantTarget | PackageTarget, true},
    {"unique", AnnotationTier::Layout, StructTarget | EnumTarget},
    {"view", AnnotationTier::Layout, StructTarget},
    {"repr", AnnotationTier::Layout, StructTarget | EnumTarget},
    {"align", AnnotationTier::Layout, StructTarget | EnumTarget | FieldTarget},
    {"export", AnnotationTier::Layout, FunctionTarget},
    {"inline", AnnotationTier::Hint, FunctionTarget},
    {"cold", AnnotationTier::Hint, FunctionTarget, false, "temperature"},
    {"hot", AnnotationTier::Hint, FunctionTarget, false, "temperature"},
    {"likely", AnnotationTier::Hint, 0},
    {"unlikely", AnnotationTier::Hint, 0},
    {"must_tail", AnnotationTier::Hint, ReturnTarget},
    {"no_suspend", AnnotationTier::Hint, FunctionTarget},
    {"no_alloc", AnnotationTier::Hint, FunctionTarget},
    {"pure", AnnotationTier::Hint, FunctionTarget},
    {"effects_of", AnnotationTier::Hint, FunctionTarget, true},
    {"domain_entry", AnnotationTier::Hint, FunctionTarget},
    {"must_use", AnnotationTier::Policy, FunctionTarget | StructTarget | EnumTarget},
    {"deprecated", AnnotationTier::Policy, DeclarationTargets | FieldTarget | VariantTarget},
    {"allow", AnnotationTier::Policy, PolicyTargets, true},
    {"deny", AnnotationTier::Policy, PolicyTargets, true},
    {"forbid", AnnotationTier::Policy, PolicyTargets, true},
    {"annotation", AnnotationTier::Recipe, StructTarget},
    {"validate", AnnotationTier::Recipe, FieldTarget},
    {"invariant", AnnotationTier::Recipe, StructTarget, true},
    {"error", AnnotationTier::Recipe, VariantTarget},
    {"derive", AnnotationTier::Recipe, StructTarget | EnumTarget, true},
};

inline const Annotation* find_annotation(const std::vector<Annotation>& annotations, std::string_view name) {
    const auto found = std::ranges::find(annotations, name, &Annotation::name);
    return found == annotations.end() ? nullptr : &*found;
}

inline const ExprNode* annotation_argument(const AstContext& ast, const Annotation& annotation,
                                          std::string_view label = {}, size_t position = 0) {
    for (const auto& argument : annotation.arguments) {
        if (argument.name != label) continue;
        if (!label.empty() || position == 0) return &ast.exprs.get(argument.value.index);
        --position;
    }
    return nullptr;
}

inline std::string_view annotation_word(const ExprNode* argument) {
    if (!argument) return {};
    if (const auto* variant = std::get_if<InferredVariantExpr>(&argument->kind)) return variant->name;
    if (const auto* ident = std::get_if<IdentExpr>(&argument->kind); ident && ident->path.size() == 1 &&
        ident->type_args.empty()) return ident->path.front();
    return {};
}

inline std::string_view effects_of_parameter(const AstContext& ast, const Annotation& annotation) {
    if (annotation.arguments.size() != 1 || !annotation.arguments.front().name.empty()) return {};
    const auto* argument = annotation_argument(ast, annotation);
    const auto* name = argument ? std::get_if<IdentExpr>(&argument->kind) : nullptr;
    return name && name->path.size() == 1 && name->type_args.empty() ? name->path.front() : std::string_view{};
}

inline std::optional<std::string_view> annotation_string(const ExprNode* argument) {
    if (!argument) return std::nullopt;
    if (const auto* string = std::get_if<StringExpr>(&argument->kind); string && string->text.size() >= 2) {
        return std::string_view(string->text).substr(1, string->text.size() - 2);
    }
    return std::nullopt;
}

inline std::optional<std::string> annotation_text(const ExprNode* argument) {
    if (!argument) return std::nullopt;
    if (const auto* string = std::get_if<StringExpr>(&argument->kind)) return decode_string_literal(string->text);
    if (const auto* folded = std::get_if<ConstantExpr>(&argument->kind)) {
        if (const auto* string = std::get_if<std::string>(&folded->value)) return *string;
    }
    return std::nullopt;
}

inline std::string_view policy_rule(const AstContext& ast, const Annotation& annotation) {
    const auto* arg = annotation_argument(ast, annotation);
    const auto name = annotation_string(arg).value_or(annotation_word(arg));
    if (name == "unused_variable" || name == "unused_local" || name == "unused_locals")
        return "unused_variables";
    if (name == "unnecessary_mut") return "unused_mut";
    return name;
}

inline bool is_local_lint(std::string_view name) {
    return name == "unused_variables" || name == "unused_mut";
}

struct Deprecation {
    std::optional<std::string> note;
    std::optional<std::string> replacement;
    std::optional<std::string> since;
};

struct LifecycleAnnotations {
    std::optional<std::string> must_use;
    std::optional<Deprecation> deprecated;
};

inline LifecycleAnnotations lifecycle_annotations(const AstContext& ast, const std::vector<Annotation>& annotations) {
    LifecycleAnnotations lifecycle;
    if (const auto* unused = find_annotation(annotations, "must_use"))
        lifecycle.must_use = annotation_text(annotation_argument(ast, *unused));
    if (const auto* deprecated = find_annotation(annotations, "deprecated")) {
        lifecycle.deprecated = Deprecation{
            annotation_text(annotation_argument(ast, *deprecated, "note")),
            annotation_text(annotation_argument(ast, *deprecated, "replace_with")),
            annotation_text(annotation_argument(ast, *deprecated, "since")),
        };
    }
    return lifecycle;
}

inline std::string_view representation(const AstContext& ast, const std::vector<Annotation>& annotations) {
    const auto* repr = find_annotation(annotations, "repr");
    if (!repr) return {};
    if (repr->arguments.empty() && repr->args.size() == 1) return repr->args.front();
    return annotation_word(annotation_argument(ast, *repr));
}

inline uint32_t explicit_alignment(const AstContext& ast, const std::vector<Annotation>& annotations) {
    if (const auto* align = find_annotation(annotations, "align")) {
        if (const auto* value = annotation_argument(ast, *align)) {
            if (const auto* n = std::get_if<IntExpr>(&value->kind))
                return static_cast<uint32_t>(parse_integer_magnitude(n->text).magnitude);
        }
    }
    return 0;
}

inline bool valid_export_symbol(std::string_view symbol) {
    if (symbol.empty()) return false;
    const auto start = [](char c) {
        return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_';
    };
    const auto cont = [&](char c) {
        return start(c) || (c >= '0' && c <= '9');
    };
    return start(symbol.front()) && std::ranges::all_of(symbol.substr(1), cont);
}

inline const ExprNode* export_symbol_argument(const AstContext& ast, const Annotation& annotation) {
    if (const auto* symbol = annotation_argument(ast, annotation, "symbol")) return symbol;
    if (const auto* name = annotation_argument(ast, annotation, "name")) return name;
    for (const auto& argument : annotation.arguments) {
        if (argument.name.empty()) return &ast.exprs.get(argument.value.index);
    }
    return nullptr;
}

inline std::string export_name(const AstContext& ast, const FnDecl& fn) {
    if (const auto* annotation = find_annotation(fn.annotations, "export")) {
        const auto* argument = export_symbol_argument(ast, *annotation);
        return std::string(annotation_string(argument).value_or(fn.name));
    }
    return {};
}

}  // namespace keel::sema
