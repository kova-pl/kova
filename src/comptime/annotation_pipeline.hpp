#pragma once

#include "keel/frontend/literals.hpp"
#include "keel/comptime/reflection.hpp"
#include "keel/sema/annotation.hpp"

#include <bit>
#include <cctype>
#include <functional>

namespace keel::comptime {
namespace {

using namespace sema;

std::optional<uint64_t> unsigned_argument(const ExprNode* expr) {
    if (expr) {
        if (const auto* integer = std::get_if<IntExpr>(&expr->kind)) {
            auto result = parse_integer_magnitude(integer->text);
            if (result.error == std::errc{}) return result.magnitude;
        }
    }
    return std::nullopt;
}

template<typename Decl>
constexpr unsigned declaration_target() {
    if constexpr (std::is_same_v<Decl, StructDecl>) return StructTarget;
    if constexpr (std::is_same_v<Decl, EnumDecl>) return EnumTarget;
    if constexpr (std::is_same_v<Decl, FnDecl>) return FunctionTarget;
    if constexpr (std::is_same_v<Decl, ImplDecl>) return ImplTarget;
    if constexpr (std::is_same_v<Decl, TraitDecl>) return TraitTarget;
    return OtherDeclTarget;
}

unsigned annotation_target(std::string_view name) {
    constexpr std::pair<std::string_view, unsigned> targets[] = {
        {"struct", StructTarget}, {"enum", EnumTarget}, {"field", FieldTarget},
        {"variant", VariantTarget}, {"fn", FunctionTarget}, {"impl", ImplTarget},
        {"trait", TraitTarget}, {"stmt", StatementTarget}, {"return", ReturnTarget}, {"package", PackageTarget},
    };
    for (auto [word, target] : targets) if (name == word) return target;
    return 0;
}

struct UserSchema {
    const StructDecl* decl;
    unsigned targets;
    bool repeatable;
    std::string package;
    std::string qualified_name;
};

class AnnotationPipeline {
public:
    AnnotationPipeline(AstContext& ast, DiagEngine& diag, const ComptimeConfig& config)
        : ast_(ast), diag_(diag), config_(config) {}

    void run(FileAst& file, const std::function<void(FileAst&)>& prepare,
             const std::function<bool(ExprId, const std::string&)>& fold,
             const std::function<std::optional<ConstantValue>(ExprId, const std::string&)>& evaluate) {
        fold_ = fold;
        evaluate_ = evaluate;
        std::string root_package;
        for (const auto& part : file.package_path) {
            if (!root_package.empty()) root_package += '.';
            root_package += part;
        }
        if (!file.package_annotations.empty())
            file.module_annotations.try_emplace(root_package, file.package_annotations);
        std::unordered_set<std::string> inactive;
        for (const auto& [package, annotations] : file.module_annotations)
            if (!active(annotations)) inactive.insert(package);
        std::erase_if(file.decls, [&](DeclId id) {
            return inactive.contains(ast_.decls.get(id.index).package_name) || !active_decl(id);
        });
        for (auto id : file.decls) {
            const auto& decl = ast_.decls.get(id.index);
            if (const auto* st = std::get_if<StructDecl>(&decl.kind)) {
                structures_.emplace(qualified(decl.package_name, st->name), st);
                register_schema(*st, decl.package_name);
            }
        }
        std::unordered_map<std::string, Bans> package_bans;
        for (const auto& [package, annotations] : file.module_annotations) {
            if (inactive.contains(package)) continue;
            validate(annotations, PackageTarget, {}, package);
            package_bans.emplace(package, forbidden(annotations, {}));
        }
        prepare(file);
        for (auto id : file.decls) validate_decl(id, package_bans[ast_.decls.get(id.index).package_name]);

    }

private:
    using Bans = std::unordered_set<std::string>;
    AstContext& ast_;
    DiagEngine& diag_;
    const ComptimeConfig& config_;
    std::unordered_map<std::string, UserSchema> schemas_;
    std::function<bool(ExprId, const std::string&)> fold_;
    std::function<std::optional<ConstantValue>(ExprId, const std::string&)> evaluate_;
    std::unordered_map<std::string, const StructDecl*> structures_;

    static std::string qualified(std::string_view package, std::string_view name) {
        return package.empty() ? std::string(name) : std::string(package) + "." + std::string(name);
    }

