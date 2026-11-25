#pragma once

#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <cmath>

namespace keel::comptime {
namespace {

class RecipeExpansion {
public:
    RecipeExpansion(AstContext& ast, DiagEngine& diag) : ast_(ast), diag_(diag) {}

    void run(FileAst& file) {
        const auto declarations = file.decls;
        for (auto id : declarations) {
            const auto& node = ast_.decls.get(id.index);
            if (const auto* impl = std::get_if<ImplDecl>(&node.kind)) {
                if (const auto* type = std::get_if<NamedType>(&ast_.types.get(impl->target_type.index).kind);
                    type && !type->path.empty()) {
                    auto& methods = existing_[key(node.package_name, type->path.back())];
                    for (auto method : impl->methods)
                        methods.insert(std::get<FnDecl>(ast_.decls.get(method.index).kind).name);
                }
            } else if (const auto* st = std::get_if<StructDecl>(&node.kind)) {
                structures_.emplace(key(node.package_name, st->name), id);
            }
        }

        for (auto id : declarations) {
            const auto node = ast_.decls.get(id.index);
            package_ = node.package_name;
            ImplDecl generated;
            if (const auto* st = std::get_if<StructDecl>(&node.kind)) {
                if (!find_annotation(st->annotations, "derive") && !find_annotation(st->annotations, "invariant") &&
                    !find_annotation(st->annotations, "cli") && !find_annotation(st->annotations, "config") &&
                    std::ranges::none_of(st->fields, [](const auto& item) {
                        return find_annotation(item.annotations, "validate") || find_annotation(item.annotations, "arg");
                    })) continue;
                generated = receiver(st->name, st->type_params, node.span);
                validate_struct(*st, generated);
                map_options(*st, generated);
                derive(*st, generated);
            } else if (const auto* en = std::get_if<EnumDecl>(&node.kind)) {
                if (!find_annotation(en->annotations, "derive") && std::ranges::none_of(en->variants, [](const auto& item) {
                        return find_annotation(item.annotations, "error");
                    })) continue;
                generated = receiver(en->name, en->type_params, node.span);
                expand_errors(*en, generated);
                derive(*en, generated);
            }
            if (!generated.methods.empty())
                file.decls.push_back(ast_.add_decl({node.span, std::move(generated), {}, package_, node.span}));
        }
    }

private:
    using Methods = std::unordered_set<std::string>;
    AstContext& ast_;
    DiagEngine& diag_;
    std::string package_;
    std::string receiver_;
    std::unordered_map<std::string, Methods> existing_;
    std::unordered_map<std::string, DeclId> structures_;

    static std::string key(std::string_view package, std::string_view type) {
        return package.empty() ? std::string(type) : std::string(package) + "." + std::string(type);
    }

    TypeId named(std::string name, Span span, std::vector<TypeId> args = {}) {
        return ast_.add_type({span, NamedType{{std::move(name)}, std::move(args)}});
    }

    ImplDecl receiver(const std::string& name, const std::vector<TypeParam>& parameters, Span span) {
        receiver_ = name;
        ImplDecl out;
        out.type_params = parameters;
        std::vector<TypeId> arguments;
        for (const auto& param : parameters) arguments.push_back(named(param.name, span));
        out.target_type = named(name, span, std::move(arguments));
        return out;
    }

    template<typename T>
    ExprId expression(Span span, T value) { return ast_.add_expr({span, std::move(value)}); }

    ExprId ident(std::string name, Span span) { return expression(span, IdentExpr{{std::move(name)}, {}}); }
    ExprId text(std::string value, Span span) { return expression(span, ConstantExpr{std::move(value)}); }
    ExprId integer(int64_t value, Span span) { return expression(span, ConstantExpr{value}); }
    ExprId field(ExprId base, std::string name, Span span) {
        return expression(span, FieldExpr{base, std::move(name), {}});
    }
    ExprId compare(TokenKind op, ExprId lhs, ExprId rhs, Span span) {
        return expression(span, BinaryExpr{op, lhs, rhs});
    }
    ExprId self_field(const std::string& name, Span span) { return field(ident("self", span), name, span); }
    ExprId variant(std::string name, ExprId payload, Span span) {
        return expression(span, CallExpr{ident(std::move(name), span), {payload}});
    }
    ExprId block(std::vector<StmtId> statements, ExprId tail, Span span) {
        return expression(span, BlockExpr{false, std::move(statements), tail});
    }