    bool active(const std::vector<Annotation>& annotations) {
        for (const auto& a : annotations) {
            if (a.name != "cfg") continue;
            if (a.arguments.empty()) {
                diag_.error("E0803", a.span, "@cfg requires a target predicate");
                continue;
            }
            bool matches = true;
            for (const auto& argument : a.arguments) {
                const auto* value = &ast_.exprs.get(argument.value.index);
                if (argument.name == "target_os" || argument.name == "target_arch") {
                    if (const auto string = annotation_string(value)) {
                        const auto& expected = argument.name == "target_os" ? config_.target_os : config_.target_arch;
                        matches &= *string == expected;
                        continue;
                    }
                } else if (argument.name == "pointer_width") {
                    if (const auto width = unsigned_argument(value)) {
                        matches &= *width == config_.pointer_width;
                        continue;
                    }
                }
                diag_.error("E0803", a.span, "invalid @cfg target predicate");
            }
            if (!matches) return false;
        }
        return true;
    }

    bool active_decl(DeclId id) {
        auto& decl = ast_.decls.get(id.index);
        return std::visit([&](auto& node) {
            if (!active(node.annotations)) return false;
            if constexpr (requires { node.methods; }) {
                std::erase_if(node.methods, [&](DeclId method) { return !active_decl(method); });
            }
            if constexpr (requires { node.fields; }) {
                std::erase_if(node.fields, [&](const auto& field) { return !active(field.annotations); });
            }
            if constexpr (requires { node.variants; }) {
                std::erase_if(node.variants, [&](auto& variant) {
                    if (!active(variant.annotations)) return true;
                    std::erase_if(variant.struct_fields, [&](const auto& field) { return !active(field.annotations); });
                    return false;
                });
            }
            return true;
        }, decl.kind);
    }

    void register_schema(const StructDecl& st, const std::string& package) {
        const auto* a = find_annotation(st.annotations, "annotation");
        if (!a) return;
        const auto* targets = annotation_argument(ast_, *a, "targets");
        const auto* repeatable = annotation_argument(ast_, *a, "repeatable");
        const auto* repeat = repeatable ? std::get_if<BoolExpr>(&repeatable->kind) : nullptr;
        unsigned mask = 0;
        bool valid = targets && (!repeatable || repeat) && st.type_params.empty() &&
            !find_annotation(st.annotations, "unique") && !find_annotation(st.annotations, "view");
        for (const auto& arg : a->arguments) {
            if (arg.name != "targets" && arg.name != "repeatable") valid = false;
        }
        if (targets) {
            const auto add_target = [&](const ExprNode* target) {
                const unsigned bit = annotation_target(annotation_word(target));
                valid &= bit != 0;
                mask |= bit;
            };
            if (const auto* list = std::get_if<ArrayLitExpr>(&targets->kind)) {
                for (auto id : list->elems) add_target(&ast_.exprs.get(id.index));
            } else {
                add_target(targets);
            }
        }
        if (!valid || !mask || std::ranges::find(annotation_registry, st.name, &AnnotationSpec::name) !=
                std::end(annotation_registry)) {
            diag_.error("E0804", a->span, "annotation schema requires a pure struct and valid targets");
            return;
        }
        const auto name = qualified(package, st.name);
        if (!schemas_.emplace(name, UserSchema{&st, mask, repeat && repeat->value, package, name}).second) {
            diag_.error("E0804", a->span, "duplicate annotation schema `" + st.name + "`");
        }
    }

    bool constant_matches(const TypeNode& type, ExprId id, const std::string& package, unsigned depth = 0) const {
        if (depth > 64 || !id.valid()) return false;
        const auto& expr = ast_.exprs.get(id.index);
        if (const auto* named = std::get_if<NamedType>(&type.kind); named && !named->path.empty()) {
            const auto& name = named->path.back();
            const auto numeric = [](std::string_view type_name) {
                return type_name == "usize" || type_name == "isize" || type_name == "i8" || type_name == "i16" ||
                    type_name == "i32" || type_name == "i64" || type_name == "i128" || type_name == "u8" ||
                    type_name == "u16" || type_name == "u32" || type_name == "u64" || type_name == "u128";
            };
            if (name == "char" && std::holds_alternative<CharExpr>(expr.kind)) return true;
            if (name == "String" && annotation_text(&expr)) return true;
            if (name == "bool" && std::holds_alternative<BoolExpr>(expr.kind)) return true;
            if ((name == "f32" || name == "f64") && std::holds_alternative<FloatExpr>(expr.kind)) return true;
            if (numeric(name)) {
                const auto* unary = std::get_if<UnaryExpr>(&expr.kind);
                bool negative = unary && unary->op == TokenKind::Minus;
                auto magnitude = unsigned_argument(negative ? &ast_.exprs.get(unary->operand.index) : &expr);
                if (!magnitude) {
                    const auto evaluated = evaluate_(id, package);
                    if (evaluated) if (const auto* integer = std::get_if<int64_t>(&*evaluated)) {
                        negative = *integer < 0;
                        const auto bits = static_cast<uint64_t>(*integer);
                        magnitude = negative ? uint64_t{0} - bits : bits;
                    }
                }
                const bool signed_type = name.front() == 'i';
                const unsigned width = name.ends_with("size") ? config_.pointer_width :
                    static_cast<unsigned>(std::stoi(name.substr(1)));
                if (!magnitude || (negative && !signed_type)) return false;
                if (width > 64) return true;
                if (!signed_type) return width == 64 || *magnitude < (uint64_t{1} << width);
                const uint64_t boundary = uint64_t{1} << (width - 1);
                return negative ? *magnitude <= boundary : *magnitude < boundary;
            }
            if (name == "f32" || name == "f64" || name == "String" || name == "bool") {
                const auto value = evaluate_(id, package);
                if (!value) return false;
                if (name == "String") return std::holds_alternative<std::string>(*value);
                if (name == "bool") return std::holds_alternative<bool>(*value);
                return std::holds_alternative<double>(*value) || std::holds_alternative<int64_t>(*value);
            }
            if (const auto* literal = std::get_if<StructLitExpr>(&expr.kind);
                literal && !literal->path.empty() && literal->path.back() == name && !literal->spread_base.valid()) {
                const auto actual = structures_.find(qualified(package, name));
                if (actual == structures_.end() || !actual->second->type_params.empty() ||
                    find_annotation(actual->second->annotations, "unique") ||
                    find_annotation(actual->second->annotations, "view")) return false;
                std::unordered_set<std::string> assigned;
                for (const auto& field : literal->fields) {
                    const auto& fields = actual->second->fields;
                    const auto member = std::ranges::find(fields, field.name, &FieldDecl::name);
                    if (member == fields.end() || !assigned.insert(field.name).second ||
                        !constant_matches(ast_.types.get(member->type.index), field.value, package, depth + 1)) return false;
                }
                return std::ranges::all_of(actual->second->fields, [&](const auto& field) {
                    return assigned.contains(field.name) ||
                        constant_matches(ast_.types.get(field.type.index), field.default_value, package, depth + 1);
                });
            }
        } else if (const auto* slice = std::get_if<SliceType>(&type.kind); slice && !slice->is_mut) {
            if (const auto* array = std::get_if<ArrayLitExpr>(&expr.kind)) {
                return std::ranges::all_of(array->elems, [&](ExprId elem) {
                    return constant_matches(ast_.types.get(slice->elem.index), elem, package, depth + 1);
                });
            }
        }
        return false;
    }

    void validate_construction(const Annotation& a, const UserSchema& schema, const std::string& package) {
        const auto& fields = schema.decl->fields;
        std::vector<bool> initialized(fields.size());
        size_t position = 0;
        for (const auto& arg : a.arguments) {
            size_t index = position;
            if (!arg.name.empty()) {
                index = static_cast<size_t>(std::ranges::find(fields, arg.name, &FieldDecl::name) - fields.begin());
            } else {
                while (index < initialized.size() && initialized[index]) ++index;
                position = index + 1;
            }
            if (index >= fields.size() || initialized[index] ||
                !constant_matches(ast_.types.get(fields[index].type.index), arg.value, package)) {
                diag_.error("E0803", a.span, "invalid field construction for annotation @" + a.name);
                return;
            }
            initialized[index] = true;
        }
        for (size_t i = 0; i < fields.size(); ++i) {
            if (!initialized[i] && (!fields[i].default_value.valid() ||
                    !constant_matches(ast_.types.get(fields[i].type.index), fields[i].default_value, schema.package))) {
                diag_.error("E0803", a.span, "missing annotation argument `" + fields[i].name + "`");
            }
        }
    }

    std::string_view rule(const Annotation& a) const {
        return policy_rule(ast_, a);
    }