    void method(ImplDecl& impl, Span origin, std::string name, TypeId result, ExprId body,
                bool self = true, std::vector<Param> params = {}) {
        if (!existing_[key(package_, receiver_)].insert(name).second) {
            diag_.error("E0825", origin, "generated method `" + receiver_ + "." + name + "` collides with a method");
            return;
        }
        FnDecl generated;
        generated.is_pub = true;
        generated.name = std::move(name);
        generated.params = std::move(params);
        if (self) generated.params.insert(generated.params.begin(), Param{origin, false, false, false, "self", {}});
        generated.ret_type = result;
        generated.body = body;
        impl.methods.push_back(ast_.add_decl({origin, std::move(generated), {}, package_, origin}));
    }

    std::string_view field_type(TypeId id) const {
        if (!id.valid()) return {};
        const auto* type = std::get_if<NamedType>(&ast_.types.get(id.index).kind);
        return type && type->path.size() == 1 ? std::string_view(type->path.front()) : std::string_view{};
    }

    static bool numeric(std::string_view type) {
        constexpr std::string_view numbers[] = {"i8", "i16", "i32", "i64", "i128", "u8", "u16", "u32",
            "u64", "u128", "isize", "usize", "f32", "f64"};
        return std::ranges::find(numbers, type) != std::end(numbers);
    }

    std::optional<long double> number(ExprId id) const {
        const auto& value = ast_.exprs.get(id.index).kind;
        if (const auto* literal = std::get_if<IntExpr>(&value)) {
            const auto parsed = parse_integer_magnitude(literal->text);
            if (parsed.error == std::errc{}) return static_cast<long double>(parsed.magnitude);
        }
        if (const auto* literal = std::get_if<FloatExpr>(&value)) {
            std::string digits = literal->text;
            std::erase(digits, '_');
            char* end = nullptr;
            const auto parsed = std::strtold(digits.c_str(), &end);
            if (end && *end == '\0' && std::isfinite(parsed)) return parsed;
        }
        if (const auto* unary = std::get_if<UnaryExpr>(&value); unary && unary->op == TokenKind::Minus) {
            if (auto child = number(unary->operand)) return -*child;
        }
        if (const auto* literal = std::get_if<ConstantExpr>(&value)) {
            if (const auto* i = std::get_if<int64_t>(&literal->value)) return static_cast<long double>(*i);
            if (const auto* f = std::get_if<double>(&literal->value)) return static_cast<long double>(*f);
        }
        return std::nullopt;
    }

    std::optional<bool> boolean(ExprId id) const {
        const auto& value = ast_.exprs.get(id.index).kind;
        if (const auto* flag = std::get_if<BoolExpr>(&value)) return flag->value;
        if (const auto* literal = std::get_if<ConstantExpr>(&value))
            if (const auto* flag = std::get_if<bool>(&literal->value)) return *flag;
        return std::nullopt;
    }

    StmtId violation(ExprId failure, std::string message, Span span) {
        constexpr std::string_view variable = "__keel_violations";
        const auto append = compare(TokenKind::PlusPlus, ident(std::string(variable), span),
            text(std::move(message) + "\n", span), span);
        const auto update = ast_.add_stmt({span, AssignStmt{TokenKind::Eq, ident(std::string(variable), span), append}});
        return ast_.add_stmt({span, ExprStmt{expression(span, IfExpr{failure, block({update}, {}, span), {}})}});
    }

    void field_constraints(const FieldDecl& field_decl, const Annotation& annotation, std::vector<StmtId>& statements) {
        const auto type = field_type(field_decl.type);
        const auto span = annotation.span;
        std::optional<long double> min, max, min_len, max_len;
        bool valid = !annotation.arguments.empty();
        for (const auto& arg : annotation.arguments) {
            const auto value = number(arg.value);
            const auto name = arg.name.empty() ? annotation_word(&ast_.exprs.get(arg.value.index)) : std::string_view(arg.name);
            const auto member = self_field(field_decl.name, span);
            ExprId failure;
            if ((name == "min" || name == "max") && numeric(type) && value) {
                if ((type != "f32" && type != "f64" && std::floor(*value) != *value) ||
                    (type.starts_with('u') && *value < 0)) {
                    valid = false;
                    continue;
                }
                (name == "min" ? min : max) = value;
                const auto bound = expression(span, CastExpr{arg.value, field_decl.type});
                failure = compare(name == "min" ? TokenKind::Lt : TokenKind::Gt, member, bound, span);
            } else if ((name == "min_len" || name == "max_len") && type == "String" &&
                       value && *value >= 0 && *value < std::ldexp(1.0L, 63) && std::floor(*value) == *value) {
                (name == "min_len" ? min_len : max_len) = value;
                failure = compare(name == "min_len" ? TokenKind::Lt : TokenKind::Gt,
                    field(member, "len", span), integer(static_cast<int64_t>(*value), span), span);
            } else if (name == "non_empty" && type == "String") {
                const auto flag = arg.name.empty() ? std::optional<bool>(true) : boolean(arg.value);
                if (!flag) valid = false;
                else if (*flag) failure = compare(TokenKind::EqEq, field(member, "len", span), integer(0, span), span);
            } else {
                valid = false;
            }
            if (failure.valid()) statements.push_back(violation(failure,
                field_decl.name + " violates " + std::string(name), span));
        }
        if ((min && max && *min > *max) || (min_len && max_len && *min_len > *max_len)) valid = false;
        if (!valid) diag_.error("E0820", span, "invalid validation constraints on `" + field_decl.name + "`");
    }

    void validate_struct(const StructDecl& st, ImplDecl& generated) {
        std::vector<StmtId> constraints;
        std::optional<Span> provenance;
        for (const auto& member : st.fields) {
            if (const auto* annotation = find_annotation(member.annotations, "validate")) {
                provenance = provenance.value_or(annotation->span);
                field_constraints(member, *annotation, constraints);
            }
        }
        for (const auto& annotation : st.annotations) {
            if (annotation.name != "invariant") continue;
            const auto span = annotation.span;
            provenance = provenance.value_or(span);
            if (annotation.arguments.size() != 1 || !annotation.arguments.front().name.empty()) {
                diag_.error("E0821", span, "@invariant requires one boolean expression");
                continue;
            }
            const auto checked = expression(span, InvariantExpr{annotation.arguments.front().value});
            const auto broken = expression(span, UnaryExpr{TokenKind::Bang, checked});
            constraints.push_back(violation(broken, "struct invariant failed", span));
        }
        if (!provenance) return;
        const auto span = *provenance;
        LetStmt collected;
        collected.name = "__keel_violations";
        collected.is_mut = true;
        collected.init = text("", span);
        constraints.insert(constraints.begin(), ast_.add_stmt({span, std::move(collected)}));
        const auto violations = ident("__keel_violations", span);
        const auto any = compare(TokenKind::Gt, field(violations, "len", span), integer(0, span), span);
        const auto fail = ast_.add_stmt({span, ReturnStmt{variant("Err", violations, span)}});
        constraints.push_back(ast_.add_stmt({span, ExprStmt{expression(span, IfExpr{any, block({fail}, {}, span), {}})}}));
        constraints.push_back(ast_.add_stmt({span, ReturnStmt{variant("Ok", expression(span, VoidExpr{}), span)}}));
        const auto result = named("Result", span, {ast_.add_type({span, VoidType{}}), named("String", span)});
        method(generated, span, "validate", result, block(std::move(constraints), {}, span));
    }

    static bool mapping_name(std::string_view name, bool flag) {
        if (name.empty() || (!std::isalpha(static_cast<unsigned char>(name.front())) && name.front() != '_')) return false;
        return std::ranges::all_of(name, [&](unsigned char value) {
            return std::isalnum(value) || value == (flag ? '-' : '_');
        });
    }

    static bool mapping_type(std::string_view type) {
        return numeric(type) || type == "String" || type == "bool" || type == "char" || type == "Option";
    }