    Bans forbidden(const std::vector<Annotation>& annotations, Bans bans) const {
        for (const auto& a : annotations) {
            if (a.name == "forbid") bans.emplace(rule(a));
        }
        return bans;
    }

    void validate_builtin(const Annotation& a, unsigned target, const Bans& bans) {
        const auto* first = annotation_argument(ast_, a);
        const auto word = annotation_word(first);
        if (a.name == "cfg" || a.name == "annotation") return;
        if (a.name == "preview") {
            const auto feature = annotation_string(first);
            if (a.arguments.size() != 1 || !feature || !config_.enabled_previews.contains(std::string(*feature))) {
                diag_.error("E0809", a.span, "preview feature is not enabled" +
                    (feature ? ": " + std::string(*feature) : std::string{}));
            }
        } else if (a.name == "effects_of") {
            if (effects_of_parameter(ast_, a).empty())
                diag_.error("E0914", a.span, "`@effects_of` requires one callable parameter name");
        } else if (a.name == "repr") {
            const std::string_view mode = a.arguments.empty() && a.args.size() == 1 ? a.args.front() : word;
            if ((target == StructTarget && mode != "c" && mode != "packed" && mode != "transparent") ||
                (target == EnumTarget && mode != "c" && mode != "u8" && mode != "u16" &&
                    mode != "u32" && mode != "u64" && mode != "i32") || a.args.size() != 1) {
                diag_.error("E0815", a.span, "invalid representation for this type");
            }
        } else if (a.name == "align") {
            const auto align = unsigned_argument(first);
            if (a.arguments.size() != 1 || !align || *align > 4096 || !std::has_single_bit(*align)) {
                diag_.error("E0816", a.span, "alignment must be a power of two in 1..4096");
            }
        } else if (a.name == "export") {
            bool valid = true;
            bool positional = false;
            bool named_symbol = false;
            bool named_name = false;
            for (const auto& arg : a.arguments) {
                const auto* value = &ast_.exprs.get(arg.value.index);
                if (arg.name.empty()) {
                    const auto symbol = annotation_string(value);
                    if (positional || !symbol || !valid_export_symbol(*symbol)) valid = false;
                    positional = true;
                } else if (arg.name == "abi") {
                    valid = annotation_word(value) == "c" || annotation_string(value) == "c";
                } else if (arg.name == "symbol" || arg.name == "name") {
                    const auto symbol = annotation_string(value);
                    if (!symbol || !valid_export_symbol(*symbol)) valid = false;
                    named_symbol |= arg.name == "symbol";
                    named_name |= arg.name == "name";
                } else {
                    valid = false;
                }
                if (!valid) break;
            }
            if (named_symbol && named_name) valid = false;
            if (positional && (named_symbol || named_name)) valid = false;
            if (!valid) {
                diag_.error("E0817", a.span, "export requires C ABI and a valid symbol name");
            }
        } else if (a.name == "inline") {
            if (!a.arguments.empty() && (a.arguments.size() != 1 ||
                    (word != "hint" && word != "always" && word != "never"))) {
                diag_.error("E0803", a.span, "inline mode must be .hint, .always, or .never");
            }
        } else if (a.name == "allow" || a.name == "deny" || a.name == "forbid") {
            const auto name = rule(a);
            if (name.starts_with("E") && name.size() == 5 &&
                std::ranges::all_of(name.substr(1), [](char c) { return c >= '0' && c <= '9'; })) {
                diag_.error("E0807", a.span, "policy cannot govern hard language error " + std::string(name));
            } else if (name != "must_use" && name != "deprecated") {
                diag_.error("E0808", a.span, "unknown policy rule `" + std::string(name) + "`");
            } else if (a.name == "allow") {
                const auto reason = annotation_text(annotation_argument(ast_, a, "reason"));
                if (!reason || reason->find_first_not_of(" \t\r\n") == std::string_view::npos) {
                    diag_.error("E0805", a.span, "@allow requires a nonblank reason");
                }
                if (bans.contains(std::string(name))) {
                    diag_.error("E0806", a.span, "cannot allow forbidden rule `" + std::string(name) + "`");
                }
            }
            for (const auto& argument : a.arguments) {
                if ((!argument.name.empty() && (a.name != "allow" || argument.name != "reason")) ||
                    (argument.name.empty() && &argument != &a.arguments.front())) {
                    diag_.error("E0803", a.span, "invalid policy annotation arguments");
                    break;
                }
            }
        } else if (a.name == "must_use") {
            if (a.arguments.size() != 1 || !annotation_text(first))
                diag_.error("E0803", a.span, "@must_use requires a reason string");
        } else if (a.name == "deprecated") {
            for (const auto& arg : a.arguments) {
                if ((arg.name != "since" && arg.name != "note" && arg.name != "replace_with") ||
                    !annotation_text(&ast_.exprs.get(arg.value.index))) {
                    diag_.error("E0803", a.span, "@deprecated accepts since, note, and replace_with strings");
                    break;
                }
            }
        } else if (a.name == "derive") {
            if (a.arguments.empty()) diag_.error("E0827", a.span, "@derive requires a recipe name");
            for (const auto& arg : a.arguments) {
                const auto recipe = annotation_word(&ast_.exprs.get(arg.value.index));
                if (recipe == "copy_from") {
                    diag_.error("E0827", a.span, "`@derive(copy_from)` was removed in the v1.0 kernel");
                } else if (recipe == "Cli") {
                    diag_.error("E0827", a.span, "`@derive(Cli)` was removed in the v1.0 kernel");
                } else if (recipe != "Debug" && recipe != "Eq") {
                    diag_.error("E0827", a.span, "unknown derive recipe `" + std::string(recipe) + "`");
                }
            }
        } else if (a.name != "validate" && a.name != "invariant" && a.name != "error" && !a.arguments.empty()) {
            diag_.error("E0803", a.span, "annotation @" + a.name + " takes no arguments");
        }
    }