    void map_options(const StructDecl& st, ImplDecl& generated) {
        const auto* cli = find_annotation(st.annotations, "cli");
        const auto* config = find_annotation(st.annotations, "config");
        if (config) {
            const auto prefix = annotation_string(annotation_argument(ast_, *config, "env_prefix"));
            if (config->arguments.size() != 1 || !prefix || !mapping_name(*prefix, false))
                diag_.error("E0824", config->span, "@config requires a valid env_prefix");
        }
        std::unordered_set<std::string> long_options, short_options, env;
        for (const auto& item : st.fields) {
            const auto* arg = find_annotation(item.annotations, "arg");
            if (arg && !cli) diag_.error("E0824", arg->span, "@arg requires a surrounding @cli struct");
            if (!cli && !config) continue;
            if (!mapping_type(field_type(item.type))) {
                diag_.error("E0824", item.span, "unsupported mapping type for field `" + item.name + "`");
                continue;
            }
            if (config) {
                auto name = item.name;
                for (auto& c : name) c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
                if (!env.insert(name).second) diag_.error("E0824", item.span, "duplicate environment mapping " + name);
            }
            if (!cli) continue;
            std::string long_name = item.name;
            std::replace(long_name.begin(), long_name.end(), '_', '-');
            std::optional<std::string> short_name;
            if (arg) {
                if (arg->arguments.empty()) diag_.error("E0824", arg->span, "@arg requires short or long");
                for (const auto& argument : arg->arguments) {
                    const auto& value = ast_.exprs.get(argument.value.index);
                    const auto string = annotation_string(&value);
                    if (argument.name == "long" && string && mapping_name(*string, true)) {
                        long_name = *string;
                    } else if (argument.name == "short") {
                        if (string && string->size() == 1 && std::isalnum(static_cast<unsigned char>((*string)[0]))) {
                            short_name = std::string(*string);
                        } else if (const auto* literal = std::get_if<CharExpr>(&value.kind)) {
                            const auto byte = decode_character_literal(literal->text);
                            if (byte && *byte <= 127 && std::isalnum(static_cast<unsigned char>(*byte)))
                                short_name = std::string(1, static_cast<char>(*byte));
                        }
                        if (!short_name) diag_.error("E0824", arg->span, "short option must be one ASCII letter or digit");
                    } else {
                        diag_.error("E0824", arg->span, "invalid command option mapping");
                    }
                }
            }
            if (!mapping_name(long_name, true)) diag_.error("E0824", item.span, "invalid long option " + long_name);
            if (!long_options.insert(long_name).second || (short_name && !short_options.insert(*short_name).second))
                diag_.error("E0823", arg ? arg->span : item.span, "duplicate CLI option on `" + item.name + "`");
        }
        const auto count = [&](const Annotation* origin, const char* name) {
            if (origin) {
                const auto span = origin->span;
                method(generated, span, name, named("i64", span),
                    block({}, integer(static_cast<int64_t>(st.fields.size()), span), span), false);
            }
        };
        count(cli, "cli_spec_count");
        count(config, "config_spec_count");
    }

    ExprId error_template(const Annotation& annotation, const EnumVariant& variant_decl,
                          const std::vector<std::string>& bindings) {
        const auto* argument = annotation_argument(ast_, annotation);
        const auto* literal = argument ? std::get_if<StringExpr>(&argument->kind) : nullptr;
        const auto span = annotation.span;
        if (!literal || annotation.arguments.size() != 1) {
            diag_.error("E0822", span, "@error requires a string template");
            return text("", span);
        }
        SourceFile source("generated @error template", "f" + literal->text);
        DiagEngine errors;
        auto tokens = Lexer(source, errors).tokenize();
        const auto parsed = Parser(source, tokens, ast_, errors).parse_expression_fragment();
        auto& node = ast_.exprs.get(parsed.index);
        auto* format = std::get_if<TemplateExpr>(&node.kind);
        if (!format || errors.has_errors()) {
            diag_.error("E0822", span, "invalid @error template");
            return text("", span);
        }
        bool valid = true;
        for (auto& hole : format->holes) {
            auto& expr = ast_.exprs.get(hole.expr.index);
            size_t index = bindings.size();
            if (const auto* numbered = std::get_if<IntExpr>(&expr.kind)) {
                const auto value = parse_integer_magnitude(numbered->text);
                if (value.error == std::errc{} && value.magnitude < bindings.size()) index = value.magnitude;
            } else if (const auto name = annotation_word(&expr); !name.empty()) {
                const auto field = std::ranges::find(variant_decl.struct_fields, name, &FieldDecl::name);
                if (field != variant_decl.struct_fields.end())
                    index = variant_decl.tuple_fields.size() + static_cast<size_t>(field - variant_decl.struct_fields.begin());
            }
            if (index >= bindings.size()) valid = false;
            else expr = {span, IdentExpr{{bindings[index]}, {}}};
            hole.span = span;
        }
        if (!valid) {
            diag_.error("E0822", span, "@error template references an unknown variant payload field");
            return text("", span);
        }
        node.span = span;
        format->error_recipe = true;
        return parsed;
    }