    const UserSchema* lookup_schema(const std::string& name, const std::string& package) const {
        if (const auto local = schemas_.find(package.empty() ? name : package + "." + name);
            local != schemas_.end()) return &local->second;
        if (const auto qualified = schemas_.find(name); qualified != schemas_.end() &&
            (qualified->second.package == package || qualified->second.decl->is_pub)) return &qualified->second;
        const std::string suffix = "." + name;
        const UserSchema* result = nullptr;
        for (const auto& [path, schema] : schemas_) {
            if (!schema.decl->is_pub || !path.ends_with(suffix)) continue;
            if (result) return nullptr;
            result = &schema;
        }
        return result;
    }

    void validate(const std::vector<Annotation>& annotations, unsigned target,
                  const Bans& bans, const std::string& package = {}) {
        std::unordered_set<std::string_view> seen;
        const auto scope_bans = forbidden(annotations, bans);
        for (const auto& a : annotations) {
            const auto builtin = std::ranges::find(annotation_registry, a.name, &AnnotationSpec::name);
            const auto* schema = lookup_schema(a.name, package);
            if (builtin == std::end(annotation_registry) && !schema) {
                const bool suspended = a.name == "unroll" || a.name == "simd" ||
                    a.name == "prefetch" || a.name == "multiversion";
                diag_.error("E0800", a.span, suspended
                    ? "annotation @" + a.name + " is suspended in the v1.0 kernel"
                    : "unknown annotation @" + a.name);
                continue;
            }
            const bool intrinsic = builtin != std::end(annotation_registry);
            const unsigned targets = intrinsic ? builtin->targets : schema->targets;
            if (!(targets & target)) {
                diag_.error("E0801", a.span, "annotation @" + a.name + " is invalid on this target");
                continue;
            }
            const bool repeatable = intrinsic ? builtin->repeatable : schema->repeatable;
            const std::string_view key = intrinsic && !builtin->conflict_group.empty() ?
                builtin->conflict_group : intrinsic ? std::string_view(a.name) : std::string_view(schema->qualified_name);
            if (!repeatable && !seen.insert(key).second) {
                diag_.error("E0802", a.span, "duplicate or conflicting annotation @" + a.name);
                continue;
            }
            if (intrinsic) {
                std::unordered_set<std::string_view> labels;
                for (const auto& arg : a.arguments) {
                    if (!arg.name.empty() && !labels.insert(arg.name).second) {
                        diag_.error("E0803", a.span, "duplicate annotation argument `" + arg.name + "`");
                    }
                }
                validate_builtin(a, target, scope_bans);
            } else {
                validate_construction(a, *schema, package);
            }
        }
    }