    void enum_messages(const EnumDecl& en, ImplDecl& generated, Span span, const char* name, bool error) {
        MatchExpr dispatch;
        dispatch.scrutinee = ident("self", span);
        for (const auto& v : en.variants) {
            VariantPat pat{en.name, v.name, {}, true};
            std::vector<std::string> bindings;
            const auto* format = error ? find_annotation(v.annotations, "error") : nullptr;
            if (format) {
                for (size_t i = 0; i < v.tuple_fields.size() + v.struct_fields.size(); ++i) {
                    const auto binding = "__payload_" + std::to_string(i);
                    bindings.push_back(binding);
                    pat.payload.push_back(ast_.add_pattern({format->span, BindPat{binding}}));
                }
            }
            const auto text_value = format ? error_template(*format, v, bindings) : text(en.name + "." + v.name, span);
            dispatch.arms.push_back({v.span, ast_.add_pattern({v.span, std::move(pat)}), {}, text_value});
        }
        method(generated, span, name, named("String", span), block({}, expression(span, std::move(dispatch)), span));
    }

    void expand_errors(const EnumDecl& en, ImplDecl& generated) {
        for (const auto& variant : en.variants) {
            if (const auto* recipe = find_annotation(variant.annotations, "error")) {
                enum_messages(en, generated, recipe->span, "error_message", true);
                return;
            }
        }
    }

    bool cycle(const std::string& owner, const StructDecl& st, std::string_view recipe,
               std::unordered_set<std::string>& active) const {
        if (!active.insert(st.name).second) return true;
        bool recursive = false;
        for (const auto& field : st.fields) {
            auto id = field.type;
            if (const auto* ref = std::get_if<RefType>(&ast_.types.get(id.index).kind)) id = ref->inner;
            const auto name = field_type(id);
            const auto next = structures_.find(key(owner, name));
            if (next == structures_.end()) continue;
            const auto& nested = std::get<StructDecl>(ast_.decls.get(next->second.index).kind);
            for (const auto& annotation : nested.annotations) {
                if (annotation.name == "derive" && std::ranges::any_of(annotation.arguments, [&](const auto& argument) {
                        return annotation_word(&ast_.exprs.get(argument.value.index)) == recipe;
                    })) {
                    recursive |= cycle(owner, nested, recipe, active);
                }
            }
        }
        active.erase(st.name);
        return recursive;
    }

    template<typename Decl>
    void derive(const Decl& decl, ImplDecl& generated) {
        for (const auto& annotation : decl.annotations) {
            if (annotation.name != "derive") continue;
            const auto span = annotation.span;
            for (const auto& arg : annotation.arguments) {
                const auto recipe = std::string(annotation_word(&ast_.exprs.get(arg.value.index)));
                if constexpr (std::is_same_v<Decl, StructDecl>) {
                    std::unordered_set<std::string> active;
                    if ((recipe == "Debug" || recipe == "Eq") && cycle(package_, decl, recipe, active)) {
                        diag_.error("E0826", span, "recursive " + recipe + " derive on `" + decl.name + "`");
                        continue;
                    }
                }
                if (recipe == "Eq") {
                    Param other{span, false, false, false, "other", generated.target_type};
                    const auto equals = compare(TokenKind::EqEq, ident("self", span), ident("other", span), span);
                    method(generated, span, "eq", named("bool", span), block({}, equals, span), true, {other});
                } else if (recipe == "Debug") {
                    if constexpr (std::is_same_v<Decl, EnumDecl>) {
                        enum_messages(decl, generated, span, "debug", false);
                    } else {
                        TemplateExpr render{TemplateTag::Format, {decl.name + " { "}, {}};
                        bool first = true;
                        for (const auto& field_decl : decl.fields) {
                            if (!std::exchange(first, false)) render.parts.back() += ", ";
                            render.parts.back() += field_decl.name + ": ";
                            const auto type = field_type(field_decl.type);
                            if ((numeric(type) && type != "i128" && type != "u128") || type == "String" || type == "char" || type == "bool") {
                                render.holes.push_back({self_field(field_decl.name, span), "?", span});
                                render.parts.emplace_back();
                            } else {
                                render.parts.back() += "<" + std::string(type) + ">";
                            }
                        }
                        render.parts.back() += " }";
                        method(generated, span, "debug", named("String", span),
                            block({}, expression(span, std::move(render)), span));
                    }
                } else if (recipe == "copy_from") {
                    const auto copy = ident("self", span);
                    method(generated, span, "copy_from", generated.target_type, block({}, copy, span));
                }
            }
        }
    }
};

}  // namespace
}  // namespace keel::comptime