    void validate_expr(ExprId id, const Bans& bans, const std::string& package) {
        if (!id.valid() || fold_(id, package)) return;
        const auto visit = [&](ExprId child) { validate_expr(child, bans, package); };
        std::visit([&](const auto& e) {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, BlockExpr>) {
                for (auto stmt : e.stmts) validate_stmt(stmt, bans, package);
                visit(e.tail);
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                visit(e.scrutinee);
                for (const auto& arm : e.arms) { visit(arm.guard); visit(arm.body); }
            } else if constexpr (std::is_same_v<T, SelectExpr>) {
                for (const auto& arm : e.arms) { visit(arm.operand); visit(arm.payload); visit(arm.body); }
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                for (const auto& binding : e.bindings) visit(binding.value);
                visit(e.body);
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                visit(e.callee);
                // The explicit comptime marker on a reflection target is type
                // syntax. The VM and checker validate it with their type tables.
                for (size_t i = is_fields_call(ast_, e.callee) ? 1 : 0; i < e.args.size(); ++i)
                    visit(e.args[i]);
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                visit(e.spread_base);
                for (const auto& field : e.fields) visit(field.value);
            } else {
                if constexpr (requires { e.operand; }) visit(e.operand);
                if constexpr (requires { e.manager; }) visit(e.manager);
                if constexpr (requires { e.condition; }) visit(e.condition);
                if constexpr (requires { e.cond; }) visit(e.cond);
                if constexpr (requires { e.lhs; }) visit(e.lhs);
                if constexpr (requires { e.rhs; }) visit(e.rhs);
                if constexpr (requires { e.expr; }) visit(e.expr);
                if constexpr (requires { e.callee; }) visit(e.callee);
                if constexpr (requires { e.args; }) for (auto child : e.args) visit(child);
                if constexpr (requires { e.base; }) visit(e.base);
                if constexpr (requires { e.index; }) visit(e.index);
                if constexpr (requires { e.elems; }) for (auto child : e.elems) visit(child);
                if constexpr (requires { e.holes; }) for (const auto& hole : e.holes) visit(hole.expr);
                if constexpr (requires { e.body; }) visit(e.body);
                if constexpr (requires { e.handler; }) visit(e.handler);
                if constexpr (requires { e.scrutinee; }) visit(e.scrutinee);
                if constexpr (requires { e.then_branch; }) { visit(e.then_branch); visit(e.else_branch); }
            }
        }, ast_.exprs.get(id.index).kind);
    }

    void validate_stmt(StmtId id, const Bans& bans, const std::string& package) {
        const auto& stmt = ast_.stmts.get(id.index);
        validate(stmt.annotations, std::holds_alternative<ReturnStmt>(stmt.kind) ?
            ReturnTarget : StatementTarget, bans, package);
        const auto scoped = forbidden(stmt.annotations, bans);
        const auto visit = [&](ExprId child) { validate_expr(child, scoped, package); };
        std::visit([&](const auto& s) {
            if constexpr (requires { s.init; }) visit(s.init);
            if constexpr (requires { s.target; }) visit(s.target);
            if constexpr (requires { s.value; }) visit(s.value);
            if constexpr (requires { s.expr; }) visit(s.expr);
            if constexpr (requires { s.cond; }) visit(s.cond);
            if constexpr (requires { s.iter; }) visit(s.iter);
            if constexpr (requires { s.body; }) visit(s.body);
        }, stmt.kind);
    }

    void validate_decl(DeclId id, const Bans& bans, const std::string& parent_package = {}) {
        const auto& decl = ast_.decls.get(id.index);
        const auto& package = decl.package_name.empty() ? parent_package : decl.package_name;
        std::visit([&](const auto& node) {
            using T = std::decay_t<decltype(node)>;
            validate(node.annotations, declaration_target<T>(), bans, package);
            const auto scope = forbidden(node.annotations, bans);
            if constexpr (requires { node.fields; }) {
                for (const auto& field : node.fields) validate(field.annotations, FieldTarget, scope, package);
            }
            if constexpr (requires { node.variants; }) {
                for (const auto& variant : node.variants) {
                    validate(variant.annotations, VariantTarget, scope, package);
                    for (const auto& field : variant.struct_fields) validate(field.annotations, FieldTarget, scope, package);
                }
            }
            if constexpr (requires { node.methods; }) {
                for (auto method : node.methods) validate_decl(method, scope, package);
            }
            if constexpr (requires { node.body; }) validate_expr(node.body, scope, package);
            if constexpr (requires { node.binding; }) validate_expr(node.binding.init, scope, package);
        }, decl.kind);
    }
};

}  // namespace
}  // namespace keel::comptime
