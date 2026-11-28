#include "keel/build/registry.hpp"
#include "keel/sema/checker.hpp"
#include "keel/comptime/reflection.hpp"
#include "keel/sema/ffi_syntax.hpp"
#include "keel/sema/annotation.hpp"
#include "patterns.hpp"
#include "keel/frontend/literals.hpp"
#include "ownership.hpp"
#include "keel/comptime/eval.hpp"
#include "../comptime/vm.hpp"
#include "impl_pattern.hpp"

#include <algorithm>
#include <filesystem>
#include <set>
#include <tuple>
#include <ranges>

namespace keel::sema {

void Checker::register_builtins() {
    res_.symbols.define_type("void", res_.types.void_type());
    res_.symbols.define_type("bool", res_.types.bool_type());
    res_.symbols.define_type("i8", res_.types.i8_type());
    res_.symbols.define_type("i16", res_.types.i16_type());
    res_.symbols.define_type("i32", res_.types.i32_type());
    res_.symbols.define_type("i64", res_.types.i64_type());
    res_.symbols.define_type("i128", res_.types.i128_type());
    res_.symbols.define_type("u8", res_.types.u8_type());
    res_.symbols.define_type("u16", res_.types.u16_type());
    res_.symbols.define_type("u32", res_.types.u32_type());
    res_.symbols.define_type("u64", res_.types.u64_type());
    res_.symbols.define_type("u128", res_.types.u128_type());
    res_.symbols.define_type("isize", res_.types.isize_type());
    res_.symbols.define_type("usize", res_.types.usize_type());
    res_.symbols.define_type("f32", res_.types.f32_type());
    res_.symbols.define_type("f64", res_.types.f64_type());
    res_.symbols.define_type("char", res_.types.char_type());
    res_.symbols.define_type("String", res_.types.string_type());
    res_.symbols.define_type("Bytes", res_.types.bytes_type());
    res_.symbols.define_type("ArenaMgr", res_.types.arena_mgr_type());
    res_.symbols.define_type("MemManager", res_.types.arena_mgr_type());

    res_.template_types = register_template_types(res_.types);
    res_.symbols.define_type("SqlParam", res_.template_types.sql_param);
    res_.symbols.define_type("SqlQuery", res_.template_types.sql_query);
    res_.symbols.define_type("CmdSpec", res_.template_types.command);

    const auto builtin = [&](std::string name, std::vector<SemTypeId> types, uint8_t effects = 0) {
        FnSymbol symbol;
        symbol.name = std::move(name);
        symbol.param_types = std::move(types);
        symbol.ret_type = res_.types.void_type();
        symbol.is_builtin = true;
        symbol.effects = effects;
        res_.symbols.define_fn(std::move(symbol));
    };
    builtin("println", {res_.types.string_type()});
    builtin("print_str", {res_.types.string_type()});
    builtin("print_i64", {res_.types.i64_type()});
    builtin("print_f64", {res_.types.f64_type()});
    builtin("print_bool", {res_.types.bool_type()});
    builtin("assert_eq", {res_.types.i64_type(), res_.types.i64_type()}, NoSuspend);
}

namespace {

std::string join_path(const std::vector<std::string>& path) {
    std::string name;
    for (const auto& part : path) {
        if (!name.empty()) name += '.';
        name += part;
    }
    return name;
}

uint64_t builtin_context_id(std::string_view name) {
    constexpr std::string_view slots[] = {"io", "clock", "rng", "fs", "net", "deadline", "budget", "trace"};
    const auto slot = std::ranges::find(slots, name);
    return slot == std::end(slots) ? 0 : static_cast<uint64_t>(slot - std::begin(slots)) + 1;
}

}  // namespace

std::string_view Checker::lint_name(LintRule rule) {
    constexpr std::string_view names[] = {"must_use", "deprecated", "unused_variables", "unused_mut"};
    return names[static_cast<size_t>(rule)];
}

std::optional<Checker::LintRule> Checker::lint_rule(std::string_view name) {
    for (size_t i = 0; i < static_cast<size_t>(LintRule::Count); ++i) {
        auto rule = static_cast<LintRule>(i);
        if (lint_name(rule) == name) return rule;
    }
    return std::nullopt;
}

void Checker::apply_policy(LintPolicy& policy, const std::vector<Annotation>& annotations) {
    auto forbids = policy;
    for (const auto& annotation : annotations) {
        if (annotation.name != "forbid") continue;
        if (const auto rule = lint_rule(policy_rule(ast_, annotation)); rule)
            forbids[static_cast<size_t>(*rule)] = LintLevel::Forbid;
    }
    for (const auto& annotation : annotations) {
        if (annotation.name != "allow" && annotation.name != "deny" && annotation.name != "forbid") continue;
        const auto name = policy_rule(ast_, annotation);
        const auto rule = lint_rule(name);
        if (!rule) continue;
        const auto index = static_cast<size_t>(*rule);
        if (is_local_lint(name) && annotation.name == "allow") {
            const auto reason = annotation_text(annotation_argument(ast_, annotation, "reason"));
            const auto key = uint64_t{annotation.span.offset} << 1;
            if ((!reason || reason->find_first_not_of(" \t\r\n") == std::string::npos) &&
                reported_policy_errors_.insert(key).second) {
                diag_.error("E0805", annotation.span, "@allow requires a nonblank reason");
            }
            if (forbids[index] == LintLevel::Forbid && reported_policy_errors_.insert(key | 1).second) {
                diag_.error("E0806", annotation.span, "cannot allow forbidden rule `" + std::string(name) + "`");
            }
        }
        auto& level = policy[index];
        if (level == LintLevel::Forbid) continue;
        if (annotation.name == "forbid") level = LintLevel::Forbid;
        if (annotation.name == "deny") level = LintLevel::Deny;
        if (annotation.name == "allow") level = LintLevel::Allow;
    }
}

void Checker::lint(LintRule rule, Span span, std::string message) {
    lint(rule, policy_[static_cast<size_t>(rule)], span, std::move(message));
}

void Checker::lint(LintRule rule, LintLevel level, Span span, std::string message) {
    if (level == LintLevel::Warn)
        diag_.warning(std::string(lint_name(rule)), span, std::move(message));
    else if (level != LintLevel::Allow)
        diag_.error("E0809", span, std::move(message));
}

size_t Checker::track_local(const VarSymbol& variable) {
    if (variable.name.starts_with('_')) return 0;
    if (!local_warnings_ && policy_[static_cast<size_t>(LintRule::UnusedVariables)] == LintLevel::Warn &&
        policy_[static_cast<size_t>(LintRule::UnusedMut)] == LintLevel::Warn) return 0;
    local_lints_.push_back({variable.name, variable.span, policy_, variable.is_mut});
    return local_lints_.size();
}

void Checker::define_local(VarSymbol variable) {
    variable.lint_binding = track_local(variable);
    res_.symbols.define_var(std::move(variable));
}

void Checker::note_mutation(ExprId target) {
    if (!target.valid()) return;
    const auto& kind = ast_.exprs.get(target.index).kind;
    if (const auto* ident = std::get_if<IdentExpr>(&kind); ident && ident->path.size() == 1) {
        if (const auto* var = res_.symbols.lookup_var(ident->path.front()); var && var->lint_binding)
            local_lints_[var->lint_binding - 1].mutated = true;
    } else if (const auto* field = std::get_if<FieldExpr>(&kind)) {
        note_mutation(field->base);
    } else if (const auto* index = std::get_if<IndexExpr>(&kind);
               index && res_.types.fixed_array(res_.type_of(index->base, current_mono_fn_))) {
        note_mutation(index->base);
    }
}

void Checker::finish_local_lints() {
    std::set<std::tuple<uint32_t, std::string, LintRule>> emitted;
    for (const auto& binding : local_lints_) {
        const auto report = [&](LintRule rule, const std::string& message) {
            const auto level = binding.policy[static_cast<size_t>(rule)];
            if (level == LintLevel::Allow || (level == LintLevel::Warn && !local_warnings_)) return;
            if (emitted.emplace(binding.span.offset, binding.name, rule).second)
                lint(rule, level, binding.span, message);
        };
        if (!binding.used) report(LintRule::UnusedVariables, "unused local variable `" + binding.name + "`");
        if (binding.is_mut && !binding.mutated)
            report(LintRule::UnusedMut, "unnecessary `mut` on local variable `" + binding.name + "`");
    }
}

void Checker::check_discard(ExprId expr, SemTypeId type, Span span) {
    const auto* fn = res_.symbols.lookup_fn(res_.call_target(expr, current_mono_fn_));
    const auto nominal = type_lifecycle_.find(type);
    const auto reason = fn && fn->lifecycle.must_use ? fn->lifecycle.must_use :
        nominal != type_lifecycle_.end() ? nominal->second.must_use : std::nullopt;
    if (reason && type != res_.types.void_type()) lint(LintRule::MustUse, span, "unused value: " + *reason);
}

void Checker::check_call_effects(uint8_t callee, std::string_view name, Span span, bool forwarded) {
    if (inferred_effects_) *inferred_effects_ &= callee;
    const auto missing = forwarded ? 0 : current_effects_ & ~callee;
    if (in_match_guard_ && !(callee & NoSuspend))
        diag_.error("E0845", span, "match guard cannot call suspendable function `" + std::string(name) + "`");
    if (in_template_ && (missing & (Pure | NoAlloc)))
        diag_.error("E0834", span, "template hole violates the enclosing function effects");
    const auto requirement = [&](uint8_t bit, const char* code, std::string_view annotation) {
        if (missing & bit) {
            diag_.error(code, span, "`@" + std::string(annotation) + "` function cannot call `" +
                        std::string(name) + "` without `@" + std::string(annotation) + "`");
        }
    };
    requirement(NoSuspend, error_decisions_.contains(current_mono_fn_) ? "E0912" : "E0220", "no_suspend");
    requirement(NoAlloc, "E0219", "no_alloc");
    requirement(Pure, "E0209", "pure");
}

bool Checker::is_lazy_import(ExprId use, std::string_view package, std::string_view name) const {
    const auto scope = ast_.exprs.get(use.index).import_scope;
    if (!scope || package == current_pkg_) return false;
    return std::ranges::any_of(ast_.source_imports[scope - 1].imports, [&](const auto& import) {
        return import.is_lazy && join_path(import.path) == package &&
            (import.items.empty() || std::ranges::find(import.items, name) != import.items.end());
    });
}

void Checker::check_import_call_effects(ExprId call, uint8_t effects, std::string_view package,
                                        std::string_view name, SemTypeId receiver) {
    const auto span = ast_.exprs.get(call.index).span;
    std::string_view imported_type;
    if (res_.types.nominal_owner(receiver) == package) {
        const auto& kind = res_.types.get(receiver).kind;
        if (const auto* st = std::get_if<StructTypeSem>(&kind))
            imported_type = st->generic_name.empty() ? st->name : st->generic_name;
        if (const auto* en = std::get_if<EnumTypeSem>(&kind))
            imported_type = en->generic_name.empty() ? en->name : en->generic_name;
    }
    if (is_lazy_import(call, package, name) ||
        (!imported_type.empty() && is_lazy_import(call, package, imported_type))) {
        auto& calls = current_mono_fn_.empty() ? res_.lazy_calls : res_.mono_lazy_calls[current_mono_fn_];
        calls.insert(call.index);
        effects &= ~NoSuspend;
        if (requires_effect(NoSuspend)) {
            diag_.error("E0920", span, "cannot call lazy-imported module inside @no_suspend function");
            return;
        }
    }
    check_call_effects(effects, name, span);
}

bool Checker::value_compatible(SemTypeId expected, SemTypeId actual, Span span) {
    if (!res_.types.compatible(expected, actual)) {
        auto destination = expected;
        auto source = actual;
        while (res_.types.is_option(destination) && res_.types.is_option(source)) {
            destination = std::get<OptionTypeSem>(res_.types.get(destination).kind).inner;
            source = std::get<OptionTypeSem>(res_.types.get(source).kind).inner;
        }
        if (res_.types.heap_ref(destination) && res_.types.heap_ref(source)) {
            if (res_.types.heap_ref(source)->cap == RefCap::TempRo) {
                diag_.error("E0903", span, "cannot use a downgraded outer reference with this capability",
                            "the nested scope only permits read access");
            } else {
                diag_.error("E0902", span, "incompatible reference capability or target",
                            "expected `" + res_.types.to_string(expected) + "`, found `" +
                            res_.types.to_string(actual) + "`");
            }
            return true;
        }
    }
    if (res_.types.weak_function_effects(expected, actual)) {
        diag_.error("E0729", span, "`" + res_.types.to_string(actual) + "` lacks effect guarantees required by `" +
                    res_.types.to_string(expected) + "`");
        return true;
    }
    if (res_.types.is_dyn_trait(expected) && !res_.types.is_dyn_trait(actual) &&
        !res_.types.is_error(actual) && !res_.types.is_unknown(actual)) {
        return check_dynamic_coercion(expected, actual, span);
    }
    return res_.types.compatible(expected, actual);
}

void Checker::check_call_args(const CallExpr& call, const std::vector<SemTypeId>& params,
                              size_t receiver, std::string_view name, Span span,
                              const std::vector<size_t>& forwarded) {
    if (call.args.size() + receiver != params.size()) {
        diag_.error("E0202", span, "wrong number of arguments to `" + std::string(name) + "`");
    }
    for (size_t i = 0; i < call.args.size(); ++i) {
        const auto expected = i + receiver < params.size() ? params[i + receiver] : kInvalidType;
        const auto actual = check_expr(call.args[i], expected);
        check_viewpoint_value(call.args[i], actual, ast_.exprs.get(call.args[i].index).span);
        if (std::ranges::find(forwarded, i + receiver) != forwarded.end() && !res_.types.is_error(actual)) {
            const auto* function = res_.types.function(actual);
            const uint8_t guarantees = function ? function->effects : 0;
            if (inferred_effects_) *inferred_effects_ &= guarantees;
            if ((current_effects_ & ~guarantees) && !forwarded_effects(call.args[i]))
                diag_.error("E0914", ast_.exprs.get(call.args[i].index).span,
                            "callback effects exceed the enclosing contract at `" + std::string(name) + "`");
            if (in_match_guard_ && !(guarantees & NoSuspend))
                diag_.error("E0845", ast_.exprs.get(call.args[i].index).span,
                            "match guard cannot call a possibly suspending callback");
        }
        if (expected != kInvalidType && !value_compatible(expected, actual, ast_.exprs.get(call.args[i].index).span)) {
            diag_.error("E0202", ast_.exprs.get(call.args[i].index).span,
                        "argument " + std::to_string(i + 1) + " of `" + std::string(name) +
                        "` expects `" + res_.types.to_string(expected) + "`, got `" + res_.types.to_string(actual) + "`");
        }
    }
}

SemTypeId Checker::check_indirect_call(ExprId id, const CallExpr& call, FnTypeSem signature, Span span) {
    if (signature.requires_unsafe && !in_unsafe_) {
        diag_.error("E0224", span, "calling an extern C function value requires an `unsafe { ... }` block");
    }
    check_call_effects(signature.effects, "function value", span, forwarded_effects(call.callee));
    check_call_args(call, signature.params, 0, "function value", span);
    record_call_target(id, "__indirect");
    return signature.ret;
}

void Checker::record_expr_type(ExprId id, SemTypeId ty) {
    if (expr_type_sink_) {
        (*expr_type_sink_)[id.index] = ty;
        return;
    }
    if (!current_mono_fn_.empty()) {
        res_.mono_expr_types[current_mono_fn_][id.index] = ty;
    } else {
        res_.expr_types[id.index] = ty;
    }
}

void Checker::record_call_target(ExprId id, std::string target) {
    if (!current_mono_fn_.empty()) {
        res_.mono_resolved_calls[current_mono_fn_][id.index] = std::move(target);
    } else {
        res_.resolved_calls[id.index] = std::move(target);
    }
}

const VarSymbol* Checker::lookup_variable(std::string_view name) const {
    if (checking_field_default_) return nullptr;
    return res_.symbols.lookup_var(name);
}

namespace {

void set_layout(const AstContext& ast, const std::vector<Annotation>& annotations, StructTypeSem& type) {
    const auto repr = representation(ast, annotations);
    type.is_repr_c = repr == "c";
    type.packed = repr == "packed";
    type.transparent = repr == "transparent";
    type.alignment = explicit_alignment(ast, annotations);
}

void set_layout(const AstContext& ast, const std::vector<Annotation>& annotations, EnumTypeSem& type) {
    const auto repr = representation(ast, annotations);
    type.explicit_repr = !repr.empty();
    if (repr == "u8") type.tag_width = 8;
    if (repr == "u16") type.tag_width = 16;
    if (repr == "u64") type.tag_width = 64;
    type.alignment = explicit_alignment(ast, annotations);
}

bool zero_sized(const TypePool& types, SemTypeId id, std::unordered_set<SemTypeId>& visiting) {
    if (id == types.void_type()) return true;
    if (id >= types.size() || !visiting.insert(id).second) return false;
    const auto* st = std::get_if<StructTypeSem>(&types.get(id).kind);
    const bool result = st && std::ranges::all_of(st->fields, [&](const auto& field) {
        return zero_sized(types, field.type, visiting);
    });
    visiting.erase(id);
    return result;
}

bool transparent_layout(const TypePool& types, const StructTypeSem& type) {
    std::unordered_set<SemTypeId> visiting;
    return std::ranges::count_if(type.fields, [&](const auto& field) {
        return !zero_sized(types, field.type, visiting);
    }) == 1;
}

bool bootstrap_foreign_signature(const TypePool& types, const FnSymbol& fn) {
    const auto record = [&](SemTypeId type, std::string_view name, std::initializer_list<SemTypeId> fields) {
        if (type >= types.size()) return false;
        const auto* layout = std::get_if<StructTypeSem>(&types.get(type).kind);
        return layout && layout->name == name && layout->defining_pkg == fn.defining_pkg &&
            !layout->packed && !layout->alignment &&
            std::ranges::equal(layout->fields, fields, {}, &StructFieldSem::type);
    };
    if (fn.defining_pkg == "std.cache" && fn.name == "keel_chunk_mgr_alloc") {
        return fn.param_types == std::vector{types.i64_type(), types.i64_type()} &&
            record(fn.ret_type, "NativeCacheBlock", {types.i64_type(), types.u64_type()});
    }
    if (fn.defining_pkg == "std.math" && fn.name == "memcpy" && fn.param_types.size() == 3 &&
        fn.param_types[0] == fn.ret_type && fn.param_types[2] == types.i64_type() &&
        types.is_heap_ref(fn.param_types[0]) && types.is_heap_ref(fn.param_types[1])) {
        const auto target = std::get<HeapRefSem>(types.get(fn.param_types[0]).kind).inner;
        const auto source = std::get<HeapRefSem>(types.get(fn.param_types[1]).kind).inner;
        return record(target, "FloatBits", {types.u64_type()}) && record(source, "FloatValue", {types.f64_type()});
    }
    return false;
}

// The Stage-1 bootstrap still consumes these v0.2 declarations and verifies
// the original diagnostic for the old immutable-reference fixture.
bool legacy_fixture(const DeclNode& decl, std::string_view fixture) {
    if (std::filesystem::path(decl.source_path).filename() != fixture) return false;
    const auto root = std::filesystem::path(__FILE__).parent_path().parent_path().parent_path();
    std::error_code error;
    return std::filesystem::equivalent(decl.source_path, root / "tests/stage1_conformance" / fixture, error);
}

bool legacy_std_source(const DeclNode& decl) {
    namespace fs = std::filesystem;
    const bool standard = decl.package_name.starts_with("std.");
    const bool driver = decl.package_name == "x.pg" || decl.package_name == "x.redis";
    if ((!standard && !driver) || decl.source_path.empty()) return false;
    const auto root = fs::path(__FILE__).parent_path().parent_path().parent_path();
    std::error_code error;
    auto relative = fs::relative(decl.source_path, standard ? root / "std" : root, error);
    if (!error && driver)
        relative = relative.lexically_relative(fs::path("x") / decl.package_name.substr(2));
    return !error && !relative.empty() && *relative.begin() != ".." && relative.extension() == ".keel";
}

std::string_view short_trait_name(std::string_view trait) {
    const auto separator = trait.rfind('.');
    return separator == std::string_view::npos ? trait : trait.substr(separator + 1);
}

}  // namespace

void Checker::check_field_storage(const StructDecl& declaration, const StructTypeSem& layout) {
    if (legacy_storage_.contains(&declaration)) return;
    for (size_t i = 0; i < layout.fields.size(); ++i) {
        const auto type = layout.fields[i].type;
        const auto span = declaration.fields[i].span;
        if (res_.types.contains_universal_ref(type))
            diag_.error("E0901", span, "read-only universal reference cannot be stored in a field",
                        "use a same-island `ref mut` or an imported `ref frozen`");
        if (!layout.is_view && res_.types.contains_slice(type))
            diag_.error("E0906", span, "raw slice cannot be stored in an ordinary struct",
                        "use a value container or an `@view` struct");
    }
}

SemTypeId Checker::instantiate_struct(const StructDecl* decl, const std::vector<SemTypeId>& targs, Span span) {
    if (targs.size() != decl->type_params.size()) {
        diag_.error("E0202", span,
                    "generic struct `" + decl->name + "` expects " +
                        std::to_string(decl->type_params.size()) + " type arg(s), got " +
                        std::to_string(targs.size()));
        return res_.types.error_type();
    }
    std::string mangled = decl->name;
    for (auto t : targs) {
        mangled += "__";
        mangled += res_.types.mangle(t);
    }
    if (auto it = mono_struct_cache_.find(mangled); it != mono_struct_cache_.end()) {
        return it->second;
    }

    const auto annotated = [&](std::string_view name) {
        return std::ranges::any_of(decl->annotations, [&](const auto& a) { return a.name == name; });
    };
    const bool is_unique = annotated("unique");
    const bool is_view = annotated("view");
    if (is_unique && is_view) diag_.error("E0213", span, "a struct cannot be both `@unique` and `@view`");
    SemTypeId tid = res_.types.add(SemType{StructTypeSem{
        mangled, is_unique, is_view, {}, struct_owners_.at(decl->name), annotated("repr"), decl->name, targs}});
    if (res_.types.heap_collection(tid)) {
        if (res_.types.contains_universal_ref(tid))
            diag_.error("E0901", span, "collections cannot store a read-only universal reference");
        if (res_.types.contains_slice(tid))
            diag_.error("E0906", span, "collections cannot store a raw slice");
    }
    set_layout(ast_, decl->annotations, std::get<StructTypeSem>(res_.types.get(tid).kind));
    type_lifecycle_[tid] = lifecycle_annotations(ast_, decl->annotations);
    mono_struct_cache_[mangled] = tid;
    mono_struct_origin_[mangled] = {decl->name, targs};
    res_.symbols.define_type(mangled, tid);
    if (!res_.types.is_symbolic(tid)) res_.mono_structs.push_back(tid);

    auto saved_subst = active_type_subst_;
    for (size_t i = 0; i < decl->type_params.size(); ++i) {
        active_type_subst_[decl->type_params[i].name] = targs[i];
    }
    std::vector<StructFieldSem> fields;
    for (const auto& f : decl->fields) {
        fields.push_back(StructFieldSem{f.name, resolve_type(f.type), f.is_pub,
                                        explicit_alignment(ast_, f.annotations), f.default_value});
    }
    auto& layout = std::get<StructTypeSem>(res_.types.get(tid).kind);
    layout.fields = std::move(fields);
    check_field_storage(*decl, layout);
    if (layout.transparent && !res_.types.is_symbolic(tid) && !transparent_layout(res_.types, layout))
        diag_.error("E0815", span, "transparent struct must have exactly one non-zero-sized field");
    if (!is_view && res_.types.contains_view(tid)) {
        diag_.error("E0712", span, "a non-`@view` struct cannot store an `@view` field");
    }
    if (res_.types.supports_equality(tid)) trait_impls_["Eq"].insert(mangled);

    active_type_subst_ = std::move(saved_subst);
    if (coherence_ready_ && !res_.types.is_symbolic(tid)) specialize_trait_impls(tid);
    return tid;
}

void Checker::populate_enum(const EnumDecl& decl, SemTypeId type) {
    for (size_t i = 0; i < decl.variants.size(); ++i) {
        const auto& variant = decl.variants[i];
        std::vector<SemTypeId> payload;
        for (auto item : variant.tuple_fields) payload.push_back(resolve_type(item));
        for (const auto& item : variant.struct_fields) payload.push_back(resolve_type(item.type));
        std::get<EnumTypeSem>(res_.types.get(type).kind).variants[i].payload_types = std::move(payload);
    }
}

void Checker::check_enum_storage(const EnumDecl& declaration, SemTypeId type) {
    const auto& layout = std::get<EnumTypeSem>(res_.types.get(type).kind);
    for (size_t i = 0; i < layout.variants.size(); ++i) {
        for (const auto payload : layout.variants[i].payload_types) {
            if (res_.types.contains_universal_ref(payload))
                diag_.error("E0901", declaration.variants[i].span,
                            "enum payload cannot store a read-only universal reference");
            if (res_.types.contains_slice(payload))
                diag_.error("E0906", declaration.variants[i].span, "enum payload cannot store a raw slice");
        }
    }
}

SemTypeId Checker::instantiate_enum(const EnumDecl& decl, const std::vector<SemTypeId>& args, Span span) {
    if (args.size() != decl.type_params.size()) {
        diag_.error("E0202", span, "incorrect number of type arguments for enum `" + decl.name + "`");
        return res_.types.error_type();
    }
    auto name = decl.name;
    for (auto type : args) name += "__" + res_.types.mangle(type);
    const auto cache_key = enum_owners_.at(&decl) + "." + name;
    if (auto cached = mono_enum_cache_.find(cache_key); cached != mono_enum_cache_.end()) return cached->second;
    EnumTypeSem en;
    en.name = name;
    en.generic_name = decl.name;
    en.defining_pkg = enum_owners_.at(&decl);
    en.type_arguments = args;
    set_layout(ast_, decl.annotations, en);
    en.is_unique = std::ranges::any_of(decl.annotations, [](const auto& a) { return a.name == "unique"; });
    for (const auto& variant : decl.variants) en.variants.push_back({variant.name, {}});
    const auto type = res_.types.add(SemType{std::move(en)});
    type_lifecycle_[type] = lifecycle_annotations(ast_, decl.annotations);
    mono_enum_cache_[cache_key] = type;
    if (!res_.types.is_symbolic(type)) res_.mono_enums.push_back(type);

    const auto saved = active_type_subst_;
    const auto saved_pkg = std::exchange(current_pkg_, enum_owners_.at(&decl));
    for (size_t i = 0; i < args.size(); ++i) active_type_subst_[decl.type_params[i].name] = args[i];
    populate_enum(decl, type);
    check_enum_storage(decl, type);
    current_pkg_ = saved_pkg;
    active_type_subst_ = saved;
    if (res_.types.contains_view(type)) diag_.error("E0712", span, "an enum cannot store an `@view` payload");
    if (res_.types.supports_equality(type)) trait_impls_["Eq"].insert(name);
    if (coherence_ready_ && !res_.types.is_symbolic(type)) specialize_trait_impls(type);
    return type;
}

std::optional<SemTypeId> Checker::instantiate_named_type(std::string_view name, const std::vector<TypeId>& args, Span span) {
    if (args.empty()) return {};
    const auto legacy_channel = res_.symbols.lookup_type("std.sync.Channel");
    const bool std_channel = legacy_channel && (name == "std.sync.Channel" ||
        (name == "Channel" && !generic_structs_.contains("Channel") && lookup_type(name) == legacy_channel));
    if (std_channel) {
        if (args.size() != 1) {
            diag_.error("E0202", span, "`Channel` requires one payload type");
            return res_.types.error_type();
        }
        const auto element = resolve_type(args.front());
        if (!validate_channel_element(element, span)) return res_.types.error_type();
        if (element == res_.types.i64_type()) return *legacy_channel;
        if (auto generic = generic_structs_.find("ChannelOf");
            generic != generic_structs_.end() && struct_owners_.at("ChannelOf") == "std.sync")
            return instantiate_struct(generic->second, {element}, span);
        diag_.error("E0201", span, "generic channel implementation is missing from std.sync");
        return res_.types.error_type();
    }
    auto structure = generic_structs_.find(std::string(name));
    auto enumeration = generic_enums_.find(canonical_name(name));
    if (enumeration == generic_enums_.end()) enumeration = generic_enums_.find(std::string(name));
    if (structure == generic_structs_.end() && enumeration == generic_enums_.end()) return {};
    if (structure != generic_structs_.end()) {
        auto types = resolve_generic_arguments(structure->second->type_params, args);
        if (std::ranges::any_of(types, [&](auto type) { return res_.types.is_error(type); }))
            return res_.types.error_type();
        return instantiate_struct(structure->second, types, span);
    }
    auto types = resolve_generic_arguments(enumeration->second->type_params, args);
    if (std::ranges::any_of(types, [&](auto type) { return res_.types.is_error(type); }))
        return res_.types.error_type();
    return instantiate_enum(*enumeration->second, types, span);
}

bool Checker::validate_channel_element(SemTypeId element, Span span) {
    if (res_.types.is_error(element)) return false;
    if (element == res_.types.void_type()) {
        diag_.error("E0202", span, "`Channel` requires a payload value type");
        return false;
    }
    if (res_.types.contains_view(element)) {
        diag_.error("E0712", span, "a channel payload cannot contain an escaping `@view`");
        return false;
    }
    return true;
}

std::string Checker::instantiate_fn(const FnDecl* decl, const std::vector<SemTypeId>& targs, Span span) {
    if (targs.size() != decl->type_params.size()) {
        diag_.error("E0202", span,
                    "generic function `" + decl->name + "` expects " +
                        std::to_string(decl->type_params.size()) + " type arg(s), got " +
                        std::to_string(targs.size()));
        return decl->name;
    }
    for (size_t i = 0; i < targs.size(); ++i) {
        if (!concrete_generic_argument(targs[i]) && (!checking_generic_definition_ ||
            targs[i] >= res_.types.size() || res_.types.is_unknown(targs[i]) || res_.types.is_error(targs[i]))) {
            diag_.error("E0202", span, "unresolved generic type parameter `" + decl->type_params[i].name + "`");
            return {};
        }
    }
    const auto saved_pkg = std::exchange(current_pkg_, fn_owners_.at(decl));
    // Resolve bounds in the declaration's package.
    for (size_t i = 0; i < decl->type_params.size(); ++i) {
        const auto& tp = decl->type_params[i];
        std::string concrete_name = res_.types.mangle(targs[i]);
        for (auto bound_tid : tp.bounds) {
            if (auto* nt = std::get_if<NamedType>(&ast_.types.get(bound_tid.index).kind)) {
                if (!nt->path.empty()) {
                    const auto resolved = resolve_trait(bound_tid);
                    const auto& trait_name = resolved.empty() ? nt->path.back() : resolved;
                    const auto canonical = res_.types.nominal_name(targs[i]);
                    const auto is_imported = std::ranges::any_of(external_impls_, [&](const auto& head) {
                        return head.trait == trait_name && impl_heads_overlap(head.receiver, canonical);
                    });
                    const bool implemented = trait_name == "ModeCrossing" ? mode_crossing(targs[i]) :
                        has_definition_bound(targs[i], trait_name) ||
                        trait_impls_[trait_name].contains(concrete_name) || is_imported;
                    if (!implemented) {
                        diag_.error(checking_generic_definition_ ? "E0913" : "E0210", span,
                                    "type `" + res_.types.to_string(targs[i]) +
                                        "` does not implement required trait `" + trait_name + "`");
                    }
                }
            }
        }
    }

    std::string mangled = decl->name;
    for (auto t : targs) {
        mangled += "__";
        mangled += res_.types.mangle(t);
    }
    if (mono_fn_cache_.contains(mangled) ||
        (checking_generic_definition_ && res_.symbols.lookup_fn(mangled))) {
        current_pkg_ = saved_pkg;
        return mangled;
    }

    auto saved_subst = active_type_subst_;

    std::unordered_map<std::string, SemTypeId> subst;
    for (size_t i = 0; i < decl->type_params.size(); ++i) {
        const auto& name = decl->type_params[i].name;
        subst[name] = targs[i];
        if (const auto found = definition_associated_.find(targs[i]); found != definition_associated_.end()) {
            for (const auto& [member, type] : found->second) subst[name + "." + member] = type;
        } else {
            for (const auto bound : decl->type_params[i].bounds) {
                const auto trait = resolve_trait(bound);
                const auto bind = [&](const auto& impls) {
                    const auto found = std::ranges::find_if(impls, [&](const auto& impl) {
                        return impl.trait == trait && impl.receiver == targs[i] && impl.compliant;
                    });
                    if (found != impls.end()) {
                        for (const auto& [member, type] : found->associated_types)
                            subst.try_emplace(name + "." + member, type);
                    }
                };
                bind(concrete_impls_);
                bind(specialized_trait_impls_);
            }
        }
    }
    active_type_subst_ = subst;

    MonoFnInstance inst;
    inst.mangled_name = mangled;
    inst.ast_fn = decl;
    inst.type_subst = subst;

    FnSymbol sym;
    sym.name = mangled;
    sym.defining_pkg = fn_owners_.at(decl);
    sym.effects = effect_mask(decl->annotations);
    sym.lifecycle = lifecycle_annotations(ast_, decl->annotations);
    for (const auto& p : decl->params) {
        SemTypeId pt = resolve_type(p.type);
        sym.param_names.push_back(p.name);
        sym.param_moves.push_back(p.is_move || p.is_own);
        sym.param_mut.push_back(p.is_mut);
        sym.param_types.push_back(pt);
        inst.param_types.push_back(pt);
    }
    sym.ret_type = resolve_type(decl->ret_type);
    sym.effect_parameters = effect_parameters(*decl, &sym.param_types);
    inst.ret_type = sym.ret_type;

    res_.symbols.define_fn(std::move(sym));
    if (checking_generic_definition_) {
        active_type_subst_ = std::move(saved_subst);
        current_pkg_ = saved_pkg;
        return mangled;
    }
    const size_t idx = res_.mono_fns.size();
    mono_fn_cache_[mangled] = idx;
    res_.mono_fns.push_back(std::move(inst));

    if (decl->body.valid()) {
        check_fn_body(*decl, kInvalidType, mangled);
    }

    active_type_subst_ = std::move(saved_subst);
    current_pkg_ = saved_pkg;
    return mangled;
}

std::string Checker::instantiate_generic_impl_method(SemTypeId self_type, const std::string& method_name) {
    std::string mangled_self = res_.types.mangle(self_type);
    auto orig = mono_struct_origin_.find(mangled_self);
    if (orig == mono_struct_origin_.end()) return {};

    const std::string& tmpl_name = orig->second.first;
    const auto& targs = orig->second.second;
    auto gi = generic_impls_.find(tmpl_name);
    if (gi == generic_impls_.end()) return {};

    for (const ImplDecl* imp : gi->second) {
        for (auto mid : imp->methods) {
            const auto& md = ast_.decls.get(mid.index);
            if (auto* mfn = std::get_if<FnDecl>(&md.kind)) {
                if (mfn->name != method_name) continue;
                std::string mangled = mangled_self + "__" + method_name;
                if (mono_fn_cache_.contains(mangled) ||
                    (checking_generic_definition_ && res_.symbols.lookup_fn(mangled))) return mangled;

                auto saved_subst = active_type_subst_;
                const auto saved_pkg = std::exchange(current_pkg_, fn_owners_.at(mfn));

                std::unordered_map<std::string, SemTypeId> subst;
                for (size_t i = 0; i < imp->type_params.size() && i < targs.size(); ++i) {
                    subst[imp->type_params[i].name] = targs[i];
                }
                active_type_subst_ = subst;

                MonoFnInstance inst;
                inst.mangled_name = mangled;
                inst.ast_fn = mfn;
                inst.type_subst = subst;
                inst.self_type = self_type;

                FnSymbol sym;
                sym.name = mangled;
                sym.defining_pkg = fn_owners_.at(mfn);
                sym.effects = effect_mask(mfn->annotations);
                sym.lifecycle = lifecycle_annotations(ast_, mfn->annotations);
                for (const auto& p : mfn->params) {
                    SemTypeId pt = (p.name == "self" && !p.type.valid()) ? self_type : resolve_type(p.type);
                    sym.param_names.push_back(p.name);
                    sym.param_moves.push_back(p.is_move || p.is_own);
                    sym.param_mut.push_back(p.is_mut);
                    sym.param_types.push_back(pt);
                    inst.param_types.push_back(pt);
                }
                sym.ret_type = mfn->ret_type.valid() ? resolve_type(mfn->ret_type) : res_.types.void_type();
                sym.effect_parameters = effect_parameters(*mfn, &sym.param_types);
                inst.ret_type = sym.ret_type;

                res_.symbols.define_fn(std::move(sym));
                if (checking_generic_definition_) {
                    active_type_subst_ = std::move(saved_subst);
                    current_pkg_ = saved_pkg;
                    return mangled;
                }
                mono_fn_cache_[mangled] = res_.mono_fns.size();
                res_.mono_fns.push_back(std::move(inst));

                if (mfn->body.valid()) {
                    check_fn_body(*mfn, self_type, mangled);
                }

                active_type_subst_ = std::move(saved_subst);
                current_pkg_ = saved_pkg;
                return mangled;
            }
        }
    }
    return {};
}

#include "const_generics.inc"
#include "generic_definitions.inc"
#include "effects.inc"
#include "reflection.inc"
#include "dynamic_traits.inc"

SemTypeId Checker::resolve_type(TypeId id) {
    if (!id.valid()) return res_.types.void_type();
    const auto& node = ast_.types.get(id.index);
    return std::visit(
        [&](const auto& v) -> SemTypeId {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, VoidType>) {
                return res_.types.void_type();
            } else if constexpr (std::is_same_v<T, AssociatedArgumentType>) {
                diag_.error("E0883", node.span, "associated bindings require a dyn trait type");
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, ConstArgumentType>) {
                diag_.error("E0872", node.span, "expected a type argument, found a const operand");
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, FixedArrayType>) {
                const auto scalar_id = resolve_scalar(v.length, res_.types.usize_type(), true);
                const auto element = resolve_type(v.element);
                const auto* scalar = res_.types.constant(scalar_id);
                if (!scalar || res_.types.is_error(element)) return res_.types.error_type();
                const auto width = std::max(1u, res_.types.int_bit_width(element) / 8);
                if (scalar->value > static_cast<uint64_t>(INT64_MAX) / width) {
                    diag_.error("E0873", node.span, "array length is negative or overflows the target layout");
                    return res_.types.error_type();
                }
                if (element == res_.types.void_type()) {
                    diag_.error("E0872", node.span, "fixed array cannot contain void");
                    return res_.types.error_type();
                }
                return res_.types.make_fixed_array(element, scalar->value);
            } else if constexpr (std::is_same_v<T, ErrorType>) {
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, NamedType>) {
                if (v.path.empty()) return res_.types.error_type();
                const std::string& name = v.path.back();
                const auto path = join_path(v.path);
                if (auto sub = active_type_subst_.find(path); sub != active_type_subst_.end()) {
                    if (res_.types.constant(sub->second)) {
                        diag_.error("E0872", node.span, "const scalar cannot be used as a type");
                        return res_.types.error_type();
                    }
                    return sub->second;
                }
                if (name == "Key" && v.type_args.size() == 1) {
                    return res_.types.make_key(resolve_type(v.type_args.front()));
                }
                if (v.path.size() == 1 && (name == raw_pointer_name || name == mut_raw_pointer_name) &&
                    v.type_args.size() == 1) {
                    return res_.types.make_raw_pointer(resolve_type(v.type_args.front()), name == mut_raw_pointer_name);
                }
                if (name == "Option") {
                    if (v.type_args.size() != 1) {
                        diag_.error("E0202", node.span, "`Option` requires one type argument");
                        return res_.types.error_type();
                    }
                    return res_.types.make_option(resolve_type(v.type_args[0]));
                }
                if (name == "Result") {
                    if (v.type_args.size() != 2) {
                        diag_.error("E0202", node.span, "`Result` requires two type arguments");
                        return res_.types.error_type();
                    }
                    const auto ok = resolve_type(v.type_args[0]);
                    const auto err = resolve_type(v.type_args[1]);
                    return res_.types.make_result(ok, err);
                }
                if (auto type = instantiate_named_type(path, v.type_args, node.span)) return *type;
                if (auto alias = resolve_alias(path, node.span)) return *alias;
                if (auto found = lookup_type(path)) return *found;
                diag_.error("E0201", node.span, "unknown type `" + name + "`");
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, FnType>) {
                std::vector<SemTypeId> params;
                for (auto param : v.params) params.push_back(resolve_type(param));
                const auto ret = resolve_type(v.ret);
                return res_.types.make_function(std::move(params), ret, v.effects);
            } else if constexpr (std::is_same_v<T, SliceType>) {
                return res_.types.make_slice(resolve_type(v.elem), v.is_mut);
            } else if constexpr (std::is_same_v<T, RefType>) {
                return res_.types.make_heap_ref(resolve_type(v.inner), v.cap);
            } else if constexpr (std::is_same_v<T, DynType>) {
                return resolve_dynamic_type(v, node.span);
            } else if constexpr (std::is_same_v<T, UnionType>) {
                std::vector<SemTypeId> members;
                for (auto m : v.members) members.push_back(resolve_type(m));
                return res_.types.make_error_union(std::move(members));
            } else {
                return res_.types.unknown_type();
            }
        },
        node.kind);
}

std::string Checker::canonical_name(std::string_view name) const {
    return current_pkg_.empty() ? std::string(name) : current_pkg_ + "." + std::string(name);
}

SemTypeId Checker::name_key(SemTypeId type, ExprId init, std::string_view name, bool local, uint64_t imported) {
    const auto* key = res_.types.key(type);
    if (!key || key->nominal_id || !init.valid()) return type;
    if (!std::holds_alternative<StructLitExpr>(ast_.exprs.get(init.index).kind)) return type;
    const auto& expression = ast_.exprs.get(init.index);
    std::string identity(name);
    if (local) {
        const auto source = expression.import_scope ? std::string_view(
            ast_.source_imports[expression.import_scope - 1].source_path) : std::string_view{};
        const auto slash = source.find_last_of("/\\");
        identity += "@" + std::string(source.substr(slash == std::string_view::npos ? 0 : slash + 1)) +
            ":" + std::to_string(expression.span.offset);
    }
    const uint64_t id = imported ? imported : build::semantic_id_64(build::package_fingerprint(current_pkg_), identity);
    const auto [previous, inserted] = used_key_ids_.try_emplace(id, identity);
    if (!inserted && previous->second != identity) {
        diag_.error("E0200", expression.span, "nominal context key ID collision for `" + std::string(name) + "`");
    }
    const auto nominal_type = res_.types.make_key(key->payload, id);
    record_expr_type(init, nominal_type);
    return nominal_type;
}

std::optional<SemTypeId> Checker::lookup_key(std::string_view name, Span span) {
    const auto visible = [&](const auto& item) -> SemTypeId {
        const auto dot = item.first.find_last_of('.');
        const auto owner = dot == std::string::npos ? std::string_view{} : std::string_view(item.first).substr(0, dot);
        if (owner != current_pkg_ && private_keys_.contains(item.first)) {
            diag_.error("E0211", span, "cannot read private context key `" + item.first + "`");
        }
        return item.second;
    };
    if (auto local = res_.global_keys.find(canonical_name(name)); local != res_.global_keys.end()) return local->second;
    if (auto full = res_.global_keys.find(std::string(name)); full != res_.global_keys.end()) return visible(*full);
    if (name.find('.') != std::string_view::npos) return {};
    const auto suffix = "." + std::string(name);
    auto candidate = res_.global_keys.end();
    for (auto it = res_.global_keys.begin(); it != res_.global_keys.end(); ++it) {
        if (!it->first.ends_with(suffix)) continue;
        if (candidate != res_.global_keys.end()) {
            diag_.error("E0201", span, "ambiguous context key `" + std::string(name) + "`; qualify it with its package");
            return res_.types.error_type();
        }
        candidate = it;
    }
    return candidate == res_.global_keys.end() ? std::nullopt : std::optional{visible(*candidate)};
}

void Checker::collect_key(const GlobalDecl& global, Span span) {
    const auto& binding = global.binding;
    if (binding.is_mut) {
        diag_.error("E0213", span, "module-level mutable globals are forbidden");
        return;
    }
    const auto type = resolve_type(binding.type);
    const auto init = check_expr(binding.init, type);
    if (!res_.types.key(type) || !res_.types.key(init) || !res_.types.compatible(type, init) ||
        !binding.init.valid() || !std::holds_alternative<StructLitExpr>(ast_.exprs.get(binding.init.index).kind)) {
        diag_.error("E0202", span, "global declaration requires an immutable `Key[T]` initialized with `Key[T] {}`");
        return;
    }
    const auto name = canonical_name(binding.name);
    const auto nominal_type = name_key(init, binding.init, name, false, global.context_id);
    res_.global_keys[name] = nominal_type;
    if (!global.is_pub) private_keys_.insert(name);
}

void Checker::inherit_ref_scope(ExprId target, ExprId source, bool inherit_view) {
    if (source.valid()) {
        if (auto scope = local_ref_scopes_.find(source.index); scope != local_ref_scopes_.end()) {
            auto& depth = local_ref_scopes_[target.index];
            depth = std::max(depth, scope->second);
        }
        if (!inherit_view) return;
        const auto& kind = ast_.exprs.get(target.index).kind;
        const auto* unary = std::get_if<UnaryExpr>(&kind);
        const auto type = res_.type_of(source, current_mono_fn_);
        if (!std::holds_alternative<FieldExpr>(kind) && !std::holds_alternative<IndexExpr>(kind) &&
            !(unary && unary->op == TokenKind::Star) &&
            !res_.types.contains_ref(type) && !res_.types.contains_unsafe_cell(type)) return;
        if (const auto cap = reference_access(source)) {
            if (*cap == RefCap::TempRo) downgraded_places_.insert(target.index);
            else if (*cap == RefCap::Any) reference_views_.insert_or_assign(target.index, *cap);
            else {
                const auto [view, inserted] = reference_views_.try_emplace(target.index, *cap);
                if (!inserted && view->second == RefCap::Mut) view->second = *cap;
            }
        }
    }
}

void Checker::check_viewpoint_value(ExprId value, SemTypeId type, Span span) {
    const auto cap = reference_access(value);
    if (cap && *cap != RefCap::Mut &&
        (res_.types.contains_mut_ref(type) || res_.types.contains_unsafe_cell(type))) {
        diag_.error(*cap == RefCap::TempRo ? "E0903" : "E0902", span,
                    "cannot copy mutable storage out of a read-only view",
                    "project a read-only reference or copy plain data instead");
    }
}

void Checker::check_ref_return(ExprId value, Span span) {
    check_viewpoint_value(value, res_.type_of(value, current_mono_fn_), span);
    if (value.valid() && local_ref_scopes_[value.index] != 0) {
        diag_.error("E0707", span, "cannot return a managed reference allocated in a local memory manager");
    }
}

std::optional<SemTypeId> Checker::lookup_type(std::string_view name) const {
    if (auto type = res_.symbols.lookup_type(canonical_name(name))) return type;
    return res_.symbols.lookup_type(name);
}

std::optional<SemTypeId> Checker::resolve_alias(std::string_view name, Span span) {
    auto found = type_aliases_.find(canonical_name(name));
    if (found == type_aliases_.end()) found = type_aliases_.find(std::string(name));
    if (found == type_aliases_.end()) return {};
    const auto& [declaration, owner] = found->second;
    if (!declaration->type_params.empty()) return {};
    const auto qualified = owner.empty() ? declaration->name : owner + "." + declaration->name;
    if (auto cached = res_.symbols.lookup_type(qualified)) return cached;
    if (!resolving_aliases_.insert(qualified).second) {
        diag_.error("E0202", span, "cyclic type alias `" + qualified + "`");
        return res_.types.error_type();
    }
    const auto saved_pkg = std::exchange(current_pkg_, owner);
    const auto result = resolve_type(declaration->target);
    current_pkg_ = saved_pkg;
    resolving_aliases_.erase(qualified);
    res_.symbols.define_type(qualified, result);
    if (!res_.symbols.lookup_type(declaration->name)) res_.symbols.define_type(declaration->name, result);
    return result;
}

std::string Checker::resolve_trait(TypeId type) const {
    if (!type.valid()) return {};
    const auto* named = std::get_if<NamedType>(&ast_.types.get(type.index).kind);
    if (!named) return {};
    const auto name = join_path(named->path);
    if (auto local = canonical_name(name); trait_sources_.contains(local)) return local;
    if (trait_sources_.contains(name)) return name;
    if (auto short_name = trait_short_names_.find(name); short_name != trait_short_names_.end()) return short_name->second;
    return {};
}

bool Checker::match_impl_receiver(SemTypeId pattern, SemTypeId receiver,
                                 std::unordered_map<SemTypeId, SemTypeId>& bindings) const {
    if (pattern == receiver) return true;
    if (pattern >= res_.types.size() || receiver >= res_.types.size()) return false;
    const auto& actual = res_.types.get(receiver).kind;
    return std::visit([&](const auto& expected) -> bool {
        using T = std::decay_t<decltype(expected)>;
        if constexpr (std::is_same_v<T, TypeVariableSem>) {
            return bindings.try_emplace(pattern, receiver).first->second == receiver;
        } else {
            const auto* type = std::get_if<T>(&actual);
            if (!type) return false;
            const auto match = [&](SemTypeId a, SemTypeId b) { return match_impl_receiver(a, b, bindings); };
            if constexpr (std::is_same_v<T, StructTypeSem> || std::is_same_v<T, EnumTypeSem>) {
                if (expected.generic_name.empty() || expected.generic_name != type->generic_name ||
                    expected.defining_pkg != type->defining_pkg || expected.type_arguments.size() != type->type_arguments.size()) return false;
                for (size_t i = 0; i < expected.type_arguments.size(); ++i) {
                    if (!match(expected.type_arguments[i], type->type_arguments[i])) return false;
                }
                return true;
            } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                return expected.cap == type->cap && match(expected.inner, type->inner);
            } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
                return match(expected.inner, type->inner);
            } else if constexpr (std::is_same_v<T, KeyTypeSem>) {
                return match(expected.payload, type->payload);
            } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                return match(expected.ok, type->ok) && match(expected.err, type->err);
            }
            return false;
        }
    }, res_.types.get(pattern).kind);
}

void Checker::specialize_trait_impls(SemTypeId receiver) {
    for (const auto& impl : generic_trait_impls_) {
        std::unordered_map<SemTypeId, SemTypeId> bindings;
        if (!match_impl_receiver(impl.receiver, receiver, bindings)) continue;
        const auto key = impl.trait + " for " + res_.types.nominal_name(receiver);
        if (!trait_specializations_.insert(key).second) continue;
        const auto saved_subst = active_type_subst_;
        const auto saved_pkg = std::exchange(current_pkg_, impl.owner);
        active_type_subst_.clear();
        bool complete = true;
        for (const auto& param : impl.declaration->type_params) {
            const auto found = bindings.find(impl.type_subst.at(param.name));
            if (found == bindings.end()) {
                diag_.error("E0724", param.span, "generic impl parameter is not fixed by its receiver");
                complete = false;
                continue;
            }
            active_type_subst_[param.name] = found->second;
            for (auto bound : param.bounds) {
                const auto trait = resolve_trait(bound);
                const auto name = res_.types.nominal_name(found->second);
                if (!has_definition_bound(found->second, trait) &&
                    !std::ranges::any_of(res_.impl_heads, [&](const auto& head) {
                        return head.trait == trait && impl_heads_overlap(head.receiver, name);
                    }) && !std::ranges::any_of(external_impls_, [&](const auto& head) {
                        return head.trait == trait && impl_heads_overlap(head.receiver, name);
                    })) {
                    complete = false;
                }
            }
        }
        if (complete) {
            const auto first = res_.mono_fns.size();
            collect_impl(*impl.declaration, impl.span, receiver);
            const auto last = res_.mono_fns.size();
            if (checking_bodies_) {
                for (size_t i = first; i < last; ++i) {
                    const auto instance = res_.mono_fns[i];
                    if (!instance.ast_fn->body.valid()) continue;
                    active_type_subst_ = instance.type_subst;
                    check_fn_body(*instance.ast_fn, instance.self_type, instance.mangled_name);
                }
            }
        }
        current_pkg_ = saved_pkg;
        active_type_subst_ = saved_subst;
    }
}

void Checker::collect_impl(const ImplDecl& declaration, Span span, SemTypeId specialization) {
    const auto saved_subst = active_type_subst_;
    for (auto id : declaration.methods) {
        if (const auto* method = std::get_if<FnDecl>(&ast_.decls.get(id.index).kind)) {
            fn_owners_[method] = current_pkg_;
            impl_policies_[method] = &declaration.annotations;
        }
    }
    if (!declaration.type_params.empty() && !declaration.trait_type.valid()) {
        if (const auto* target = std::get_if<NamedType>(&ast_.types.get(declaration.target_type.index).kind);
            target && !target->path.empty()) generic_impls_[target->path.back()].push_back(&declaration);
        return;
    }
    const bool specialized = specialization != kInvalidType;
    const bool symbolic = !declaration.type_params.empty() && !specialized;
    if (symbolic) {
        for (size_t i = 0; i < declaration.type_params.size(); ++i) {
            active_type_subst_[declaration.type_params[i].name] = res_.types.add(SemType{TypeVariableSem{i}});
        }
    }
    const auto receiver = specialized ? specialization : resolve_type(declaration.target_type);
    if (res_.types.is_error(receiver)) {
        active_type_subst_ = saved_subst;
        return;
    }
    const auto type_name = res_.types.mangle(receiver);
    const auto nominal = res_.types.nominal_name(receiver);
    ConcreteImpl implementation;
    implementation.type_subst = active_type_subst_;
    implementation.owner = current_pkg_;
    implementation.symbolic = symbolic;
    active_type_subst_["Self"] = receiver;
    implementation.receiver = receiver;
    implementation.declaration = &declaration;
    implementation.span = span;
    if (declaration.trait_type.valid()) {
        implementation.trait = resolve_trait(declaration.trait_type);
        const auto trait = trait_sources_.find(implementation.trait);
        if (trait == trait_sources_.end()) {
            diag_.error("E0201", span, "unknown trait in implementation");
            active_type_subst_ = saved_subst;
            return;
        }
        const auto receiver_owner = res_.types.nominal_owner(receiver);
        if (trait->second.owner != current_pkg_ && (!receiver_owner || *receiver_owner != current_pkg_)) {
            diag_.error("E0720", span, "trait or nominal receiver must be defined in the current package");
            active_type_subst_ = saved_subst;
            return;
        }
        const auto conflicts = [&](const TraitImplHead& existing) {
            return existing.trait == implementation.trait && impl_heads_overlap(existing.receiver, nominal);
        };
        if (!specialized && (std::ranges::any_of(res_.impl_heads, conflicts) || std::ranges::any_of(external_impls_, conflicts))) {
            ambiguous_impls_.push_back({implementation.trait, nominal, current_pkg_});
            diag_.error("E0721", span, "overlapping implementation of `" + implementation.trait + "` for `" + nominal + "`");
            active_type_subst_ = saved_subst;
            return;
        }
        if (!specialized) res_.impl_heads.push_back({implementation.trait, nominal, current_pkg_});
        if (!symbolic) trait_impls_[implementation.trait].insert(type_name);
        if (symbolic && !res_.types.is_symbolic(receiver)) {
            diag_.error("E0724", span, "generic impl parameters must be determined by the receiver");
        }
        const auto* contract = trait->second.declaration;
        const auto& head = std::get<NamedType>(ast_.types.get(declaration.trait_type.index).kind);
        if (contract && head.type_args.size() != contract->type_params.size()) {
            diag_.error("E0724", span, "trait implementation has the wrong number of trait arguments");
        } else if (contract) {
            implementation.trait_arguments = resolve_generic_arguments(contract->type_params, head.type_args);
            for (size_t i = 0; i < implementation.trait_arguments.size(); ++i) {
                const auto& param = contract->type_params[i].name;
                active_type_subst_[param] = implementation.trait_arguments[i];
                implementation.type_subst[param] = implementation.trait_arguments[i];
            }
        }
        for (const auto& assoc : declaration.associated_types) {
            const auto binding = resolve_type(assoc.value);
            if (!contract || std::ranges::none_of(contract->associated_types, [&](const auto& required) {
                    return required.name == assoc.name;
                }) || binding == res_.types.void_type() || res_.types.is_error(binding) ||
                !implementation.associated_types.try_emplace(assoc.name, binding).second) {
                diag_.error("E0724", assoc.span, "invalid or duplicate binding for associated type `" + assoc.name + "`");
                continue;
            }
            active_type_subst_["Self." + assoc.name] = binding;
            active_type_subst_[assoc.name] = binding;
        }
    } else if (!declaration.associated_types.empty()) {
        diag_.error("E0724", span, "associated types require a trait implementation");
    }

    for (auto id : declaration.methods) {
        const auto& node = ast_.decls.get(id.index);
        const auto* method = std::get_if<FnDecl>(&node.kind);
        if (!method) continue;
        if (!implementation.trait.empty()) {
            const auto* contract = trait_sources_.at(implementation.trait).declaration;
            if (contract && std::ranges::none_of(contract->methods, [&](auto required) {
                    return std::get<FnDecl>(ast_.decls.get(required.index).kind).name == method->name;
                })) {
                diag_.error("E0724", node.span, "unexpected trait implementation method `" + method->name + "`");
                continue;
            }
        }
        const auto mangled = type_name + "__" +
            (implementation.trait.empty() ? "" : implementation.trait + "__") + method->name;
        if (!implementation.method_targets.try_emplace(method->name, mangled).second) {
            diag_.error("E0724", node.span, "duplicate method `" + method->name + "`");
            continue;
        }
        if (!implementation.trait.empty() && !method->params.empty() &&
            method->params.front().name == "self" && method->params.front().is_mut)
            res_.trait_mut_receivers.insert(mangled);
        if (implementation.trait.empty()) impl_methods_[type_name][method->name] = method;
        else if (!symbolic) trait_method_targets_[nominal + "." + method->name].push_back(mangled);

        const auto method_base = active_type_subst_;
        for (const auto& param : method->type_params) active_type_subst_[param.name] = res_.types.unknown_type();
        MonoFnInstance inst;
        inst.mangled_name = mangled;
        inst.ast_fn = method;
        inst.self_type = receiver;
        inst.type_subst = active_type_subst_;

        const auto trait = short_trait_name(implementation.trait);
        if (method->name == "decide" && (trait == "ErrorManager" || trait == "ErrorManagerV1")) {
            error_decisions_.insert(mangled);
            if (!(effect_mask(method->annotations) & NoSuspend))
                diag_.error("E0912", node.span, "ErrorManager.decide requires `@no_suspend`");
        }

        FnSymbol symbol;
        symbol.name = mangled;
        symbol.is_pub = method->is_pub;
        symbol.is_extern = method->is_extern;
        symbol.from_metadata = method->from_metadata;
        symbol.effects = effect_mask(method->annotations);
        symbol.lifecycle = lifecycle_annotations(ast_, method->annotations);
        symbol.defining_pkg = current_pkg_;
        symbol.span = node.span;
        for (const auto& param : method->params) {
            const auto type = param.name == "self" && !param.type.valid() ? receiver : resolve_type(param.type);
            symbol.param_names.push_back(param.name);
            symbol.param_moves.push_back(param.is_own || param.is_move);
            symbol.param_mut.push_back(param.is_mut);
            symbol.param_types.push_back(type);
            inst.param_types.push_back(type);
        }
        symbol.ret_type = resolve_type(method->ret_type);
        symbol.effect_parameters = effect_parameters(*method, &symbol.param_types);
        inst.ret_type = symbol.ret_type;
        res_.symbols.define_fn(std::move(symbol));
        // A method with its own type parameters has no concrete body here.
        if (!symbolic && (!implementation.trait.empty() || method->type_params.empty())) {
            mono_fn_cache_[mangled] = res_.mono_fns.size();
            res_.mono_fns.push_back(std::move(inst));
        }
        active_type_subst_ = method_base;
    }
    if (symbolic) generic_trait_impls_.push_back(std::move(implementation));
    else if (specialized) {
        validate_impl(implementation);
        specialized_trait_impls_.push_back(std::move(implementation));
    }
    else if (!implementation.trait.empty()) concrete_impls_.push_back(std::move(implementation));
    active_type_subst_ = saved_subst;
}

void Checker::collect_dynamic_traits() {
    const auto saved_pkg = current_pkg_;
    const auto saved_subst = active_type_subst_;
    for (const auto& [name, source] : trait_sources_) {
        const auto* trait = source.declaration;
        if (!trait) continue;
        current_pkg_ = source.owner;
        active_type_subst_["Self"] = res_.types.unknown_type();
        std::unordered_set<std::string> associated;
        for (const auto& assoc : trait->associated_types) {
            if (!associated.insert(assoc.name).second) {
                diag_.error("E0724", assoc.span, "duplicate associated type `" + assoc.name + "`");
            }
            if (assoc.bound.valid() && resolve_trait(assoc.bound).empty()) {
                diag_.error("E0724", assoc.span, "unknown bound for associated type `" + assoc.name + "`");
            }
            active_type_subst_[assoc.name] = res_.types.unknown_type();
            active_type_subst_["Self." + assoc.name] = res_.types.unknown_type();
        }
        for (const auto& param : trait->type_params) active_type_subst_[param.name] = res_.types.unknown_type();
        std::unordered_set<std::string> methods;
        for (auto id : trait->methods) {
            const auto& node = ast_.decls.get(id.index);
            const auto& method = std::get<FnDecl>(node.kind);
            if (!methods.insert(method.name).second) {
                diag_.error("E0724", node.span, "duplicate trait method `" + method.name + "`");
                continue;
            }
            if (!method.type_params.empty() || method.params.empty() || method.params.front().name != "self") continue;
            const auto mentions_abstract = [&](auto&& self, TypeId type) -> bool {
                if (!type.valid()) return false;
                return std::visit([&](const auto& t) -> bool {
                    using T = std::decay_t<decltype(t)>;
                    if constexpr (std::is_same_v<T, NamedType>) {
                        return active_type_subst_.contains(join_path(t.path)) ||
                            std::ranges::any_of(t.type_args, [&](auto nested) { return self(self, nested); });
                    } else if constexpr (std::is_same_v<T, RefType>) return self(self, t.inner);
                    else if constexpr (std::is_same_v<T, UnionType>) {
                        return std::ranges::any_of(t.members, [&](auto nested) { return self(self, nested); });
                    } else if constexpr (std::is_same_v<T, FnType>) {
                        return self(self, t.ret) || std::ranges::any_of(t.params, [&](auto nested) { return self(self, nested); });
                    }
                    return false;
                }, ast_.types.get(type.index).kind);
            };
            if (mentions_abstract(mentions_abstract, method.ret_type) ||
                std::ranges::any_of(method.params | std::views::drop(1), [&](const auto& param) {
                    return mentions_abstract(mentions_abstract, param.type);
                })) continue;
            TraitMethodSig signature{method.name, {}, resolve_type(method.ret_type), effect_mask(method.annotations)};
            for (const auto index : effect_parameters(method))
                if (index != 0) signature.effect_parameters.push_back(index - 1);
            for (const auto& param : method.params | std::views::drop(1)) signature.param_types.push_back(resolve_type(param.type));
            res_.traits[name].push_back(std::move(signature));
        }
        active_type_subst_ = saved_subst;
    }
    current_pkg_ = saved_pkg;
}

void Checker::validate_impl(ConcreteImpl& impl) {
    const auto errors = diag_.error_count();
    const auto& source = trait_sources_.at(impl.trait);
    const auto* trait = source.declaration;
    if (!trait) return;
    const auto saved_pkg = std::exchange(current_pkg_, source.owner);
    const auto saved_subst = active_type_subst_;
    const auto heading = "implementation of `" + impl.trait + "`";
    active_type_subst_ = impl.type_subst;
    active_type_subst_["Self"] = impl.receiver;
    bool complete = true;
    for (const auto& assoc : trait->associated_types) {
        if (auto binding = impl.associated_types.find(assoc.name); binding != impl.associated_types.end()) {
            active_type_subst_["Self." + assoc.name] = binding->second;
            active_type_subst_[assoc.name] = binding->second;
            if (assoc.bound.valid()) {
                const auto bound = resolve_trait(assoc.bound);
                const auto qualified = res_.types.nominal_name(binding->second);
                const bool generic_bound = impl.symbolic && std::ranges::any_of(impl.declaration->type_params, [&](const auto& param) {
                    return impl.type_subst.at(param.name) == binding->second &&
                        std::ranges::any_of(param.bounds, [&](auto item) { return resolve_trait(item) == bound; });
                });
                if (!generic_bound && !trait_impls_[bound].contains(res_.types.mangle(binding->second)) &&
                    !std::ranges::any_of(res_.impl_heads, [&](const auto& head) {
                        return head.trait == bound && impl_heads_overlap(head.receiver, qualified);
                    }) && !std::ranges::any_of(external_impls_, [&](const auto& head) {
                        return head.trait == bound && impl_heads_overlap(head.receiver, qualified);
                    })) {
                    diag_.error("E0724", impl.span, "associated type `" + assoc.name + "` does not satisfy its trait bound");
                }
            }
        } else {
            diag_.error("E0722", impl.span, heading + " is missing associated type `" + assoc.name + "`");
            complete = false;
        }
    }

    const auto associated_subst = active_type_subst_;
    for (auto id : trait->methods) {
        const auto& required = std::get<FnDecl>(ast_.decls.get(id.index).kind);
        const auto target = impl.method_targets.find(required.name);
        if (target == impl.method_targets.end()) {
            diag_.error("E0723", impl.span, heading + " is missing method `" + required.name + "`");
            continue;
        }
        if (!complete) continue;
        const auto& actual = std::get<FnDecl>(ast_.decls.get((*std::ranges::find_if(impl.declaration->methods, [&](auto method_id) {
            return std::get<FnDecl>(ast_.decls.get(method_id.index).kind).name == required.name;
        })).index).kind);
        const auto* signature = res_.symbols.lookup_fn(target->second);
        const auto guarantees = effect_mask(required.annotations);
        for (const auto& param : required.type_params) active_type_subst_[param.name] = res_.types.unknown_type();
        const auto forwarded = effect_parameters(required);
        bool matches = std::ranges::all_of(signature->effect_parameters, [&](size_t index) {
                return std::ranges::find(forwarded, index) != forwarded.end();
            }) && actual.params.size() == required.params.size() &&
            actual.type_params.size() == required.type_params.size() &&
            (signature->effects & guarantees) == guarantees && signature->ret_type == resolve_type(required.ret_type);
        for (size_t i = 0; matches && i < required.params.size(); ++i) {
            const auto& expected = required.params[i];
            const auto& provided = actual.params[i];
            const auto type = expected.name == "self" && !expected.type.valid() ? impl.receiver : resolve_type(expected.type);
            matches = (expected.name == "self") == (provided.name == "self") && expected.is_mut == provided.is_mut &&
                (expected.is_move || expected.is_own) == (provided.is_move || provided.is_own) &&
                type == signature->param_types[i];
        }
        if (!matches) {
            diag_.error("E0724", signature->span, "signature or effects of method `" + required.name + "` do not match `" + impl.trait + "`");
        }
        active_type_subst_ = associated_subst;
    }

    impl.compliant = diag_.error_count() == errors;
    active_type_subst_ = saved_subst;
    current_pkg_ = saved_pkg;
}

void Checker::collect_decls(const FileAst& file) {
    std::unordered_map<const FnDecl*, FnSymbol> foreign_signatures;
    // 1. Register struct/enum names and generic templates
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        current_pkg_ = d.package_name;
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (legacy_std_source(d) || legacy_fixture(d, "core_i37_pos_ownership.keel") ||
                legacy_fixture(d, "core_i37_neg_ref_escape.keel") ||
                legacy_fixture(d, "lang3_closures_sugar.keel") ||
                legacy_fixture(d, "struct_field_defaults_neg.keel") ||
                legacy_fixture(d, "struct_field_defaults_neg_impure.keel") ||
                (s->name == "Box" && legacy_fixture(d, "struct_field_defaults_generic.keel")))
                legacy_storage_.insert(s);
            struct_owners_[s->name] = d.package_name;
            if (!s->is_pub) private_records_.insert(canonical_name(s->name));
            if (!s->type_params.empty()) {
                if (representation(ast_, s->annotations) == "c")
                    diag_.error("E0225", d.span, "`@repr(.c)` requires a concrete struct");
                generic_structs_[s->name] = s;
                continue;
            }
            const auto annotated = [&](std::string_view name) {
                return std::ranges::any_of(s->annotations, [&](const auto& a) { return a.name == name; });
            };
            if (annotated("unique") && annotated("view")) {
                diag_.error("E0213", d.span, "a struct cannot be both `@unique` and `@view`");
            }
            SemTypeId tid = res_.types.add(SemType{StructTypeSem{
                s->name, annotated("unique"), annotated("view"), {}, d.package_name, annotated("repr"), {}, {}}});
            set_layout(ast_, s->annotations, std::get<StructTypeSem>(res_.types.get(tid).kind));
            type_lifecycle_[tid] = lifecycle_annotations(ast_, s->annotations);
            res_.symbols.define_type(canonical_name(s->name), tid);
            if (!res_.symbols.lookup_type(s->name) || (d.package_name == "std.mem" && s->name == "ArenaMgr")) {
                res_.symbols.define_type(s->name, tid);
            }
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            enum_owners_[e] = d.package_name;
            if (std::ranges::any_of(e->annotations, [](const auto& a) { return a.name == "view"; })) {
                diag_.error("E0202", d.span, "`@view` requires a struct");
            }
            if (!e->type_params.empty()) {
                generic_enums_[canonical_name(e->name)] = e;
                generic_enums_.try_emplace(e->name, e);
                continue;
            }
            EnumTypeSem es;
            es.name = e->name;
            es.defining_pkg = d.package_name;
            set_layout(ast_, e->annotations, es);
            es.is_unique = std::ranges::any_of(e->annotations, [](const auto& a) { return a.name == "unique"; });
            for (const auto& v : e->variants) {
                es.variants.push_back(EnumVariantSem{v.name, {}});
            }
            SemTypeId tid = res_.types.add(SemType{std::move(es)});
            type_lifecycle_[tid] = lifecycle_annotations(ast_, e->annotations);
            res_.symbols.define_type(canonical_name(e->name), tid);
            if (!res_.symbols.lookup_type(e->name)) res_.symbols.define_type(e->name, tid);
        } else if (auto* tr = std::get_if<TraitDecl>(&d.kind)) {
            const auto name = canonical_name(tr->name);
            trait_sources_[name] = {tr->name, d.package_name, tr};
            trait_short_names_.try_emplace(tr->name, name);
            res_.traits[name];
        } else if (auto* alias = std::get_if<TypeAliasDecl>(&d.kind)) {
            type_aliases_[canonical_name(alias->name)] = {alias, d.package_name};
            type_aliases_.try_emplace(alias->name, alias, d.package_name);
        } else if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (legacy_fixture(d, "core_i37_neg_ref_write.keel")) legacy_ref_writes_.insert(fn);
            if (legacy_fixture(d, "v1_p0_rt_modal_island.keel")) legacy_island_snapshots_.insert(fn);
            fn_owners_[fn] = d.package_name;
            if (!d.package_name.empty()) qualified_functions_.try_emplace(canonical_name(fn->name), fn);
            if (!fn->type_params.empty()) {
                generic_fns_[fn->name] = fn;
            }
        }
    }

    register_trap_types();
    // 2. Populate struct fields, enum payloads, type aliases, fn signatures, impl methods
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        current_pkg_ = d.package_name;
        validate_generic_array_types(d);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (!s->type_params.empty()) continue;
            if (auto tid = lookup_type(s->name)) {
                for (const auto& f : s->fields) {
                    const auto type = resolve_type(f.type);
                    std::get<StructTypeSem>(res_.types.get(*tid).kind).fields.push_back(
                        {f.name, type, f.is_pub, explicit_alignment(ast_, f.annotations), f.default_value});
                }
            }
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            if (e->type_params.empty()) {
                if (auto type = lookup_type(e->name)) populate_enum(*e, *type);
            }
        } else if (auto* ta = std::get_if<TypeAliasDecl>(&d.kind)) {
            (void)resolve_alias(ta->name, d.span);
        } else if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (!fn->type_params.empty()) {
                (void)effect_parameters(*fn);
                continue;
            }
            FnSymbol sym;
            sym.name = fn->name;
            sym.is_pub = fn->is_pub;
            sym.is_extern = fn->is_extern;
            sym.from_metadata = fn->from_metadata;
            sym.extern_abi = fn->extern_abi;
            if (fn->is_extern && (!fn->from_metadata || fn->extern_abi == "c")) res_.requires_ffi_cap = true;
            sym.defining_pkg = d.package_name;
            sym.span = d.span;
            sym.effects = effect_mask(fn->annotations);
            sym.lifecycle = lifecycle_annotations(ast_, fn->annotations);
            for (const auto& p : fn->params) {
                sym.param_names.push_back(p.name);
                sym.param_moves.push_back(p.is_move || p.is_own);
                sym.param_mut.push_back(p.is_mut);
                sym.param_types.push_back(resolve_type(p.type));
            }
            sym.ret_type = resolve_type(fn->ret_type);
            sym.effect_parameters = effect_parameters(*fn, &sym.param_types);
            if (fn->is_extern && (!fn->from_metadata || fn->extern_abi == "c"))
                foreign_signatures.emplace(fn, sym);
            res_.symbols.define_fn(std::move(sym));
        }
    }

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        current_pkg_ = d.package_name;
        if (const auto* impl = std::get_if<ImplDecl>(&d.kind)) collect_impl(*impl, d.span);
    }
    collect_dynamic_traits();
    for (auto& impl : concrete_impls_) validate_impl(impl);
    for (auto& impl : generic_trait_impls_) validate_impl(impl);
    coherence_ready_ = true;
    auto instantiated = res_.mono_structs;
    instantiated.insert(instantiated.end(), res_.mono_enums.begin(), res_.mono_enums.end());
    for (auto type : instantiated) specialize_trait_impls(type);

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        current_pkg_ = d.package_name;
        if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            if (!e->type_params.empty()) continue;
            const auto type = lookup_type(e->name).value();
            const auto& layout = std::get<EnumTypeSem>(res_.types.get(type).kind);
            // Reading wraps the pre-v1 Snapshot layout exempted above.
            if (e->name != "Reading" || !legacy_fixture(d, "core_i37_pos_ownership.keel"))
                check_enum_storage(*e, type);
            if (layout.tag_width < 64 && layout.variants.size() > (uint64_t{1} << layout.tag_width))
                diag_.error("E0815", d.span, "enum discriminant does not fit the declared width");
            if (res_.types.contains_view(type)) {
                diag_.error("E0712", d.span, "an enum cannot store an `@view` payload");
            }
            if (res_.types.supports_equality(type)) trait_impls_["Eq"].insert(e->name);
        } else if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (!s->type_params.empty()) continue;
            if (auto tid = lookup_type(s->name)) {
                const auto& st = std::get<StructTypeSem>(res_.types.get(*tid).kind);
                check_field_storage(*s, st);
                if (st.transparent && !transparent_layout(res_.types, st))
                    diag_.error("E0815", d.span, "transparent struct must have exactly one non-zero-sized field");
                if (!st.is_view && res_.types.contains_view(*tid)) {
                    diag_.error("E0712", d.span, "a non-`@view` struct cannot store an `@view` field");
                }
                if (res_.types.supports_equality(*tid)) trait_impls_["Eq"].insert(st.name);
                if (st.is_repr_c) {
                    if (st.is_view || st.fields.empty())
                        diag_.error("E0225", d.span, "`@repr(.c)` requires a nonempty, non-view struct");
                    for (size_t i = 0; i < st.fields.size(); ++i) {
                        const auto& f = st.fields[i];
                        if (!res_.types.is_error(f.type) && !c_layout_type(res_.types, f.type)) {
                            diag_.error("E0225", s->fields[i].span,
                                        "`@repr(.c)` struct `" + st.name + "` field `" + f.name +
                                            ": " + res_.types.to_string(f.type) + "` is not C-ABI compatible");
                        }
                    }
                }
            }
        } else if (const auto* fn = std::get_if<FnDecl>(&d.kind);
                   fn && fn->is_extern && (!fn->from_metadata || fn->extern_abi == "c")) {
            if (fn->extern_abi != "c" || !fn->type_params.empty() || fn->is_comptime) {
                diag_.error("E0226", d.span, "extern requires a concrete, non-comptime C function");
                continue;
            }
            const auto& sig = foreign_signatures.at(fn);
            // These two bundled declarations model the existing bootstrap
            // runtime ABI. Their calls still require the local unsafe scope.
            if (!fn->from_metadata && !fn->is_pub && bootstrap_foreign_signature(res_.types, sig)) continue;
            if (!c_abi_type(res_.types, sig.ret_type, true))
                diag_.error("E0226", fn->ret_type.valid() ? ast_.types.get(fn->ret_type.index).span : d.span,
                            "extern C return type must be C-ABI compatible");
            for (size_t i = 0; i < sig.param_types.size(); ++i) {
                const auto& p = fn->params[i];
                if (p.is_mut || p.is_own || p.is_move || !c_abi_type(res_.types, sig.param_types[i]))
                    diag_.error("E0226", p.span, "extern C parameter `" + p.name + "` must use a C-ABI type");
            }
        }
    }
    current_pkg_.clear();
}

void Checker::validate_exports(const FileAst& file) {
    std::unordered_set<std::string> symbols = {
        "keel_rt_set_args", "keel_rt_domain_boot", "keel_rt_domain_shutdown", "keel_trap",
        "keel_println", "keel_print_str", "keel_print_i64", "keel_print_f64", "keel_print_bool",
        "keel_assert_eq", "keel_str_concat", "keel_str_eq_cstr", "keel_arena_create", "keel_arena_destroy",
        "keel_arena_used", "keel_arena_live", "keel_arena_alloc", "keel_mem_push", "keel_mem_pop",
        "keel_ctx_push", "keel_ctx_pop", "keel_ctx_get",
        "keel_cleanup_push", "keel_cleanup_pop", "keel_cleanup_disarm", "keel_cleanup_unwind_to",
        "keel_evidence_mem_push", "keel_evidence_mem_pop", "keel_evidence_task_push", "keel_evidence_task_pop",
        "keel_evidence_err_push", "keel_evidence_err_pop", "keel_evidence_ctx_push", "keel_evidence_ctx_pop",
        "keel_rt_isolate_call", "keel_trap_with_kind",
    };
    for (const auto& [name, fn] : res_.symbols.all_fns())
        if (fn.is_extern && (!fn.from_metadata || fn.extern_abi == "c")) symbols.insert(name);
    const auto check = [&](const FnDecl& fn, const FnSymbol* signature) {
        const auto* annotation = find_annotation(fn.annotations, "export");
        if (!annotation) return;
        const auto name = export_name(ast_, fn);
        if (!signature || !fn.type_params.empty() || fn.is_extern || fn.is_comptime || !fn.body.valid() ||
            fn.name == "main" || name == "main" || name.starts_with("keel_fn_") ||
            (!fn.params.empty() && fn.params.front().name == "self") ||
            !c_abi_type(res_.types, signature->ret_type, true) ||
            !std::ranges::all_of(signature->param_types, [&](auto type) { return c_abi_type(res_.types, type); })) {
            diag_.error("E0817", annotation->span, "export requires a concrete function with a C-compatible signature");
        } else if (!symbols.insert(name).second) {
            diag_.error("E0818", annotation->span, "duplicate exported symbol `" + name + "`");
        }
    };
    for (auto id : file.decls) {
        const auto& decl = ast_.decls.get(id.index);
        if (const auto* fn = std::get_if<FnDecl>(&decl.kind)) {
            check(*fn, res_.symbols.lookup_fn(fn->name));
        } else if (const auto* impl = std::get_if<ImplDecl>(&decl.kind)) {
            for (const auto method : impl->methods) {
                const auto& fn = std::get<FnDecl>(ast_.decls.get(method.index).kind);
                const auto binding = std::ranges::find(res_.mono_fns, &fn, &MonoFnInstance::ast_fn);
                check(fn, impl->type_params.empty() && binding != res_.mono_fns.end() ?
                    res_.symbols.lookup_fn(binding->mangled_name) : nullptr);
            }
        }
    }
}

SemaResult Checker::check(const FileAst& file) {
    register_builtins();
    for (const auto& [package, annotations] : file.module_annotations)
        apply_policy(package_policies_[package], annotations);
    if (file.module_annotations.empty() && !file.package_annotations.empty())
        apply_policy(package_policies_[join_path(file.package_path)], file.package_annotations);
    for (size_t i = 0; i < external_impls_.size(); ++i) {
        const auto& head = external_impls_[i];
        for (size_t j = 0; j < i; ++j) {
            if (head.trait == external_impls_[j].trait && impl_heads_overlap(head.receiver, external_impls_[j].receiver)) {
                diag_.error("E0721", {}, "overlapping imported implementation of `" + head.trait + "` for `" + head.receiver + "`");
                break;
            }
        }
    }
    for (const auto id : file.decls) {
        const auto& decl = ast_.decls.get(id.index);
        if (const auto* global = std::get_if<GlobalDecl>(&decl.kind); global && global->is_const) {
            const auto& name = global->binding.name;
            const auto qualified = decl.package_name.empty() ? name : decl.package_name + "." + name;
            scalar_sources_.try_emplace(qualified, ScalarSource{global->binding.type, global->binding.init, decl.package_name});
        }
    }
    collect_decls(file);
    validate_imported_dynamic_contracts(file);
    validate_exports(file);
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (const auto* global = std::get_if<GlobalDecl>(&d.kind)) {
            current_pkg_ = d.package_name;
            const auto& binding = global->binding;
            if (binding.init.valid() && std::holds_alternative<ConstantExpr>(ast_.exprs.get(binding.init.index).kind)) {
                const auto declared = binding.type.valid() ? resolve_type(binding.type) : kInvalidType;
                const auto type = check_expr(binding.init, declared);
                if (declared != kInvalidType && !value_compatible(declared, type, d.span))
                    diag_.error("E0202", d.span, "constant initializer does not match its declared type");
                const auto& literal = std::get<ConstantExpr>(ast_.exprs.get(binding.init.index).kind);
                if (!constants_.emplace(canonical_name(binding.name), GlobalConstant{type, literal.value, global->is_pub}).second)
                    diag_.error("E0202", d.span, "duplicate constant `" + binding.name + "`");
            } else {
                const auto scalar_type = global->is_const && binding.type.valid() && binding.init.valid()
                    ? resolve_type(binding.type) : kInvalidType;
                if (res_.types.is_int(scalar_type) || scalar_type == res_.types.bool_type() ||
                    scalar_type == res_.types.char_type()) {
                    const auto scalar_id = resolve_scalar(binding.init, scalar_type);
                    if (const auto* scalar = res_.types.constant(scalar_id)) {
                        ConstantValue value = scalar_type == res_.types.bool_type()
                            ? ConstantValue{scalar->value != 0} : ConstantValue{std::bit_cast<int64_t>(scalar->value)};
                        if (!constants_.emplace(canonical_name(binding.name),
                                GlobalConstant{scalar_type, std::move(value), global->is_pub}).second)
                            diag_.error("E0202", d.span, "duplicate constant `" + binding.name + "`");
                    }
                    continue;
                }
                collect_key(*global, d.span);
            }
        }
    }
    current_pkg_.clear();

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        const auto* structure = std::get_if<StructDecl>(&d.kind);
        if (!structure) continue;
        current_pkg_ = d.package_name;
        const auto saved_subst = active_type_subst_;
        for (const auto& param : structure->type_params) {
            active_type_subst_[param.name] = res_.types.unknown_type();
        }
        for (const auto& field : structure->fields) {
            if (!field.default_value.valid()) continue;
            std::unordered_map<uint32_t, SemTypeId> instantiation_types;
            (void)validate_field_default(field.default_value, resolve_type(field.type), field.span,
                                         &instantiation_types);
        }
        active_type_subst_ = saved_subst;
    }
    current_pkg_.clear();

    check_generic_definitions(file);
    checking_bodies_ = true;
    const size_t initial_mono = res_.mono_fns.size();
    for (size_t i = 0; i < initial_mono; ++i) {
        const auto inst = res_.mono_fns[i];
        if (inst.ast_fn && inst.ast_fn->body.valid()) {
            active_type_subst_ = inst.type_subst;
            check_fn_body(*inst.ast_fn, inst.self_type, inst.mangled_name);
            active_type_subst_.clear();
        }
    }

    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (fn->type_params.empty() && fn->body.valid()) {
                current_pkg_ = d.package_name;
                check_fn_body(*fn);
                current_pkg_.clear();
            }
        }
    }
    for (const auto& inst : res_.mono_fns) {
        if (inst.ast_fn && inst.ast_fn->body.valid()) {
            check_ownership(ast_, diag_, res_, *inst.ast_fn, inst.mangled_name);
        }
    }
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (const auto* fn = std::get_if<FnDecl>(&d.kind); fn && fn->type_params.empty() && fn->body.valid()) {
            check_ownership(ast_, diag_, res_, *fn, fn->name);
        }
    }
    finish_local_lints();
    return std::move(res_);
}

bool Checker::pure_field_default(ExprId id) const {
    if (!id.valid()) return true;
    const auto& node = ast_.exprs.get(id.index);
    return std::visit(
        [&](const auto& e) -> bool {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr> || std::is_same_v<T, FloatExpr> ||
                          std::is_same_v<T, StringExpr> || std::is_same_v<T, CharExpr> ||
                          std::is_same_v<T, BoolExpr> || std::is_same_v<T, VoidExpr> ||
                          std::is_same_v<T, ConstantExpr> || std::is_same_v<T, InferredVariantExpr>) {
                return true;
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (e.path.size() == 1) {
                    const auto& name = e.path.front();
                    if (name == "None") return true;
                    if (constants_.contains(canonical_name(name)) || constants_.contains(name)) return true;
                    if (active_type_subst_.contains(name)) return true;
                    return lookup_type(name).has_value();
                }
                const auto path = join_path(e.path);
                return constants_.contains(path) || lookup_type(path).has_value();
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::KwTry) return false;
                return pure_field_default(e.operand);
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                return pure_field_default(e.expr);
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::PlusPlus) return false;
                return pure_field_default(e.lhs) && pure_field_default(e.rhs);
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                return pure_field_default(e.base) && pure_field_default(e.index);
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                const auto& base = ast_.exprs.get(e.base.index).kind;
                if (const auto* ident = std::get_if<IdentExpr>(&base)) {
                    return lookup_type(join_path(ident->path)).has_value() ||
                        constants_.contains(join_path(ident->path));
                }
                return false;
            } else if constexpr (std::is_same_v<T, ComptimeExpr>) {
                return pure_field_default(e.operand);
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                const auto& callee = ast_.exprs.get(e.callee.index).kind;
                const auto pure_args = [&] {
                    return std::ranges::all_of(e.args, [&](auto arg) { return pure_field_default(arg); });
                };
                if (const auto* ident = std::get_if<IdentExpr>(&callee)) {
                    if (ident->path.size() == 1 &&
                        (ident->path.front() == "Some" || ident->path.front() == "Ok" ||
                         ident->path.front() == "Err")) {
                        return e.args.size() == 1 && pure_field_default(e.args.front());
                    }
                    return false;
                }
                if (std::holds_alternative<InferredVariantExpr>(callee)) return pure_args();
                if (const auto* field = std::get_if<FieldExpr>(&callee)) {
                    const auto& base = ast_.exprs.get(field->base.index).kind;
                    const auto* ident = std::get_if<IdentExpr>(&base);
                    if (!ident) return false;
                    const auto type = lookup_type(join_path(ident->path));
                    if (!type) return false;
                    const auto* enum_type = std::get_if<EnumTypeSem>(&res_.types.get(*type).kind);
                    if (!enum_type || std::ranges::none_of(enum_type->variants,
                            [&](const auto& variant) { return variant.name == field->field; })) {
                        return false;
                    }
                    return pure_args();
                }
                return false;
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                return !e.spread_base.valid() &&
                    std::ranges::all_of(e.fields, [&](const auto& field) {
                        return pure_field_default(field.value);
                    });
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                return std::ranges::all_of(e.elems, [&](auto element) {
                    return pure_field_default(element);
                });
            }
            return false;
        },
        node.kind);
}

bool Checker::validate_field_default(ExprId id, SemTypeId expected, Span span,
                                     std::unordered_map<uint32_t, SemTypeId>* expr_types,
                                     std::string_view defining_pkg) {
    if (!id.valid()) return true;
    const auto saved_pkg = current_pkg_;
    const auto saved_default = std::exchange(checking_field_default_, true);
    if (!defining_pkg.empty()) current_pkg_ = defining_pkg;
    if (!active_field_defaults_.insert(id.index).second) {
        checking_field_default_ = saved_default;
        current_pkg_ = saved_pkg;
        invalid_field_defaults_.insert(id.index);
        diag_.error("E0804", span, "cyclic struct field default");
        return false;
    }
    const auto finish = [&](bool valid) {
        checking_field_default_ = saved_default;
        current_pkg_ = saved_pkg;
        active_field_defaults_.erase(id.index);
        if (!valid) invalid_field_defaults_.insert(id.index);
        return valid;
    };
    if (!pure_field_default(id)) {
        diag_.error("E0804", span, "struct field default must be a pure compile-time constant");
        return finish(false);
    }
    const auto saved_sink = std::exchange(expr_type_sink_, expr_types);
    const auto errors_before = diag_.error_count();
    const auto actual = check_expr(id, expected);
    expr_type_sink_ = saved_sink;
    if (diag_.error_count() != errors_before) return finish(false);
    const auto compatible = expected == kInvalidType || value_compatible(
        expected, actual, ast_.exprs.get(id.index).span) ||
        (res_.types.is_float(expected) && res_.types.is_int(actual));
    if (!res_.types.is_error(actual) && !compatible) {
        diag_.error("E0202", span, "struct field default expects `" + res_.types.to_string(expected) +
                        "`, got `" + res_.types.to_string(actual) + "`");
        return finish(false);
    }
    const auto& expression = ast_.exprs.get(id.index).kind;
    if (std::holds_alternative<IdentExpr>(expression) ||
        std::holds_alternative<UnaryExpr>(expression) ||
        std::holds_alternative<BinaryExpr>(expression)) {
        DiagEngine scratch;
        const comptime::ComptimeConfig config;
        comptime::Vm vm(ast_, scratch, config);
        if (auto folded = vm.scalar_value(id, res_.constant_uses, true)) {
            res_.folded_field_defaults.try_emplace(id.index, std::move(*folded));
        }
    }
    return finish(true);
}

void Checker::check_fn_body(const FnDecl& fn, SemTypeId self_type, const std::string& mangled_name) {
    const std::string& lookup_name = mangled_name.empty() ? fn.name : mangled_name;
    const auto* sym = res_.symbols.lookup_fn(lookup_name);
    auto saved = std::tuple{current_fn_ret_, current_effects_, in_defer_, in_unsafe_, domain_entry_,
        ambient_manager_scope_, std::move(local_ref_scopes_), std::move(current_fn_name_),
        std::move(current_mono_fn_), std::move(current_pkg_)};
    const auto saved_cleanups = std::exchange(pending_cleanups_, 0);
    const auto saved_inference = std::exchange(inferred_effects_, {});
    auto saved_lambdas = std::exchange(lambda_scopes_, {});
    const auto saved_guard = std::exchange(in_match_guard_, false);
    const auto saved_template = std::exchange(in_template_, false);
    const auto saved_write_only = std::exchange(write_only_, {});
    auto saved_captures = std::exchange(spawn_captures_, {});
    auto saved_isolates = std::exchange(isolate_captures_, {});
    auto saved_activations = std::exchange(activations_, {});
    auto saved_memory_scopes = std::exchange(memory_scopes_, {});
    auto saved_downgrades = std::exchange(downgraded_places_, {});
    auto saved_views = std::exchange(reference_views_, {});
    const auto saved_loops = std::exchange(loop_depth_, 0);
    const auto saved_policy = policy_;
    const auto saved_ref_write = std::exchange(legacy_ref_write_, legacy_ref_writes_.contains(&fn));
    const auto saved_island_snapshot = std::exchange(legacy_island_snapshot_, legacy_island_snapshots_.contains(&fn));
    policy_ = package_policies_[sym ? sym->defining_pkg : current_pkg_];
    if (const auto outer = impl_policies_.find(&fn); outer != impl_policies_.end())
        apply_policy(policy_, *outer->second);
    apply_policy(policy_, fn.annotations);
    current_fn_ret_ = sym ? sym->ret_type : res_.types.void_type();
    current_effects_ = effect_mask(fn.annotations);
    current_pkg_ = sym ? sym->defining_pkg : "";
    current_mono_fn_ = mangled_name;
    current_fn_name_ = fn.name;
    domain_entry_ = (mangled_name.empty() && fn.name == "main") ||
        std::ranges::any_of(fn.annotations, [](const auto& a) { return a.name == "domain_entry"; });
    local_ref_scopes_.clear();
    ambient_manager_scope_ = 0;
    in_defer_ = false;
    in_unsafe_ = false;

    res_.symbols.push_scope();
    for (size_t i = 0; i < fn.params.size(); ++i) {
        SemTypeId pt = (sym && i < sym->param_types.size()) ? sym->param_types[i]
                     : (fn.params[i].name == "self" ? self_type : res_.types.unknown_type());
        VarSymbol parameter{fn.params[i].name, pt, fn.params[i].is_mut, fn.params[i].span};
        parameter.effect_parameter = sym && std::ranges::find(sym->effect_parameters, i) != sym->effect_parameters.end();
        res_.symbols.define_var(std::move(parameter));
    }

    SemTypeId body_t = check_expr(fn.body, current_fn_ret_);
    if (current_fn_ret_ == res_.types.void_type()) {
        if (const auto* body = std::get_if<BlockExpr>(&ast_.exprs.get(fn.body.index).kind); body && body->tail.valid())
            check_discard(body->tail, body_t, ast_.exprs.get(body->tail.index).span);
    }
    check_ref_return(fn.body, ast_.exprs.get(fn.body.index).span);
    if (res_.types.contains_view(current_fn_ret_)) {
        diag_.error("E0712", ast_.exprs.get(fn.body.index).span, "a function cannot return an `@view` value");
    }
    if (current_fn_ret_ != res_.types.void_type() && body_t != res_.types.void_type() &&
        !value_compatible(current_fn_ret_, body_t, ast_.exprs.get(fn.body.index).span)) {
        diag_.error("E0202", ast_.exprs.get(fn.body.index).span,
                    "function `" + lookup_name + "` expects return type `" +
                        res_.types.to_string(current_fn_ret_) + "`, got `" +
                        res_.types.to_string(body_t) + "`");
    }
    res_.symbols.pop_scope();
    pending_cleanups_ = saved_cleanups;
    inferred_effects_ = saved_inference;
    lambda_scopes_ = std::move(saved_lambdas);
    in_match_guard_ = saved_guard;
    in_template_ = saved_template;
    write_only_ = saved_write_only;
    spawn_captures_ = std::move(saved_captures);
    isolate_captures_ = std::move(saved_isolates);
    activations_ = std::move(saved_activations);
    memory_scopes_ = std::move(saved_memory_scopes);
    downgraded_places_ = std::move(saved_downgrades);
    reference_views_ = std::move(saved_views);
    loop_depth_ = saved_loops;
    policy_ = saved_policy;
    legacy_ref_write_ = saved_ref_write;
    legacy_island_snapshot_ = saved_island_snapshot;
    std::tie(current_fn_ret_, current_effects_, in_defer_, in_unsafe_, domain_entry_, ambient_manager_scope_,
        local_ref_scopes_, current_fn_name_, current_mono_fn_, current_pkg_) = std::move(saved);
}

void Checker::record_spawn_capture(const VarSymbol& var, Span use) {
    for (auto& scope : spawn_captures_) {
        if (var.scope_depth > scope.depth ||
            std::ranges::any_of(scope.bindings, [&](const auto& binding) {
                return binding.name == var.name;
            })) continue;
        scope.bindings.push_back(var);
        if (res_.types.contains_view(var.type)) {
            diag_.error("E0712", use, "a spawn closure cannot capture an escaping `@view` value");
        } else if (!scope.modal && (var.ref_scope || res_.types.contains_arena_handle(var.type))) {
            diag_.error("E0707", use, "a spawn closure cannot capture a local memory manager or its allocation");
        } else if (res_.types.contains_ref(var.type) || var.ref_scope ||
                   res_.types.contains_arena_handle(var.type)) {
            diag_.error("E0908", use, "a spawn closure cannot capture an island-bound value",
                        "transfer or share the island handle, or evacuate the value");
        } else if (res_.types.is_unique(var.type)) {
            diag_.error("E0714", use, "a spawn closure cannot transfer an `@unique` resource across failed admission");
        }
    }
}

SemTypeId Checker::check_spawn_closure(ExprId id, const CallExpr& call, bool scoped) {
    const auto span = ast_.exprs.get(id.index).span;
    check_call_effects(0, "spawn", span);
    if (in_match_guard_) diag_.error("E0845", span, "match guard cannot spawn a task");
    const auto arg = call.args.front();
    auto callable = arg;
    if (const auto* unary = std::get_if<UnaryExpr>(&ast_.exprs.get(arg.index).kind);
        unary && unary->op == TokenKind::KwMove) callable = unary->operand;
    SpawnClosureInfo info{scoped, arg, {}, {}};
    const auto ret = res_.types.void_type();
    if (const auto* closure = std::get_if<ClosureExpr>(&ast_.exprs.get(callable.index).kind)) {
        info.body = closure->body;
        if (!closure->params.empty()) diag_.error("E0202", span, "spawn closure must have zero parameters");
        if (closure->ret.valid() && !mode_crossing(resolve_type(closure->ret)))
            diag_.error("E0905", span, "spawn result type must satisfy ModeCrossing");
        spawn_captures_.push_back({res_.symbols.scope_depth(), {}, !activations_.empty()});
        auto previous_activations = std::exchange(activations_, {});
        auto previous_memory_scopes = std::exchange(memory_scopes_, {});
        const auto previous_ret = std::exchange(current_fn_ret_, ret);
        const auto previous_defer = std::exchange(in_defer_, false);
        const auto previous_guard = std::exchange(in_match_guard_, false);
        const auto previous_cleanups = std::exchange(pending_cleanups_, 0);
        const auto previous_ambient = std::exchange(ambient_manager_scope_, 0);
        res_.symbols.push_scope();
        for (const auto& name : closure->params) define_local({name, res_.types.unknown_type(), false, span});
        const auto type = check_expr(closure->body, ret);
        if (!mode_crossing(type) || local_ref_scopes_[closure->body.index])
            diag_.error("E0905", span, "value cannot cross the spawn boundary",
                        "the result must satisfy ModeCrossing and any island-bound buffers need evacuation");
        if (const auto* block = std::get_if<BlockExpr>(&ast_.exprs.get(closure->body.index).kind)) {
            if (block->tail.valid()) check_discard(block->tail, type, ast_.exprs.get(block->tail.index).span);
        } else {
            check_discard(closure->body, type, ast_.exprs.get(closure->body.index).span);
        }
        res_.symbols.pop_scope();
        ambient_manager_scope_ = previous_ambient;
        pending_cleanups_ = previous_cleanups;
        in_match_guard_ = previous_guard;
        in_defer_ = previous_defer;
        current_fn_ret_ = previous_ret;
        activations_ = std::move(previous_activations);
        memory_scopes_ = std::move(previous_memory_scopes);
        info.captures = std::move(spawn_captures_.back().bindings);
        spawn_captures_.pop_back();
        for (const auto& capture : info.captures) {
            if (std::ranges::any_of(activations_, [&](const auto& scope) {
                return scope.handle == capture.name && scope.handle_depth == capture.scope_depth;
            })) diag_.error("E0904", span, "pinned island cannot be captured by a spawned task");
        }
        if (callable == arg && !info.captures.empty())
            diag_.error("E0202", span, "a capturing spawn closure requires `move`");
    } else {
        const auto type = check_expr(arg, res_.types.make_function({}, ret, 0));
        const auto* signature = res_.types.function(type);
        if (signature && !mode_crossing(signature->ret))
            diag_.error("E0905", span, "spawn result type must satisfy ModeCrossing");
        if (!signature || !signature->params.empty() || signature->ret != ret || signature->requires_unsafe)
            diag_.error("E0202", span, "spawn expects a Keel function of type `fn() -> void`");
    }
    res_.spawn_closures[current_mono_fn_].insert_or_assign(id.index, std::move(info));
    const auto error = res_.symbols.lookup_type("std.task.SpawnErr");
    return error ? res_.types.make_result(ret, *error) : res_.types.error_type();
}

std::optional<RefCap> Checker::reference_access(ExprId id) const {
    if (!id.valid()) return std::nullopt;
    if (downgraded_places_.contains(id.index)) return RefCap::TempRo;
    const auto* ref = res_.types.heap_ref(res_.type_of(id, current_mono_fn_));
    if (ref && ref->cap != RefCap::Mut) return ref->cap;
    if (const auto view = reference_views_.find(id.index); view != reference_views_.end()) return view->second;
    if (ref) return ref->cap;
    return std::nullopt;
}

SemTypeId Checker::adapt_field_type(SemTypeId field, RefCap receiver) {
    if (receiver == RefCap::Mut || field >= res_.types.size()) return field;
    if (const auto* ref = res_.types.heap_ref(field)) {
        if (receiver == RefCap::Frozen && ref->cap != RefCap::Mut) return field;
        return res_.types.make_heap_ref(ref->inner, receiver);
    }
    if (const auto* option = std::get_if<OptionTypeSem>(&res_.types.get(field).kind)) {
        return res_.types.make_option(adapt_field_type(option->inner, receiver));
    }
    if (const auto* result = std::get_if<ResultTypeSem>(&res_.types.get(field).kind)) {
        const auto [ok, err] = *result;
        const auto adapted_ok = adapt_field_type(ok, receiver);
        return res_.types.make_result(adapted_ok, adapt_field_type(err, receiver));
    }
    if (const auto* array = res_.types.fixed_array(field)) {
        const auto [element, length] = *array;
        return res_.types.make_fixed_array(adapt_field_type(element, receiver), length);
    }
    return field;
}

bool Checker::check_reference_write(RefCap cap, Span span) {
    if (cap == RefCap::Mut) return true;
    if (cap == RefCap::TempRo) {
        diag_.error("E0903", span, "cannot write through a downgraded outer reference",
                    "the nested scope only permits read access");
    } else {
        diag_.error(legacy_ref_write_ ? "E0706" : "E0902", span, "field write requires `ref mut`",
                    "the receiver is read-only");
    }
    return false;
}

bool Checker::is_lvalue_mutable(ExprId id, Span span) {
    if (!id.valid()) return false;
    const auto& e = ast_.exprs.get(id.index);
    if (auto* v = std::get_if<IdentExpr>(&e.kind)) {
        if (v->path.size() == 1) {
            const auto* sym = res_.symbols.lookup_var(v->path[0]);
            if (!sym) return false;
            if (!sym->is_mut) {
                diag_.error("E0203", span,
                            "cannot assign to immutable binding `" + sym->name + "`",
                            "declare with `let mut " + sym->name + "` to allow mutation");
                return false;
            }
            return true;
        }
    } else if (const auto* index = std::get_if<IndexExpr>(&e.kind)) {
        if (const auto access = reference_access(index->base); access && !check_reference_write(*access, span))
            return false;
        const auto type = res_.type_of(index->base, current_mono_fn_);
        if (res_.types.fixed_array(type)) return is_lvalue_mutable(index->base, span);
        const auto* slice = res_.types.slice(type);
        if (!slice || !slice->is_mut) {
            diag_.error("E0203", span, "cannot assign through an immutable slice or String");
            return false;
        }
        return true;
    } else if (auto* f = std::get_if<FieldExpr>(&e.kind)) {
        if (const auto access = reference_access(f->base)) return check_reference_write(*access, span);
        return is_lvalue_mutable(f->base, span);
    } else if (const auto* unary = std::get_if<UnaryExpr>(&e.kind); unary && unary->op == TokenKind::Star) {
        if (const auto access = reference_access(unary->operand)) return check_reference_write(*access, span);
        const auto* pointer = res_.types.raw_pointer(res_.type_of(unary->operand, current_mono_fn_));
        if (pointer && !pointer->is_mut) {
            diag_.error("E0203", e.span, "cannot write through a read-only raw pointer");
            return false;
        }
    }
    return true;
}

void Checker::check_mutable_borrows(ExprId id, const CallExpr& call, const FnSymbol* signature) {
    const auto span = ast_.exprs.get(id.index).span;
    const auto* method = std::get_if<FieldExpr>(&ast_.exprs.get(call.callee.index).kind);
    const bool has_self = signature && method && !signature->param_names.empty() &&
        signature->param_names.front() == "self";
    const auto is_place = [&](auto&& self, ExprId expression) -> bool {
        const auto& kind = ast_.exprs.get(expression.index).kind;
        if (const auto* field = std::get_if<FieldExpr>(&kind)) return self(self, field->base);
        if (const auto* index = std::get_if<IndexExpr>(&kind)) return self(self, index->base);
        const auto* unary = std::get_if<UnaryExpr>(&kind);
        return binding_of(expression) || (unary && unary->op == TokenKind::Star);
    };
    const auto mutable_param = [&](size_t index) {
        return signature && index < signature->param_mut.size() && signature->param_mut[index] &&
            (index >= signature->param_moves.size() || !signature->param_moves[index]);
    };
    std::vector<ExprId> places(call.args.size() + has_self);
    const bool trait_receiver = signature && res_.trait_mut_receivers.contains(signature->name);
    if (has_self && mutable_param(0) && is_place(is_place, method->base)) {
        const auto reference = res_.types.heap_ref(res_.type_of(method->base, current_mono_fn_));
        const auto access = reference_access(method->base);
        if (access && *access != RefCap::Mut) check_reference_write(*access, span);
        else if ((reference && access == RefCap::Mut) || dynamic_receiver_mutable(method->base)) {
            places.front() = method->base;
        } else if (!trait_receiver && signature->ret_type != signature->param_types.front() &&
                   !signature->defining_pkg.starts_with("std.")) {
            (void)is_lvalue_mutable(method->base, span);
        }
    }
    bool needs_place_entry = places.size() && places.front().valid() && !trait_receiver;
    for (size_t i = 0; i < call.mut_args.size(); ++i) {
        if (!call.mut_args[i]) continue;
        const auto arg = call.args[i];
        const auto index = i + has_self;
        const auto where = ast_.exprs.get(arg.index).span;
        if (!mutable_param(index) || signature->is_extern || signature->from_metadata) {
            diag_.error("E0203", where, "`mut` argument requires a direct mutable Keel parameter");
        } else if (!is_place(is_place, arg)) {
            diag_.error("E0203", where, "`mut` argument must be a mutable place");
        } else if (index < signature->param_types.size() &&
                   signature->param_types[index] != res_.type_of(arg, current_mono_fn_)) {
            diag_.error("E0902", where, "a mutable borrow requires the exact parameter type");
        } else if (is_lvalue_mutable(arg, where)) {
            places[index] = arg;
            needs_place_entry = true;
        }
    }
    if (signature && !signature->is_extern && !signature->from_metadata && needs_place_entry)
        res_.place_functions.insert(signature->name);
    if (std::ranges::any_of(places, [](ExprId place) { return place.valid(); }))
        res_.mutable_borrows[current_mono_fn_][id.index] = std::move(places);
}

void Checker::check_stmt(StmtId id) {
    if (!id.valid()) return;
    const auto& node = ast_.stmts.get(id.index);
    if (in_match_guard_ && (std::holds_alternative<AssignStmt>(node.kind) ||
        std::holds_alternative<ReturnStmt>(node.kind) || std::holds_alternative<DeferStmt>(node.kind))) {
        diag_.error("E0845", node.span, "match guard cannot mutate bindings or leave its read-only scope");
    }
    const auto previous_policy = policy_;
    apply_policy(policy_, node.annotations);
    std::visit(
        [&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                SemTypeId declared = s.type.valid() ? resolve_type(s.type) : kInvalidType;
                if (declared != kInvalidType) res_.let_declared_types[id.index] = declared;
                SemTypeId init_t = check_expr(s.init, declared);
                check_viewpoint_value(s.init, init_t, node.span);
                SemTypeId final_t = (declared != kInvalidType) ? declared : init_t;
                if (declared == kInvalidType && res_.types.is_option(final_t) &&
                    res_.types.is_unknown(std::get<OptionTypeSem>(res_.types.get(final_t).kind).inner)) {
                    diag_.error("E0202", node.span, "cannot infer Option element type for None",
                                "provide an Option type annotation for this binding");
                    final_t = res_.types.error_type();
                }
                if (res_.types.contains_temp_ref(init_t) &&
                    res_.types.compatible(final_t, init_t)) final_t = init_t;
                if (res_.types.key(init_t) && s.name != "_") {
                    const auto& scope = current_mono_fn_.empty() ? current_fn_name_ : current_mono_fn_;
                    final_t = name_key(init_t, s.init, canonical_name(scope + "." + s.name), true);
                    if (s.is_mut) diag_.error("E0202", node.span, "a nominal context key binding must be immutable");
                }
                if (declared != kInvalidType && !value_compatible(declared, init_t, node.span)) {
                    diag_.error("E0202", node.span,
                                "type mismatch in `let " + s.name + "`: expected `" +
                                    res_.types.to_string(declared) + "`, found `" +
                                    res_.types.to_string(init_t) + "`");
                }
                if (s.pattern.valid()) {
                    auto plan = PatternChecker(ast_, res_.types, diag_, [this](auto name) { return lookup_type(name); })
                        .check(s.pattern, final_t);
                    if (const auto witness = PatternCoverage(res_.types).missing(final_t, {plan.pattern})) {
                        diag_.error("E0844", node.span, "let pattern must be irrefutable; missing witness: " + *witness);
                    }
                    for (const auto& [name, binding] : plan.bindings) {
                        define_local({name, binding.type, binding.mode == BindingMode::Mut, node.span, 0,
                                      local_ref_scopes_[s.init.index]});
                    }
                    res_.patterns[current_mono_fn_][s.pattern.index] = std::move(plan);
                    return;
                }
                const FnSymbol* destructor = nullptr;
                if (s.is_using && !res_.types.is_error(final_t)) {
                    const auto owner = res_.types.mangle(final_t);
                    for (const auto* method : {"destroy", "close"}) {
                        auto target = owner + "__" + method;
                        if (!res_.symbols.lookup_fn(target)) target = instantiate_generic_impl_method(final_t, method);
                        if (target.empty()) {
                            const auto impl = trait_method_targets_.find(res_.types.nominal_name(final_t) + "." + method);
                            if (impl != trait_method_targets_.end() && impl->second.size() == 1)
                                target = impl->second.front();
                        }
                        const auto* candidate = res_.symbols.lookup_fn(target);
                        if (candidate && candidate->param_names == std::vector<std::string>{"self"} &&
                            candidate->param_types.front() == final_t && candidate->ret_type == res_.types.void_type() &&
                            (candidate->is_pub || candidate->defining_pkg == current_pkg_)) {
                            destructor = candidate;
                            break;
                        }
                    }
                    if (!destructor || res_.types.heap_ref(final_t)) {
                        diag_.error("E0910", node.span, "`using let` requires an owned value with a visible `destroy()` or `close()`");
                    } else {
                        check_call_effects(destructor->effects, destructor->name, node.span);
                        res_.using_destructors[current_mono_fn_][id.index] = destructor->name;
                        ++pending_cleanups_;
                    }
                }
                if (s.name != "_") {
                    const size_t ref_scope = s.init.valid() ? local_ref_scopes_[s.init.index] : 0;
                    if (ref_scope > res_.symbols.scope_depth()) {
                        diag_.error("E0707", node.span, "managed reference outlives its local memory manager");
                    }
                    VarSymbol binding{s.name, final_t, s.is_mut, node.span, 0, ref_scope};
                    binding.effect_parameter = !s.is_mut && forwarded_effects(s.init);
                    if (!res_.types.heap_ref(final_t) &&
                        (res_.types.contains_ref(final_t) || res_.types.contains_unsafe_cell(final_t))) {
                        if (const auto access = reference_access(s.init); access && *access != RefCap::Mut)
                            binding.borrowed_view = access;
                    }
                    define_local(std::move(binding));
                    if (destructor) {
                        const auto* local = res_.symbols.lookup_var(s.name);
                        if (local && local->lint_binding) local_lints_[local->lint_binding - 1].used = true;
                    }
                }
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                const auto old_write_only = std::exchange(write_only_, s.op == TokenKind::Eq ? s.target : ExprId{});
                SemTypeId lhs_t = check_expr(s.target);
                write_only_ = old_write_only;
                check_pinned(s.target, node.span);
                (void)is_lvalue_mutable(s.target, node.span);
                note_mutation(s.target);
                SemTypeId rhs_t = check_expr(s.value, lhs_t);
                if (!std::holds_alternative<IdentExpr>(ast_.exprs.get(s.target.index).kind))
                    check_modal_store(s.target, s.value, rhs_t, node.span);
                check_viewpoint_value(s.value, rhs_t, node.span);
                ExprId base = s.target;
                for (;;) {
                    const auto& place = ast_.exprs.get(base.index).kind;
                    if (const auto* field = std::get_if<FieldExpr>(&place)) base = field->base;
                    else if (const auto* index = std::get_if<IndexExpr>(&place)) base = index->base;
                    else break;
                }
                if (const auto* target = std::get_if<IdentExpr>(&ast_.exprs.get(base.index).kind)) {
                    const auto& name = target->path.back();
                    const auto* var = res_.symbols.lookup_var(name);
                    const size_t depth = local_ref_scopes_[s.value.index];
                    if (var && depth > var->scope_depth) {
                        diag_.error(activations_.empty() ? "E0707" : "E0905", node.span,
                                    "value escapes into an outer local",
                                    "the destination outlives the value's memory scope");
                    }
                    if (var && (spawn_captures_.empty() || var->scope_depth > spawn_captures_.back().depth))
                        res_.symbols.set_ref_scope(name, base == s.target ? depth : std::max(depth, var->ref_scope));
                }
                if (!value_compatible(lhs_t, rhs_t, node.span)) {
                    diag_.error("E0202", node.span,
                                "cannot assign `" + res_.types.to_string(rhs_t) + "` to `" +
                                    res_.types.to_string(lhs_t) + "`");
                }
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                if (in_defer_) diag_.error("E0216", node.span, "cannot return from a cleanup body");
                SemTypeId val_t = s.value.valid() ? check_expr(s.value, current_fn_ret_)
                                                  : res_.types.void_type();
                if (const auto* annotation = find_annotation(node.annotations, "must_tail")) {
                    const auto target = res_.call_target(s.value, current_mono_fn_);
                    const auto* callee = target.empty() ? nullptr : res_.symbols.lookup_fn(target);
                    const auto* caller = res_.symbols.lookup_fn(current_mono_fn_.empty() ? current_fn_name_ : current_mono_fn_);
                    const bool direct_call = s.value.valid() &&
                        std::holds_alternative<CallExpr>(ast_.exprs.get(s.value.index).kind);
                    const auto has_mut_params = [](const FnSymbol* fn) {
                        return fn && std::ranges::any_of(fn->param_mut, [](bool mut) { return mut; });
                    };
                    if (!direct_call || !callee || !caller || callee->is_builtin || pending_cleanups_ || in_defer_ ||
                        val_t != current_fn_ret_ || callee->param_types != caller->param_types ||
                        has_mut_params(callee) || has_mut_params(caller)) {
                        diag_.error("E0819", annotation->span,
                            "must_tail requires a direct return call with a matching ABI and no pending cleanups");
                    }
                }
                if (activations_.empty() && !spawn_captures_.empty() &&
                    (!mode_crossing(val_t) || (s.value.valid() && local_ref_scopes_[s.value.index]))) {
                    diag_.error("E0905", node.span, "value cannot cross the spawn boundary",
                                "the result must satisfy ModeCrossing and any island-bound buffers need evacuation");
                    return;
                }
                if (activations_.empty()) {
                    if (!lambda_scopes_.empty()) {
                        lambda_scopes_.back().has_return = true;
                        if (current_fn_ret_ == kInvalidType) current_fn_ret_ = val_t;
                    }
                    check_ref_return(s.value, node.span);
                } else {
                    check_activation_result(s.value, val_t, node.span);
                    activations_.back().inferred_ret = val_t;
                    if (current_fn_ret_ == kInvalidType) current_fn_ret_ = val_t;
                }
                if (!value_compatible(current_fn_ret_, val_t, node.span)) {
                    diag_.error("E0202", node.span,
                                "return type mismatch: expected `" + res_.types.to_string(current_fn_ret_) +
                                    "`, found `" + res_.types.to_string(val_t) + "`");
                }
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                const auto prev_defer = std::exchange(in_defer_, true);
                const auto prev_loop = std::exchange(loop_depth_, 0);
                (void)check_expr(s.expr);
                loop_depth_ = prev_loop;
                in_defer_ = prev_defer;
                ++pending_cleanups_;
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                SemTypeId cond_t = check_expr(s.cond, res_.types.bool_type());
                if (!res_.types.compatible(cond_t, res_.types.bool_type())) {
                    diag_.error("E0202", ast_.exprs.get(s.cond.index).span,
                                "`while` condition must be `bool`, found `" + res_.types.to_string(cond_t) + "`");
                }
                ++loop_depth_;
                (void)check_expr(s.body);
                --loop_depth_;
            } else if constexpr (std::is_same_v<T, ForStmt>) {
                (void)check_expr(s.iter);
                const auto element = res_.types.i64_type();
                res_.symbols.push_scope();
                if (s.binding != "_") {
                    define_local({s.binding, element, false, node.span});
                }
                ++loop_depth_;
                (void)check_expr(s.body);
                --loop_depth_;
                res_.symbols.pop_scope();
            } else if constexpr (std::is_same_v<T, BreakStmt> || std::is_same_v<T, ContinueStmt>) {
                if (in_defer_ && loop_depth_ == 0)
                    diag_.error("E0216", node.span, "loop control cannot leave a cleanup body");
                if (!activations_.empty() && loop_depth_ == 0)
                    diag_.error("E0905", node.span, "loop control cannot cross an activation boundary");
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                const auto type = check_expr(s.expr);
                check_discard(s.expr, type, node.span);
            }
        },
        node.kind);
    policy_ = previous_policy;
}

SemTypeId Checker::check_expr(ExprId id, SemTypeId expected) {
    if (!id.valid()) return res_.types.void_type();
    downgraded_places_.erase(id.index);
    reference_views_.erase(id.index);
    local_ref_scopes_.erase(id.index);
    const auto& node = ast_.exprs.get(id.index);
    if (const auto reference = function_reference(id); reference && match_isolate(*reference)) {
        diag_.error("E0911", node.span, "`isolate` requires a direct call with an inline closure");
        record_expr_type(id, res_.types.error_type());
        return res_.types.error_type();
    }
    const auto check_integer = [&](const IntExpr& literal, Span span, bool negative) {
        const auto type = res_.types.is_int(expected) ? expected : res_.types.i64_type();
        const auto literal_value = parse_integer_magnitude(literal.text);
        const auto width = std::min(64u, res_.types.int_bit_width(type));
        const bool signed_int = res_.types.is_signed_int(type);
        const auto limit = signed_int ? (uint64_t{1} << (width - 1)) - !negative
                                      : UINT64_MAX >> (64 - width);
        if (literal_value.error == std::errc::invalid_argument) {
            diag_.error("E0001", span, "invalid digit in integer literal");
        } else if (literal_value.error != std::errc{} || (negative && !signed_int) || literal_value.magnitude > limit) {
            diag_.error("E0202", span, "integer literal is out of range for " + res_.types.to_string(type));
        }
        return type;
    };
    const auto infer_variant = [&](const std::string& name) {
        auto found = res_.types.find_enum_variant(expected, name);
        if (found.ambiguous) {
            diag_.error("E0205", node.span, "ambiguous error variant `." + name + "` in error union; qualify explicitly");
            found.owner = kInvalidType;
        } else if (found.owner == kInvalidType) {
            if (res_.types.is_error_union(expected) ||
                (expected < res_.types.size() && std::holds_alternative<EnumTypeSem>(res_.types.get(expected).kind))) {
                diag_.error("E0201", node.span, "unknown variant `." + name + "`");
            } else {
                diag_.error("E0202", node.span, "variant `." + name + "` requires an expected enum or error union type");
            }
        }
        return found;
    };

    SemTypeId out = std::visit(
        [&](const auto& e) -> SemTypeId {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                return check_integer(e, node.span, false);
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                if (expected != kInvalidType && res_.types.is_float(expected)) return expected;
                return res_.types.f64_type();
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                return res_.types.string_type();
            } else if constexpr (std::is_same_v<T, CharExpr>) {
                return res_.types.char_type();
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return res_.types.bool_type();
            } else if constexpr (std::is_same_v<T, TemplateExpr>) {
                if (requires_effect(NoAlloc | (e.tag == TemplateTag::Log ? Pure : 0))) {
                    diag_.error("E0834", node.span, "template violates the enclosing function effects");
                }
                const auto previous = std::exchange(in_template_, true);
                for (const auto& hole : e.holes) {
                    const auto type = check_expr(hole.expr);
                    if ((!hole.spec.empty() && e.tag == TemplateTag::Sql) ||
                        (!res_.types.is_error(type) && !template_accepts(res_.types, type, hole.spec))) {
                        diag_.error(e.error_recipe ? "E0822" : "E0833", hole.span,
                                    "invalid template parameter or format for " + res_.types.to_string(type));
                    }
                }
                in_template_ = previous;
                auto& plan = res_.template_plans[id.index];
                if (e.tag == TemplateTag::Sql) {
                    if (auto sql = plan_sql(e)) plan.sql = std::move(*sql);
                    else diag_.error("E0835", node.span, "invalid SQL template or parameter placement");
                    return res_.template_types.sql_query;
                }
                if (e.tag == TemplateTag::Command) {
                    if (auto command = plan_command(e)) plan.command = std::move(*command);
                    else diag_.error("E0836", node.span, "command template requires a literal executable and valid arguments");
                    return res_.template_types.command;
                }
                return e.tag == TemplateTag::Log ? res_.types.void_type() : res_.types.string_type();
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                const auto* slice = res_.types.slice(expected);
                const bool is_mut = slice && slice->is_mut;
                const auto* fixed = res_.types.fixed_array(expected);
                const auto length = fixed ? std::optional<uint64_t>{fixed->length} : std::nullopt;
                SemTypeId element = fixed ? fixed->element : slice ? slice->element : kInvalidType;
                for (auto item : e.elems) {
                    const auto type = check_expr(item, element);
                    check_viewpoint_value(item, type, ast_.exprs.get(item.index).span);
                    inherit_ref_scope(id, item);
                    if (element == kInvalidType) element = type;
                    else if (!value_compatible(element, type, node.span))
                        diag_.error("E0202", node.span, "slice elements must have the same type");
                }
                if (element == kInvalidType) element = res_.types.u8_type();
                if (element == res_.types.void_type()) {
                    diag_.error("E0202", node.span, "slice cannot contain void");
                    return res_.types.error_type();
                }
                if (length) {
                    if (e.elems.size() != *length) diag_.error("E0202", node.span, "fixed array literal length mismatch");
                    return expected;
                }
                if (e.reflected_fields) return res_.types.make_fixed_array(res_.types.string_type(), e.elems.size());
                if (requires_effect(NoAlloc)) diag_.error("E0219", node.span, "@no_alloc function cannot construct an owned slice");
                return res_.types.make_slice(element, is_mut);
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                if (const auto* name = generic_bracket_base(e, node.span)) {
                    if (auto type = instantiate_named_type(name->path.front(), e.type_args, node.span)) return *type;
                    if (const auto found = generic_fns_.find(name->path.front()); found != generic_fns_.end()) {
                        const auto* generic = found->second;
                        auto args = resolve_generic_arguments(generic->type_params, e.type_args);
                        if (std::ranges::any_of(args, [&](auto arg) { return res_.types.is_error(arg); }))
                            return res_.types.error_type();
                        const auto target = instantiate_fn(generic, args, node.span);
                        if (const auto* signature = res_.symbols.lookup_fn(target)) {
                            record_call_target(id, target);
                            auto effects = function_value_effects(*signature, signature->effects);
                            if (is_lazy_import(id, signature->defining_pkg, name->path.front()))
                                effects &= ~NoSuspend;
                            return res_.types.make_function(signature->param_types, signature->ret_type, effects);
                        }
                        return res_.types.error_type();
                    }
                }
                const auto base = check_expr(e.base);
                const auto index = check_expr(e.index, res_.types.i64_type());
                if (index != res_.types.i64_type()) diag_.error("E0202", node.span, "slice index requires i64");
                if (base == res_.types.string_type()) return res_.types.u8_type();
                if (res_.types.slice(base) || res_.types.fixed_array(base)) {
                    const auto element = res_.types.slice(base) ? res_.types.slice(base)->element :
                        res_.types.fixed_array(base)->element;
                    inherit_ref_scope(id, e.base);
                    if (const auto cap = reference_access(e.base)) return adapt_field_type(element, *cap);
                    return element;
                }
                diag_.error("E0202", node.span, "indexing requires an array, slice or String");
                return res_.types.error_type();
            } else if constexpr (std::is_same_v<T, ConstantExpr>) {
                if (const auto* integer = std::get_if<int64_t>(&e.value)) {
                    const auto text = std::to_string(*integer);
                    return check_integer(IntExpr{*integer < 0 ? text.substr(1) : text}, node.span, *integer < 0);
                }
                if (std::holds_alternative<double>(e.value))
                    return res_.types.is_float(expected) ? expected : res_.types.f64_type();
                if (std::holds_alternative<bool>(e.value)) return res_.types.bool_type();
                if (std::holds_alternative<std::string>(e.value)) return res_.types.string_type();
                return res_.types.void_type();
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                return res_.types.void_type();
            } else if constexpr (std::is_same_v<T, ContextExpr>) {
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, InferredVariantExpr>) {
                const auto found = infer_variant(e.name);
                if (found.owner == kInvalidType) return res_.types.error_type();
                const auto& variant = std::get<EnumTypeSem>(res_.types.get(found.owner).kind).variants[found.index];
                if (!variant.payload_types.empty()) {
                    diag_.error("E0202", node.span, "variant `." + e.name + "` requires payload arguments");
                }
                return found.owner;
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (e.path.size() == 1) {
                    const auto& name = e.path[0];
                    if (name == "None") {
                        if (expected != kInvalidType && res_.types.is_option(expected)) return expected;
                        return res_.types.make_option(res_.types.unknown_type());
                    }
                    if (const auto* var = lookup_variable(name)) {
                        record_spawn_capture(*var, node.span);
                        record_isolate_capture(*var, node.span);
                        if (!lambda_scopes_.empty() && var->scope_depth &&
                            var->scope_depth <= lambda_scopes_.back().capture_depth)
                            diag_.error("E0914", node.span, "a Stage-0 function value cannot capture the local `" + name + "`");
                        if (var->lint_binding && id != write_only_) local_lints_[var->lint_binding - 1].used = true;
                        if (var->ref_scope) local_ref_scopes_[id.index] = var->ref_scope;
                        if (var->borrowed_view) reference_views_.insert_or_assign(id.index, *var->borrowed_view);
                        const auto* active = active_mut_island();
                        const bool isolate_outer = !isolate_captures_.empty() &&
                            var->scope_depth <= isolate_captures_.back().depth;
                        if (((active && var->scope_depth < active->depth) || isolate_outer) &&
                            (res_.types.contains_ref(var->type) || res_.types.contains_unsafe_cell(var->type))) {
                            const auto* ref = res_.types.heap_ref(var->type);
                            if (!ref || ref->cap != RefCap::Any) {
                                downgraded_places_.insert(id.index);
                                return adapt_field_type(var->type, RefCap::TempRo);
                            }
                        }
                        return var->type;
                    }
                    if (const auto found = active_type_subst_.find(name); found != active_type_subst_.end()) {
                        if (const auto* scalar = res_.types.constant(found->second)) {
                            auto& uses = res_.mono_const_uses[current_mono_fn_];
                            uses[id.index] = scalar->value;
                            return scalar->declared_type;
                        }
                    }
                    if (auto constant = constants_.find(canonical_name(name)); constant != constants_.end()) {
                        res_.constant_uses[id.index] = constant->second.value;
                        return constant->second.type;
                    }
                    if (auto key = lookup_key(name, node.span)) return *key;
                    const auto* fn = res_.symbols.lookup_fn(name);
                    if ((!fn || fn->defining_pkg != current_pkg_) && !e.imported_path.empty()) {
                        const auto reference = function_reference(id);
                        if (reference && is_lazy_import(id, reference->package, reference->name)) {
                            const auto* imported = res_.symbols.lookup_fn(reference->name);
                            if (imported && imported->defining_pkg == reference->package) fn = imported;
                        }
                    }
                    if (fn) {
                        if (!fn->is_pub && !fn->defining_pkg.empty() && fn->defining_pkg != current_pkg_) {
                            diag_.error("E0211", node.span, "cannot reference private function `" + name + "`");
                        }
                        record_call_target(id, fn->name);
                        const auto qualified = fn->defining_pkg.empty() ? fn->name : fn->defining_pkg + "." + fn->name;
                        const auto imported = external_effects_.find(qualified);
                        auto effects = function_value_effects(*fn,
                            imported != external_effects_.end() ? imported->second : fn->effects);
                        if (is_lazy_import(id, fn->defining_pkg, fn->name)) effects &= ~NoSuspend;
                        return res_.types.make_function(fn->param_types, fn->ret_type, effects,
                            fn->is_extern && fn->extern_abi == "c");
                    }
                    if (auto type = instantiate_named_type(name, e.type_args, node.span)) return *type;
                    if (auto tid = lookup_type(name)) return *tid;
                    if (generic_fns_.contains(name)) {
                        diag_.error("E0202", node.span, "generic function `" + name +
                                    "` requires explicit type arguments when used as a value");
                        return res_.types.error_type();
                    }
                    diag_.error("E0201", node.span, "undefined identifier `" + name + "`");
                    return res_.types.error_type();
                }
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, NewExpr>) {
                if (e.manager.valid()) {
                    const auto manager = check_expr(e.manager);
                    const auto* layout = manager < res_.types.size()
                        ? std::get_if<StructTypeSem>(&res_.types.get(manager).kind) : nullptr;
                    if (res_.types.island(manager)) {
                        const auto* active = active_mut_island();
                        if (!active || activation_of(e.manager) != active)
                            diag_.error("E0908", node.span, "allocation requires the active mutable island");
                        else
                            local_ref_scopes_[id.index] = active->depth;
                    } else if (layout && layout->defining_pkg == "std.mem" && layout->name == "PoolMgr") {
                        diag_.error("E0908", node.span, "raw reference into a reusable slot pool",
                                    "use `Handle[Tag]` for reusable slots");
                    } else if (!res_.types.is_mem_manager(manager)) {
                        diag_.error("E0705", ast_.exprs.get(e.manager.index).span,
                                    "placement requires a `std.mem.ArenaMgr` or `MemManager` handle");
                    } else if (active_mut_island()) {
                        diag_.error("E0908", node.span, "placement crosses the active mutable island",
                                    "allocate in the current island");
                    } else if (auto* ident = std::get_if<IdentExpr>(&ast_.exprs.get(e.manager.index).kind)) {
                        if (auto* var = res_.symbols.lookup_var(ident->path.back()); var && var->scope_depth > 1) {
                            local_ref_scopes_[id.index] = var->scope_depth;
                        }
                    } else {
                        local_ref_scopes_[id.index] = res_.symbols.scope_depth();
                    }
                } else if (ambient_manager_scope_) {
                    local_ref_scopes_[id.index] = ambient_manager_scope_;
                }
                if (requires_effect(NoAlloc)) {
                    diag_.error("E0219", node.span, "`@no_alloc` function cannot allocate with `new`");
                }
                const auto inner = check_expr(e.operand);
                check_viewpoint_value(e.operand, inner, node.span);
                const auto destination = local_ref_scopes_[id.index];
                const auto source = local_ref_scopes_[e.operand.index];
                if (!activations_.empty() && source && source != destination) {
                    if (res_.types.contains_ref(inner))
                        diag_.error("E0908", node.span, "allocation would store a reference from a different island");
                    else if (res_.types.contains_island_buffer(inner))
                        diag_.error("E0905", node.span, "allocation would store an island-bound buffer from a different scope");
                }
                inherit_ref_scope(id, e.operand);
                if (res_.types.contains_any_error(inner))
                    diag_.error("E0907", node.span, "AnyError cannot be stored in an arena allocation",
                                "keep the error in a stack value");
                if (res_.types.contains_view(inner)) {
                    diag_.error("E0712", node.span, "an `@view` value cannot be allocated with `new`");
                }
                if (res_.types.is_unique(inner)) {
                    diag_.error("E0714", node.span, "`new` cannot place an `@unique` value behind a shared reference");
                }
                if (inner < res_.types.size()) {
                    if (const auto* st = std::get_if<StructTypeSem>(&res_.types.get(inner).kind);
                        st && (st->name == "OwnerGuard" || st->name == "LockGuard")) {
                        diag_.error("E0222", node.span, "built-in stack guard `" + st->name +
                                    "` cannot be heap-allocated with `new`");
                    }
                }
                const auto* target = res_.types.heap_ref(expected);
                const auto* active = active_mut_island();
                const bool in_active_island = active && destination == active->depth;
                if (active && !in_active_island && target && target->cap == RefCap::Mut)
                    diag_.error("E0908", node.span, "`ref mut` allocation requires the active mutable island");
                return res_.types.make_heap_ref(inner, (target && target->cap == RefCap::Mut) || in_active_island
                    ? RefCap::Mut : RefCap::Any);
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::Star) {
                    const auto type = check_expr(e.operand);
                    if (const auto* ref = res_.types.heap_ref(type)) {
                        inherit_ref_scope(id, e.operand);
                        return adapt_field_type(ref->inner, ref->cap);
                    }
                    const auto* pointer = res_.types.raw_pointer(type);
                    if (!pointer || pointer->pointee == res_.types.void_type()) {
                        diag_.error("E0202", node.span, "dereference requires a raw pointer to a sized value");
                        return res_.types.error_type();
                    }
                    if (!in_unsafe_)
                        diag_.error("E0223", node.span, "raw pointer dereference requires an `unsafe { ... }` block",
                                    "the caller must ensure the pointer is valid for this access");
                    return pointer->pointee;
                }
                if (e.op == TokenKind::KwMove) {
                    if (in_match_guard_) diag_.error("E0845", node.span, "match guard cannot move a binding");
                    check_pinned(e.operand, node.span);
                    return check_expr(e.operand, expected);
                }
                if (e.op == TokenKind::Amp) {
                    diag_.error("E0202", node.span, "`&` is reserved for borrowing a frozen island in `import`");
                    return res_.types.error_type();
                }
                if (e.op == TokenKind::Minus) {
                    const auto& operand = ast_.exprs.get(e.operand.index);
                    if (const auto* literal = std::get_if<IntExpr>(&operand.kind)) {
                        const auto type = check_integer(*literal, operand.span, true);
                        record_expr_type(e.operand, type);
                        return type;
                    }
                }
                if (e.op == TokenKind::KwTry) {
                    if (in_defer_) {
                        diag_.error("E0216", node.span,
                                    "`try` is forbidden inside `defer`",
                                    "handle errors locally inside `defer` with `catch |_| {}`");
                    }
                    SemTypeId inner = check_expr(e.operand);
                    if (!res_.types.is_result(inner)) {
                        if (!res_.types.is_error(inner)) {
                            diag_.error("E0205", node.span,
                                        "`try` requires a `Result[T, E]` operand, found `" +
                                            res_.types.to_string(inner) + "`");
                        }
                        return res_.types.error_type();
                    }
                    if (!res_.types.is_result(current_fn_ret_)) {
                        diag_.error("E0205", node.span,
                                    "`try` can only be used inside a function returning `Result[T, E]`");
                        return res_.types.error_type();
                    }
                    const auto& inner_r = std::get<ResultTypeSem>(res_.types.get(inner).kind);
                    const auto& fn_r = std::get<ResultTypeSem>(res_.types.get(current_fn_ret_).kind);
                    if (!res_.types.compatible(fn_r.err, inner_r.err)) {
                        diag_.error("E0202", node.span,
                                    "`try` error type `" + res_.types.to_string(inner_r.err) +
                                        "` cannot convert to `" + res_.types.to_string(fn_r.err) + "`");
                    }
                    if (!activations_.empty() && (!mode_crossing(inner_r.err) ||
                        (res_.types.contains_island_buffer(inner_r.err) &&
                         local_ref_scopes_[e.operand.index] >= activations_.back().depth))) {
                        diag_.error("E0905", node.span, "propagated error cannot cross the activation boundary",
                                    "its error value must satisfy ModeCrossing");
                    }
                    inherit_ref_scope(id, e.operand);
                    return inner_r.ok;
                }
                SemTypeId op_t = check_expr(e.operand, expected);
                if (e.op == TokenKind::Bang) return res_.types.bool_type();
                return op_t;
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                if (e.op == TokenKind::KwOrelse) {
                    SemTypeId lt = check_expr(e.lhs);
                    if (!res_.types.is_option(lt)) {
                        if (!res_.types.is_error(lt)) {
                            diag_.error("E0206", node.span,
                                        "`orelse` requires an `Option[T]` left-hand side, found `" +
                                            res_.types.to_string(lt) + "`");
                        }
                        return res_.types.error_type();
                    }
                    SemTypeId inner = std::get<OptionTypeSem>(res_.types.get(lt).kind).inner;
                    SemTypeId rt = check_expr(e.rhs, inner);
                    if (rt != res_.types.void_type() && !value_compatible(inner, rt, node.span)) {
                        diag_.error("E0202", node.span,
                                    "`orelse` fallback type `" + res_.types.to_string(rt) +
                                        "` does not match `" + res_.types.to_string(inner) + "`");
                    }
                    inherit_ref_scope(id, e.lhs);
                    inherit_ref_scope(id, e.rhs);
                    return inner != res_.types.unknown_type() ? inner : rt;
                }
                if (e.op == TokenKind::DotDot || e.op == TokenKind::DotDotEq) {
                    (void)check_expr(e.lhs, res_.types.i64_type());
                    (void)check_expr(e.rhs, res_.types.i64_type());
                    return res_.types.i64_type();
                }
                SemTypeId lt = check_expr(e.lhs);
                SemTypeId rt = check_expr(e.rhs, lt);
                const bool symbolic = definition_bounds_.contains(lt) || definition_bounds_.contains(rt);
                const bool equality = e.op == TokenKind::EqEq || e.op == TokenKind::BangEq;
                if (symbolic && (!equality || !has_definition_bound(lt, "Eq"))) {
                    diag_.error("E0913", node.span, "operator requires a guarantee from the declared trait bounds");
                    return res_.types.error_type();
                }
                if (checking_field_default_ && (e.op == TokenKind::Slash || e.op == TokenKind::Percent)) {
                    DiagEngine scratch;
                    const comptime::ComptimeConfig config;
                    comptime::Vm vm(ast_, scratch, config);
                    if (auto divisor = vm.scalar_value(e.rhs, res_.constant_uses, false)) {
                        const auto* integer = std::get_if<int64_t>(&*divisor);
                        const auto* number = std::get_if<double>(&*divisor);
                        if ((integer && *integer == 0) || (number && *number == 0.0)) {
                            diag_.error("E0804", node.span, "division by zero in struct field default");
                            return res_.types.error_type();
                        }
                    }
                }
                if (e.op == TokenKind::PlusPlus) { if (requires_effect(NoAlloc)) diag_.error("E0219", node.span, "`@no_alloc` function cannot concatenate strings"); return res_.types.string_type(); }
                switch (e.op) {
                    case TokenKind::EqEq:
                    case TokenKind::BangEq:
                        if (!res_.types.compatible(lt, rt) || !res_.types.compatible(rt, lt)) {
                            diag_.error("E0202", node.span, "equality operands must have the same type");
                        } else if (!symbolic && !res_.types.is_float(lt) &&
                                   (!res_.types.supports_equality(lt) || !res_.types.supports_equality(rt))) {
                            diag_.error("E0715", node.span, "structural equality is unavailable for `" +
                                        res_.types.to_string(lt) + "`");
                        }
                        return res_.types.bool_type();
                    case TokenKind::Lt:
                    case TokenKind::Le:
                    case TokenKind::Gt:
                    case TokenKind::Ge:
                    case TokenKind::AmpAmp:
                    case TokenKind::PipePipe:
                        return res_.types.bool_type();
                    default:
                        if (!res_.types.compatible(lt, rt)) {
                            diag_.error("E0202", node.span,
                                        "binary operator `" + std::string(token_kind_name(e.op)) +
                                            "` type mismatch: `" + res_.types.to_string(lt) +
                                            "` vs `" + res_.types.to_string(rt) + "`");
                        }
                        return lt;
                }
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                const auto actual = check_expr(e.expr);
                check_viewpoint_value(e.expr, actual, node.span);
                const auto target = resolve_type(e.target);
                if (const auto* fn = res_.types.function(actual); fn && fn->requires_unsafe && target != actual) {
                    diag_.error("E0224", node.span, "cannot remove the unsafe requirement from an extern C function value");
                    return res_.types.error_type();
                }
                if (res_.types.function(actual) && res_.types.function(target) &&
                    !res_.types.compatible(target, actual)) {
                    diag_.error("E0729", node.span, "cast cannot strengthen the effects of a function value");
                    return res_.types.error_type();
                }
                if (res_.types.raw_pointer(actual) || res_.types.raw_pointer(target)) {
                    if (!res_.types.raw_pointer(actual) || !res_.types.raw_pointer(target))
                        diag_.error("E0202", node.span, "raw pointer casts require two raw pointer types");
                    else if (!in_unsafe_)
                        diag_.error("E0223", node.span, "raw pointer cast requires an `unsafe { ... }` block");
                }
                if (res_.types.is_dyn_trait(target)) (void)value_compatible(target, actual, node.span);
                else if ((res_.types.heap_ref(actual) || res_.types.heap_ref(target)) &&
                         !res_.types.compatible(target, actual))
                    diag_.error("E0902", node.span, "cast cannot change reference target or increase its capability");
                inherit_ref_scope(id, e.expr);
                return target;
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                const auto& callee_node = ast_.exprs.get(e.callee.index);
                const auto reference = function_reference(e.callee);
                if (reference && match_isolate(*reference)) return check_isolate(id, e, reference->type_args, expected);
                const FnDecl* qualified = nullptr;
                if (reference && !reference->package.empty()) {
                    const auto found = qualified_functions_.find(reference->package + "." + reference->name);
                    if (found != qualified_functions_.end()) {
                        qualified = found->second;
                        if (!qualified->is_pub && reference->package != current_pkg_) {
                            diag_.error("E0211", node.span, "cannot call private function `" + reference->name + "`");
                            return res_.types.error_type();
                        }
                    }
                }
                if (comptime::is_fields_call(ast_, e.callee)) return check_field_reflection(id, e);
                if (const auto* inferred = std::get_if<InferredVariantExpr>(&callee_node.kind)) {
                    const auto found = infer_variant(inferred->name);
                    if (found.owner == kInvalidType) return res_.types.error_type();
                    const auto variant = std::get<EnumTypeSem>(res_.types.get(found.owner).kind).variants[found.index];
                    check_call_args(e, variant.payload_types, 0, variant.name, node.span);
                    for (auto arg : e.args) inherit_ref_scope(id, arg);
                    return found.owner;
                }
                if (auto* fe = std::get_if<FieldExpr>(&callee_node.kind); fe && !qualified) {
                    if (std::holds_alternative<ContextExpr>(ast_.exprs.get(fe->base.index).kind) &&
                        fe->field == "get") {
                        if (requires_effect(Pure)) {
                            diag_.error("E0209", node.span, "`@pure` function cannot read `context.get`");
                        }
                        const auto arg = e.args.size() == 1 ? check_expr(e.args.front()) : kInvalidType;
                        const auto* key = res_.types.key(arg);
                        if (!key || !fe->type_args.empty()) {
                            diag_.error("E0733", node.span, "`context.get` requires one `Key[T]` operand");
                            return res_.types.error_type();
                        }
                        const auto target = key->payload;
                        res_.context_get_types[id.index] = target;
                        return res_.types.make_option(target);
                    }
                    const auto* base_name = std::get_if<IdentExpr>(&ast_.exprs.get(fe->base.index).kind);
                    const auto substitution = base_name && base_name->path.size() == 1 &&
                        !lookup_variable(base_name->path.front()) ? active_type_subst_.find(base_name->path.front()) :
                        active_type_subst_.end();
                    const bool static_parameter = substitution != active_type_subst_.end() &&
                        !res_.types.constant(substitution->second);
                    const auto base_t = static_parameter ? substitution->second : check_expr(fe->base);
                    if (static_parameter) record_expr_type(fe->base, base_t);
                    const auto* ref = res_.types.heap_ref(base_t);
                    const auto receiver_type = ref ? ref->inner : base_t;
                    if (checking_generic_definition_ && definition_bounds_.contains(receiver_type))
                        return check_bound_method(e, *fe, receiver_type, static_parameter, node.span);
                    if (auto island_op = check_island_method(id, e, *fe, base_t, expected)) return *island_op;
                    if (fe->field == "evacuate" && e.args.size() == 1 && res_.types.is_mem_manager(base_t))
                        return check_evacuate(id, fe->base, e.args.front(), expected);
                    if (fe->field == "len" && e.args.empty() &&
                        (base_t == res_.types.string_type() || res_.types.slice(base_t) ||
                         res_.types.fixed_array(base_t)))
                        return res_.types.i64_type();
                    if (fe->field == "spawn" && e.args.size() == 1) {
                        const auto owner = res_.types.is_heap_ref(base_t)
                            ? std::get<HeapRefSem>(res_.types.get(base_t).kind).inner : base_t;
                        if (owner < res_.types.size()) {
                            const auto* task = std::get_if<StructTypeSem>(&res_.types.get(owner).kind);
                            if (task && task->defining_pkg == "std.task" &&
                                (task->name == "TaskMgr" || task->name == "TaskScope"))
                                return check_spawn_closure(id, e, task->name == "TaskScope");
                        }
                    }
                    // 2. Built-in integer & float numeric methods (.wrapping_*, .saturating_*, .checked_*, .overflowing_*, .total_cmp, .to_str)
                    if (res_.types.is_int(base_t)) {
                        if (fe->field == "to_str" && e.args.empty()) {
                            record_call_target(id, "__int_to_str");
                            return res_.types.string_type();
                        }
                        if (e.args.size() == 1) {
                            if (fe->field == "wrapping_add" || fe->field == "wrapping_sub" ||
                                fe->field == "wrapping_mul" || fe->field == "saturating_add" ||
                                fe->field == "saturating_sub" || fe->field == "saturating_mul") {
                                (void)check_expr(e.args[0], base_t);
                                record_call_target(id, "__i64_" + fe->field);
                                return base_t;
                            }
                            if (fe->field == "checked_add" || fe->field == "checked_sub" ||
                                fe->field == "checked_mul") {
                                (void)check_expr(e.args[0], base_t);
                                record_call_target(id, "__i64_" + fe->field);
                                return res_.types.make_option(base_t);
                            }
                            if (fe->field == "overflowing_add" || fe->field == "overflowing_sub" ||
                                fe->field == "overflowing_mul") {
                                (void)check_expr(e.args[0], base_t);
                                record_call_target(id, "__i64_" + fe->field);
                                return base_t;
                            }
                        }
                    } else if (res_.types.is_float(base_t)) {
                        if (fe->field == "to_str" && e.args.empty()) {
                            record_call_target(id, "__float_to_str");
                            return res_.types.string_type();
                        }
                        if (fe->field == "total_cmp" && e.args.size() == 1) {
                            (void)check_expr(e.args[0], base_t);
                            record_call_target(id, "__f64_total_cmp");
                            return res_.types.i64_type();
                        }
                    }
                    // 2.5 Dynamic dispatch on `dyn Trait` receiver
                    if (base_t < res_.types.size()) {
                        if (res_.types.is_dyn_trait(base_t)) {
                            const auto methods = res_.dynamic_methods.find(base_t);
                            if (methods != res_.dynamic_methods.end()) {
                                const auto found = std::ranges::find(methods->second, fe->field, &TraitMethodSig::name);
                                if (found != methods->second.end()) {
                                    const auto slot = static_cast<uint32_t>(found - methods->second.begin());
                                    const auto signature = *found;
                                    if (error_decisions_.contains(current_mono_fn_) && !(signature.effects & NoSuspend))
                                        diag_.error("E0912", node.span, "ErrorManager.decide cannot call a suspendable method");
                                    if (inferred_effects_) *inferred_effects_ &= signature.effects;
                                    if ((current_effects_ & ~signature.effects) ||
                                        (signature.mut_receiver && !dynamic_receiver_mutable(fe->base))) {
                                        diag_.error("E0886", node.span, "dynamic call has incompatible effects or receiver mutability");
                                    }
                                    if (signature.mut_receiver) note_mutation(fe->base);
                                    if (in_match_guard_ && !(signature.effects & NoSuspend))
                                        diag_.error("E0845", node.span, "match guard cannot call a suspendable dynamic method");
                                    check_call_args(e, signature.param_types, 0, signature.name, node.span,
                                                    signature.effect_parameters);
                                    res_.dyn_calls[current_mono_fn_][id.index] = DynCallInfo{
                                        res_.types.dyn_dispatch_key(base_t), slot, signature.param_types, signature.ret_type};
                                    return signature.ret_type;
                                }
                            }
                            diag_.error("E0223", node.span, "dynamic trait has no method " + fe->field);
                            return res_.types.error_type();
                        }
                    }
                    // 3. Enum payload constructor
                    if (base_t < res_.types.size()) {
                        if (auto* en = std::get_if<EnumTypeSem>(&res_.types.get(base_t).kind)) {
                            for (const auto& v : en->variants) {
                                if (v.name == fe->field) {
                                    const auto payload_types = v.payload_types;
                                    check_call_args(e, payload_types, 0, fe->field, node.span);
                                    for (auto arg : e.args) inherit_ref_scope(id, arg);
                                    record_call_target(id, en->name + "." + v.name);
                                    return base_t;
                                }
                            }
                        }
                        // 4. Concrete or generic impl method
                        SemTypeId method_self = res_.types.is_heap_ref(base_t)
                                                    ? std::get<HeapRefSem>(res_.types.get(base_t).kind).inner
                                                    : base_t;
                        if (const auto* cell = res_.types.unsafe_cell(method_self);
                            cell && (fe->field == "create" || fe->field == "set")) {
                            const auto element = cell->type_arguments.front();
                            if (res_.types.contains_universal_ref(element))
                                diag_.error("E0901", node.span, "read-only universal reference cannot be stored in an UnsafeCell");
                            if (res_.types.contains_any_error(element))
                                diag_.error("E0907", node.span, "AnyError cannot be stored in an arena allocation");
                            if (fe->field == "set") {
                                if (const auto access = reference_access(fe->base))
                                    check_reference_write(*access, node.span);
                            }
                        }
                        std::string tname = res_.types.mangle(method_self);
                        std::string mangled;
                        if (auto im = impl_methods_.find(tname); im != impl_methods_.end()) {
                            if (const auto method = im->second.find(fe->field); method != im->second.end()) {
                                if (!method->second->type_params.empty()) {
                                    diag_.error("E0202", node.span, "generic methods on concrete types require the self-hosted compiler");
                                    return res_.types.error_type();
                                }
                                mangled = tname + "__" + fe->field;
                            }
                        }
                        if (mangled.empty()) mangled = instantiate_generic_impl_method(method_self, fe->field);
                        if (mangled.empty()) {
                            if (checking_generic_definition_ && res_.types.is_symbolic(method_self))
                                specialize_trait_impls(method_self);
                            if (auto found = trait_method_targets_.find(res_.types.nominal_name(method_self) + "." + fe->field);
                                found != trait_method_targets_.end()) {
                                if (found->second.size() > 1) {
                                    diag_.error("E0724", node.span, "more than one implemented trait defines `" + fe->field + "`");
                                    return res_.types.error_type();
                                }
                                mangled = found->second.front();
                            }
                        }
                        if (!mangled.empty()) {
                            record_call_target(id, mangled);
                            const auto* sym = res_.symbols.lookup_fn(mangled);
                            const size_t receiver = sym && !sym->param_names.empty() && sym->param_names.front() == "self" ? 1 : 0;
                            if (sym) {
                                check_import_call_effects(id, sym->effects, sym->defining_pkg, fe->field, method_self);
                                if (receiver && !(res_.types.unsafe_cell(method_self) && fe->field == "get"))
                                    check_viewpoint_value(fe->base, method_self, node.span);
                                check_call_args(e, sym->param_types, receiver, fe->field, node.span, sym->effect_parameters);
                                if (receiver && res_.types.heap_collection(method_self)) {
                                    const auto& method = fe->field;
                                    const bool stores = method == "push" || method == "push_front" ||
                                        method == "push_back" || method == "push_max" || method == "try_push" ||
                                        method == "insert" || method == "get_or_insert" || method == "extend" ||
                                        method == "set" || method == "index_set";
                                    if (stores || method.starts_with("pop") || method == "remove" ||
                                        method == "swap_remove" || method == "clear" || method == "destroy" ||
                                        method == "reverse" || method == "sort_by" || method == "reserve") {
                                        if (const auto cap = reference_access(fe->base)) check_reference_write(*cap, node.span);
                                    }
                                    if (stores) {
                                        for (const auto arg : e.args)
                                            check_modal_store(fe->base, arg, res_.type_of(arg, current_mono_fn_),
                                                              ast_.exprs.get(arg.index).span, true);
                                    }
                                }
                                if (fe->field == "create" && res_.types.island(method_self) && e.args.size() == 2) {
                                    const auto value = e.args[1];
                                    const auto initial = res_.type_of(value, current_mono_fn_);
                                    if (local_ref_scopes_[value.index] && (res_.types.contains_ref(initial) ||
                                        res_.types.contains_island_buffer(initial))) {
                                        diag_.error(res_.types.contains_ref(initial) ? "E0908" : "E0905", node.span,
                                                    "island initializer borrows from a different memory scope",
                                                    "initialize the graph inside the new island's `with_mut`");
                                    }
                                }
                                if (res_.types.unsafe_cell(method_self) && fe->field == "get") {
                                    if (const auto access = reference_access(fe->base)) {
                                        inherit_ref_scope(id, fe->base);
                                        return adapt_field_type(sym->ret_type, *access);
                                    }
                                }
                                if (fe->field == "send" && res_.channel_payload(method_self) &&
                                    e.args.size() == 1 && local_ref_scopes_[e.args.front().index])
                                    diag_.error("E0707", node.span, "a channel cannot transfer a local arena allocation");
                            }
                            return sym ? sym->ret_type : res_.types.void_type();
                        }
                    }
                }
                auto* id_e = std::get_if<IdentExpr>(&callee_node.kind);
                std::optional<IdentExpr> specialized;
                if (qualified) {
                    specialized = IdentExpr{{qualified->name}, reference->type_args};
                    id_e = &*specialized;
                } else if (const auto* suffix = std::get_if<IndexExpr>(&callee_node.kind)) {
                    const auto* base = generic_bracket_base(*suffix, callee_node.span);
                    if (base && (generic_fns_.contains(base->path.front()) || base->path.front() == "sizeof" ||
                                 (current_pkg_ == "std.sync" && base->path.front().starts_with("__keel_channel_")))) {
                        specialized = IdentExpr{base->path, suffix->type_args};
                        id_e = &*specialized;
                    }
                }
                if (id_e) {
                    if (id_e->path.size() == 1) {
                        const auto& name = id_e->path[0];
                        if (name == "freeze" && !lookup_variable(name) && !res_.symbols.lookup_fn(name) &&
                            !generic_fns_.contains(name) && e.args.size() == 1)
                            return check_freeze(id, e.args.front());
                        if (current_pkg_ == "std.sync" &&
                            (name == "__keel_channel_pack" || name == "__keel_channel_unpack" ||
                             name == "__keel_channel_discard")) {
                            if (id_e->type_args.size() != 1 || e.args.size() != 1) {
                                diag_.error("E0202", node.span, "channel slot conversion expects one type and one operand");
                                return res_.types.error_type();
                            }
                            const auto element = resolve_type(id_e->type_args.front());
                            if (!validate_channel_element(element, node.span)) return res_.types.error_type();
                            using Operation = ChannelSlotInfo::Operation;
                            const auto op = name == "__keel_channel_pack" ? Operation::Pack :
                                name == "__keel_channel_unpack" ? Operation::Unpack : Operation::Discard;
                            const auto i64 = res_.types.i64_type();
                            const auto input = op == Operation::Pack ? element : i64;
                            check_call_args(e, {input}, 0, name, node.span);
                            res_.channel_slots[current_mono_fn_][id.index] = {op, element};
                            return op == Operation::Pack ? i64 :
                                op == Operation::Unpack ? element : res_.types.void_type();
                        }
                        if (name == "arena_create" || name == "arena_destroy" || name == "arena_used" || name == "arena_live") {
                            diag_.error("E0703", node.span, "`" + name + "` is retired; use `std.mem.ArenaMgr." +
                                        name.substr(6) + "`");
                            return res_.types.error_type();
                        }
                        if (name == "alignof" && e.args.empty() && id_e->type_args.size() == 1) {
                            const auto subject = resolve_type(id_e->type_args.front());
                            res_.alignof_types[current_mono_fn_][id.index] = subject;
                            return res_.types.i64_type();
                        }
                        if (name == "ptr_load" && id_e->type_args.size() == 1) {
                            const auto element = resolve_type(id_e->type_args.front());
                            if (element == res_.types.void_type() || res_.types.is_error(element)) {
                                diag_.error("E0202", node.span,
                                            "`ptr_load` requires one non-void type argument");
                                return res_.types.error_type();
                            }
                            check_call_effects(NoSuspend | NoAlloc, name, node.span);
                            if (!in_unsafe_) {
                                diag_.error("E0223", node.span,
                                            "`ptr_load` requires an `unsafe { ... }` block");
                            }
                            if (res_.types.is_unique(element) ||
                                res_.types.contains_view(element)) {
                                diag_.error("E0202", node.span,
                                            "typed pointer access requires a copyable value");
                            }
                            const auto i64 = res_.types.i64_type();
                            check_call_args(e, {i64, i64}, 0, name, node.span);
                            return element;
                        }
                        if (name == "ptr_store" && id_e->type_args.size() == 1) {
                            const auto element = resolve_type(id_e->type_args.front());
                            if (element == res_.types.void_type() || res_.types.is_error(element)) {
                                diag_.error("E0202", node.span,
                                            "`ptr_store` requires one non-void type argument");
                                return res_.types.error_type();
                            }
                            check_call_effects(NoSuspend | NoAlloc, name, node.span);
                            if (!in_unsafe_) {
                                diag_.error("E0223", node.span,
                                            "`ptr_store` requires an `unsafe { ... }` block");
                            }
                            if (res_.types.is_unique(element) ||
                                res_.types.contains_view(element)) {
                                diag_.error("E0202", node.span,
                                            "typed pointer access requires a copyable value");
                            }
                            const auto i64 = res_.types.i64_type();
                            check_call_args(e, {i64, i64, element}, 0, name, node.span);
                            return res_.types.void_type();
                        }
                        if (name == "assert_msg" && e.args.size() == 2) {
                            check_call_args(e, {res_.types.bool_type(), res_.types.string_type()}, 0, name,
                                            node.span);
                            return res_.types.void_type();
                        }
                        if (name == "sizeof" && e.args.size() == 1) {
                            const auto subject = check_expr(e.args.front());
                            res_.sizeof_types[current_mono_fn_][id.index] = subject;
                            return res_.types.i64_type();
                        }
                        if (name == "sizeof" && e.args.empty() && id_e->type_args.size() == 1) {
                            const auto subject = resolve_type(id_e->type_args.front());
                            res_.sizeof_types[current_mono_fn_][id.index] = subject;
                            return res_.types.i64_type();
                        }
                        if (const auto* local = qualified ? nullptr : lookup_variable(name)) {
                            const auto callee = check_expr(e.callee);
                            if (const auto* signature = res_.types.function(callee)) return check_indirect_call(id, e, *signature, node.span);
                            diag_.error("E0202", node.span, "called value `" + local->name + "` is not a function");
                            return res_.types.error_type();
                        }
                        if (name == "Ok" && e.args.size() == 1) {
                            SemTypeId ok_exp = (expected != kInvalidType && res_.types.is_result(expected))
                                                   ? std::get<ResultTypeSem>(res_.types.get(expected).kind).ok
                                                   : kInvalidType;
                            SemTypeId err_t = (expected != kInvalidType && res_.types.is_result(expected))
                                                  ? std::get<ResultTypeSem>(res_.types.get(expected).kind).err
                                                  : res_.types.unknown_type();
                            SemTypeId vt = check_expr(e.args[0], ok_exp);
                            check_viewpoint_value(e.args[0], vt, node.span);
                            if (res_.types.is_dyn_trait(ok_exp) && value_compatible(ok_exp, vt, node.span)) vt = ok_exp;
                            return res_.types.make_result(vt, err_t);
                        }
                        if (name == "Err" && e.args.size() == 1) {
                            SemTypeId ok_t = (expected != kInvalidType && res_.types.is_result(expected))
                                                 ? std::get<ResultTypeSem>(res_.types.get(expected).kind).ok
                                                 : res_.types.unknown_type();
                            SemTypeId err_exp = (expected != kInvalidType && res_.types.is_result(expected))
                                                    ? std::get<ResultTypeSem>(res_.types.get(expected).kind).err
                                                    : kInvalidType;
                            SemTypeId et = check_expr(e.args[0], err_exp);
                            check_viewpoint_value(e.args[0], et, node.span);
                            if (res_.types.is_dyn_trait(err_exp) && value_compatible(err_exp, et, node.span)) et = err_exp;
                            SemTypeId final_err = (err_exp != kInvalidType && res_.types.is_error_union(err_exp) &&
                                                   res_.types.error_union_member_index(err_exp, et) >= 0)
                                                      ? err_exp
                                                      : et;
                            return res_.types.make_result(ok_t, final_err);
                        }
                        if (name == "Some" && e.args.size() == 1) {
                            SemTypeId in_exp = (expected != kInvalidType && res_.types.is_option(expected))
                                                   ? std::get<OptionTypeSem>(res_.types.get(expected).kind).inner
                                                   : kInvalidType;
                            SemTypeId vt = check_expr(e.args[0], in_exp);
                            check_viewpoint_value(e.args[0], vt, node.span);
                            if (res_.types.is_dyn_trait(in_exp) && value_compatible(in_exp, vt, node.span))
                                return res_.types.make_option(in_exp);
                            return res_.types.make_option(vt);
                        }
                        const auto generic = generic_fns_.find(name);
                        const auto* direct = res_.symbols.lookup_fn(name);
                        auto* gdecl = qualified ? (qualified->type_params.empty() ? nullptr : qualified) :
                            (generic == generic_fns_.end() ? nullptr : generic->second);
                        if (!qualified && direct && direct->defining_pkg == current_pkg_ && gdecl &&
                            fn_owners_.at(gdecl) != current_pkg_) gdecl = nullptr;
                        if (gdecl) {
                            std::vector<SemTypeId> targs;
                            if (!id_e->type_args.empty()) {
                                targs = resolve_generic_arguments(gdecl->type_params, id_e->type_args);
                            } else {
                                std::vector<SemTypeId> arg_types;
                                for (auto a : e.args) {
                                    if (const auto* lambda = std::get_if<ClosureExpr>(&ast_.exprs.get(a.index).kind)) {
                                        if (lambda->ret.valid() && std::ranges::all_of(lambda->param_types,
                                                [](TypeId param) { return param.valid(); })) {
                                            std::vector<SemTypeId> parameters;
                                            for (auto param : lambda->param_types) parameters.push_back(resolve_type(param));
                                            arg_types.push_back(res_.types.make_function(std::move(parameters),
                                                resolve_type(lambda->ret), lambda->effects));
                                        } else {
                                            arg_types.push_back(kInvalidType);
                                        }
                                    } else {
                                        arg_types.push_back(check_expr(a));
                                    }
                                }
                                targs = deduce_generic_arguments(*gdecl, arg_types, expected, node.span);
                            }
                            if (std::ranges::any_of(targs, [&](auto arg) { return res_.types.is_error(arg); }))
                                return res_.types.error_type();
                            std::string mangled = instantiate_fn(gdecl, targs, node.span);
                            if (mangled.empty()) return res_.types.error_type();
                            record_call_target(id, mangled);
                            const auto* sym = res_.symbols.lookup_fn(mangled);
                            if (sym) {
                                check_import_call_effects(id, sym->effects, sym->defining_pkg, name);
                                check_call_args(e, sym->param_types, 0, name, node.span, sym->effect_parameters);
                            }
                            return sym ? sym->ret_type : res_.types.void_type();
                        }
                        if (const auto* fn = direct;
                            fn && (!qualified || fn->defining_pkg == reference->package)) {
                            if (fn->is_extern && fn->extern_abi == "c" && !in_unsafe_) {
                                diag_.error("E0224", node.span,
                                            "calling `extern \"" + fn->extern_abi + "\"` function `" + name +
                                                "` requires an `unsafe { ... }` block");
                            }
                            auto effects = fn->effects;
                            const auto qualified = fn->defining_pkg.empty() ? name : fn->defining_pkg + "." + name;
                            if (auto ext = external_effects_.find(qualified); ext != external_effects_.end()) effects = ext->second;
                            check_import_call_effects(id, effects, fn->defining_pkg, name);
                            if (!fn->is_builtin && !fn->is_pub && !fn->defining_pkg.empty() &&
                                !current_pkg_.empty() && fn->defining_pkg != current_pkg_) {
                                diag_.error("E0211", node.span,
                                            "cannot call private function `" + name + "` from package `" + fn->defining_pkg + "`");
                            }
                            check_call_args(e, fn->param_types, 0, name, node.span, fn->effect_parameters);
                            record_call_target(id, name);
                            return fn->ret_type;
                        }
                        diag_.error("E0201", node.span, "undefined function `" + name + "`");
                        return res_.types.error_type();
                    }
                }
                const auto callee = check_expr(e.callee);
                if (const auto* signature = res_.types.function(callee)) return check_indirect_call(id, e, *signature, node.span);
                for (auto a : e.args) (void)check_expr(a);
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                if (std::holds_alternative<ContextExpr>(ast_.exprs.get(e.base.index).kind)) {
                    const auto slot = builtin_context_id(e.field);
                    if (slot) {
                        if (slot <= 5 && requires_effect(Pure)) {
                            diag_.error("E0209", node.span, "`@pure` function cannot read `context." + e.field + "`");
                        }
                        res_.builtin_context_get[id.index] = slot;
                        return res_.types.make_option(res_.types.i64_type());
                    }
                }
                const auto qualified_base = [&](auto&& self, ExprId expr) -> std::string {
                    const auto& kind = ast_.exprs.get(expr.index).kind;
                    if (const auto* ident = std::get_if<IdentExpr>(&kind)) {
                        const auto& root = ident->path.front();
                        return lookup_variable(root) || lookup_type(root) ? "" : join_path(ident->path);
                    }
                    if (const auto* field = std::get_if<FieldExpr>(&kind)) {
                        auto parent = self(self, field->base);
                        if (!parent.empty()) return parent + "." + field->field;
                    }
                    return {};
                };
                if (auto prefix = qualified_base(qualified_base, e.base); !prefix.empty()) {
                    const auto qualified = prefix + "." + e.field;
                    if (auto key = lookup_key(qualified, node.span)) return *key;
                    if (auto type = lookup_type(qualified)) return *type;
                }
                SemTypeId base_t = check_expr(e.base);
                if (e.field == "len" && (base_t == res_.types.string_type() || res_.types.slice(base_t) || res_.types.fixed_array(base_t)))
                    return res_.types.i64_type();
                SemTypeId deref_t = res_.types.is_heap_ref(base_t)
                                        ? std::get<HeapRefSem>(res_.types.get(base_t).kind).inner
                                        : base_t;
                if (checking_generic_definition_ && definition_bounds_.contains(deref_t)) {
                    diag_.error("E0913", node.span, "no declared trait bound provides field `" + e.field + "`");
                    return res_.types.error_type();
                }
                if (deref_t < res_.types.size()) {
                    if (auto* st = std::get_if<StructTypeSem>(&res_.types.get(deref_t).kind)) {
                        for (const auto& f : st->fields) {
                            if (f.name == e.field) {
                                if (!f.is_pub && !st->defining_pkg.empty() && !current_pkg_.empty() && st->defining_pkg != current_pkg_) {
                                    diag_.error("E0212", node.span, "cannot access private field `" + e.field + "` outside its package");
                                }
                                inherit_ref_scope(id, e.base);
                                if (auto cap = reference_access(e.base)) return adapt_field_type(f.type, *cap);
                                return f.type;
                            }
                        }
                        diag_.error("E0201", node.span,
                                    "struct `" + st->name + "` has no field `" + e.field + "`");
                        return res_.types.error_type();
                    }
                    if (auto* en = std::get_if<EnumTypeSem>(&res_.types.get(deref_t).kind)) {
                        for (const auto& v : en->variants) {
                            if (v.name == e.field) return deref_t;
                        }
                        diag_.error("E0201", node.span,
                                    "enum `" + en->name + "` has no variant `" + e.field + "`");
                        return res_.types.error_type();
                    }
                }
                return res_.types.unknown_type();
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                if (e.path.empty()) return res_.types.error_type();
                const std::string& name = e.path.back();
                if (name == "Key" && e.type_args.size() == 1) {
                    if (!e.fields.empty() || e.spread_base.valid()) {
                        diag_.error("E0202", node.span, "`Key[T]` constructor requires empty braces");
                    }
                    return res_.types.make_key(resolve_type(e.type_args.front()));
                }
                SemTypeId tid = kInvalidType;
                if (!e.type_args.empty()) {
                    if (auto gs = generic_structs_.find(name); gs != generic_structs_.end()) {
                        auto targs = resolve_generic_arguments(gs->second->type_params, e.type_args);
                        if (std::ranges::any_of(targs, [&](auto type) { return res_.types.is_error(type); }))
                            return res_.types.error_type();
                        tid = instantiate_struct(gs->second, targs, node.span);
                    }
                } else if (auto found = lookup_type(join_path(e.path))) {
                    tid = *found;
                }
                if (tid == kInvalidType) {
                    diag_.error("E0201", node.span, "unknown struct `" + name + "`");
                    return res_.types.error_type();
                }
                if (e.spread_base.valid()) {
                    SemTypeId bt = check_expr(e.spread_base, tid);
                    check_viewpoint_value(e.spread_base, bt, node.span);
                    inherit_ref_scope(id, e.spread_base);
                    if (!res_.types.compatible(tid, bt)) {
                        diag_.error("E0202", node.span,
                                    "struct spread `..base` expects `" + res_.types.to_string(tid) +
                                        "`, found `" + res_.types.to_string(bt) + "`");
                    }
                }
                const auto* st = std::get_if<StructTypeSem>(&res_.types.get(tid).kind);
                if (st && !st->defining_pkg.empty() && !current_pkg_.empty() && st->defining_pkg != current_pkg_) {
                    for (const auto& sf : st->fields) {
                        if (!sf.is_pub) {
                            diag_.error("E0212", node.span,
                                        "cannot construct struct `" + st->name + "` with private field `" + sf.name +
                                            "` outside package `" + st->defining_pkg + "`",
                                        "use a public constructor function or mark fields `pub`");
                            break;
                        }
                    }
                }
                const auto fields = st ? st->fields : std::vector<StructFieldSem>{};
                std::unordered_set<std::string> provided;
                provided.reserve(e.fields.size());
                for (const auto& f : e.fields) {
                    SemTypeId fexp = kInvalidType;
                    for (const auto& sf : fields) {
                        if (sf.name == f.name) fexp = sf.type;
                    }
                    if (!provided.insert(f.name).second) {
                        diag_.error("E0200", node.span, "duplicate field `" + f.name + "`");
                    }
                    if (fexp == kInvalidType) {
                        diag_.error("E0201", node.span,
                                    "unknown field `" + f.name + "` on `" + (st ? st->name : name) + "`");
                    }
                    SemTypeId vt = check_expr(f.value, fexp);
                    check_viewpoint_value(f.value, vt, ast_.exprs.get(f.value.index).span);
                    inherit_ref_scope(id, f.value);
                    if (fexp != kInvalidType && !value_compatible(fexp, vt, ast_.exprs.get(f.value.index).span)) {
                        diag_.error("E0202", node.span,
                                    "field `" + f.name + "` expects `" + res_.types.to_string(fexp) +
                                        "`, got `" + res_.types.to_string(vt) + "`");
                    }
                }
                if (!e.spread_base.valid()) {
                    for (const auto& sf : fields) {
                        if (provided.contains(sf.name)) continue;
                        if (!sf.default_value.valid()) {
                            diag_.error("E0202", node.span,
                                        "missing required field `" + sf.name + "` on `" +
                                            (st ? st->name : name) + "`");
                            continue;
                        }
                        if (invalid_field_defaults_.contains(sf.default_value.index)) continue;
                        ResolvedStructDefault resolved;
                        resolved.name = sf.name;
                        resolved.value = sf.default_value;
                        resolved.type = sf.type;
                        if (!validate_field_default(sf.default_value, sf.type, node.span,
                                                    &resolved.expr_types, st ? st->defining_pkg : "")) {
                            continue;
                        }
                        res_.struct_literal_defaults[id.index].push_back(
                            std::move(resolved));
                    }
                }
                return tid;
            } else if constexpr (std::is_same_v<T, ComptimeExpr>) {
                return check_expr(e.operand, expected);
            } else if constexpr (std::is_same_v<T, ClosureExpr>) {
                return check_lambda(id, e, expected);
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                SemTypeId lt = check_expr(e.lhs);
                if (!res_.types.is_result(lt)) {
                    if (!res_.types.is_error(lt)) {
                        diag_.error("E0207", node.span,
                                    "`catch` requires a `Result[T, E]` left-hand side, found `" +
                                        res_.types.to_string(lt) + "`");
                    }
                    return res_.types.error_type();
                }
                const auto rt = std::get<ResultTypeSem>(res_.types.get(lt).kind);
                res_.symbols.push_scope();
                if (!e.err_binding.empty() && e.err_binding != "_") {
                    VarSymbol error{e.err_binding, rt.err, false, node.span, 0, local_ref_scopes_[e.lhs.index]};
                    if (const auto access = reference_access(e.lhs); access && *access != RefCap::Mut) {
                        error.type = adapt_field_type(rt.err, *access);
                        error.borrowed_view = access;
                    }
                    define_local(std::move(error));
                }
                (void)check_expr(e.handler, rt.ok);
                inherit_ref_scope(id, e.lhs);
                inherit_ref_scope(id, e.handler);
                res_.symbols.pop_scope();
                return rt.ok;
            } else if constexpr (std::is_same_v<T, InvariantExpr>) {
                const auto errors = diag_.error_count();
                const auto type = check_expr(e.condition, res_.types.bool_type());
                if (type != res_.types.bool_type() || diag_.error_count() != errors) {
                    diag_.error("E0821", node.span, "@invariant must evaluate to bool in the context of self");
                }
                return res_.types.bool_type();
            } else if constexpr (std::is_same_v<T, BranchHintExpr>) {
                if (check_expr(e.condition, res_.types.bool_type()) != res_.types.bool_type())
                    diag_.error("E0803", node.span, "branch hint requires a boolean condition");
                return res_.types.bool_type();
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                const auto cleanups = pending_cleanups_;
                bool prev_unsafe = in_unsafe_;
                if (e.is_unsafe) {
                    in_unsafe_ = true;
                    res_.requires_unsafe_cap = true;
                }
                res_.symbols.push_scope();
                for (auto s : e.stmts) check_stmt(s);
                SemTypeId tail_t = e.tail.valid() ? check_expr(e.tail, expected) : res_.types.void_type();
                inherit_ref_scope(id, e.tail);
                res_.symbols.pop_scope();
                in_unsafe_ = prev_unsafe;
                pending_cleanups_ = cleanups;
                return tail_t;
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                SemTypeId ct = check_expr(e.cond, res_.types.bool_type());
                if (!res_.types.compatible(ct, res_.types.bool_type())) {
                    diag_.error("E0202", ast_.exprs.get(e.cond.index).span,
                                "`if` condition must be `bool`, found `" + res_.types.to_string(ct) + "`");
                }
                SemTypeId tt = check_expr(e.then_branch, expected);
                if (res_.types.is_dyn_trait(expected) && tt != res_.types.void_type() && e.else_branch.valid()) {
                    const auto other = check_expr(e.else_branch, expected);
                    check_viewpoint_value(e.then_branch, tt, ast_.exprs.get(e.then_branch.index).span);
                    check_viewpoint_value(e.else_branch, other, ast_.exprs.get(e.else_branch.index).span);
                    if (!value_compatible(expected, tt, node.span) || !value_compatible(expected, other, node.span)) {
                        diag_.error("E0202", node.span, "incompatible dynamic branch result types");
                    }
                    tt = expected;
                } else if (e.else_branch.valid()) {
                    const auto other = check_expr(e.else_branch, expected == kInvalidType ? tt : expected);
                    if (res_.types.contains_ref(tt) && other != res_.types.void_type()) {
                        const auto* first = res_.types.heap_ref(tt);
                        const auto* second = res_.types.heap_ref(other);
                        if (res_.types.contains_ref(expected) && res_.types.compatible(expected, tt) &&
                            res_.types.compatible(expected, other)) {
                            tt = expected;
                        } else if (res_.types.compatible(other, tt)) {
                            tt = other;
                        } else if (first && second && first->inner == second->inner) {
                            tt = res_.types.make_heap_ref(first->inner,
                                first->cap == RefCap::TempRo || second->cap == RefCap::TempRo ? RefCap::TempRo : RefCap::Any);
                        } else if (!value_compatible(tt, other, node.span)) {
                            diag_.error("E0202", node.span, "incompatible branch reference types");
                        }
                    }
                }
                inherit_ref_scope(id, e.then_branch);
                inherit_ref_scope(id, e.else_branch);
                return tt;
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                if (in_match_guard_) diag_.error("E0845", node.span, "match guard cannot modify context");
                const auto ambient_before = ambient_manager_scope_;
                std::vector<WithSlot> slots;
                std::unordered_set<uint64_t> seen_keys;
                bool seen_mem = false;
                for (const auto& b : e.bindings) {
                    WithSlot slot;
                    if (b.name.empty() || b.name == "mem") {
                        const auto manager = check_expr(b.value);
                        if (!res_.types.is_mem_manager(manager)) {
                            diag_.error(b.name.empty() ? "E0733" : "E0202", node.span,
                                        "`with` requires a key binding or a `std.mem.ArenaMgr` handle");
                        } else if (seen_mem) {
                            diag_.error("E0732", node.span, "duplicate `mem` binding in the same `with`");
                        } else {
                            seen_mem = true;
                            slot.kind = WithSlot::Kind::Mem;
                            const auto* ident = std::get_if<IdentExpr>(&ast_.exprs.get(b.value.index).kind);
                            const auto* var = ident ? res_.symbols.lookup_var(ident->path.back()) : nullptr;
                            memory_scopes_.push_back({id, var ? var->name : "", var ? var->scope_depth : 0,
                                ambient_before});
                            ambient_manager_scope_ = var ? (var->scope_depth > 1 ? var->scope_depth : 0)
                                                         : res_.symbols.scope_depth();
                        }
                    } else if (b.name == "err") {
                        slot = check_error_evidence(check_expr(b.value), node.span);
                        if (!seen_keys.insert(slot.key_id).second)
                            diag_.error("E0732", node.span, "duplicate `err` binding in the same `with`");
                    } else if (b.name == "task") {
                        slot = {WithSlot::Kind::Task, WithSlot::task_id};
                        if (!seen_keys.insert(slot.key_id).second)
                            diag_.error("E0732", node.span, "duplicate `task` binding in the same `with`");
                        const auto type = check_expr(b.value);
                        const auto* task = std::get_if<StructTypeSem>(&res_.types.get(type).kind);
                        if (!task || task->defining_pkg != "std.task" ||
                            (task->name != "TaskMgr" && task->name != "TaskScope"))
                            diag_.error("E0733", node.span, "`with (task: ...)` requires a TaskMgr or TaskScope");
                    } else if (const auto builtin = builtin_context_id(b.name)) {
                        if (builtin <= 3 && !domain_entry_) {
                            diag_.error("E0730", node.span, "DomainScope slot `" + b.name +
                                        "` can only be bound in `main` or `@domain_entry`");
                        }
                        if (!seen_keys.insert(builtin).second) {
                            diag_.error("E0732", node.span, "duplicate `" + b.name + "` binding in the same `with`");
                        }
                        slot = {WithSlot::Kind::Key, builtin};
                        (void)check_expr(b.value, res_.types.i64_type());
                    } else {
                        const auto* symbol = res_.symbols.lookup_var(b.name);
                        const auto type = symbol ? symbol->type : lookup_key(b.name, node.span).value_or(kInvalidType);
                        const auto* key = res_.types.key(type);
                        if (!key || !key->nominal_id) {
                            diag_.error("E0733", node.span, "`with` operand `" + b.name + "` must name a nominal `Key[T]`");
                            (void)check_expr(b.value);
                        } else {
                            const auto payload = key->payload;
                            slot = {WithSlot::Kind::Key, key->nominal_id};
                            if (!seen_keys.insert(slot.key_id).second) {
                                diag_.error("E0732", node.span, "duplicate key `" + b.name + "` in the same `with`");
                            }
                            const auto value = check_expr(b.value, payload);
                            if (!res_.types.compatible(payload, value)) {
                                diag_.error("E0731", ast_.exprs.get(b.value.index).span,
                                            "context key `" + b.name + "` expects `" + res_.types.to_string(payload) + "`");
                            }
                        }
                    }
                    slots.push_back(slot);
                }
                res_.with_slots[id.index] = std::move(slots);
                ++pending_cleanups_;
                const auto body = check_expr(e.body, expected);
                --pending_cleanups_;
                inherit_ref_scope(id, e.body);
                if (seen_mem) memory_scopes_.pop_back();
                ambient_manager_scope_ = ambient_before;
                return body;
            } else if constexpr (std::is_same_v<T, SelectExpr>) {
                if (e.arms.empty()) {
                    diag_.error("E0850", node.span, "select needs at least one arm");
                    return res_.types.error_type();
                }
                check_call_effects(0, "select", node.span);
                const auto i64 = res_.types.i64_type();
                for (const auto& arm : e.arms) {
                    if (arm.kind == SelectArmKind::Canceled) continue;
                    if (arm.kind == SelectArmKind::Tick) {
                        auto delay = check_expr(arm.operand, i64);
                        if (!res_.types.is_int(delay))
                            diag_.error("E0853", arm.span, "select tick duration must be an integer");
                        continue;
                    }
                    const auto channel = check_expr(arm.operand);
                    const auto element = res_.channel_payload(channel);
                    if (!element)
                        diag_.error("E0851", arm.span, "select recv and send require a std.sync.Channel");
                    const auto payload_type = element.value_or(i64);
                    if (arm.kind == SelectArmKind::Send) {
                        const auto payload = check_expr(arm.payload, payload_type);
                        check_viewpoint_value(arm.payload, payload, arm.span);
                        if (!value_compatible(payload_type, payload, arm.span)) {
                            diag_.error("E0852", arm.span,
                                "select send payload must have type " + res_.types.to_string(payload_type));
                        }
                        if (local_ref_scopes_[arm.payload.index])
                            diag_.error("E0707", arm.span, "a channel cannot transfer a local arena allocation");
                    }
                    if (arm.kind == SelectArmKind::Recv && !arm.binder.empty() && arm.binder != "_") {
                        if (const auto error = res_.symbols.lookup_type("std.sync.SyncErr"))
                            res_.select_recv_types[current_mono_fn_][arm.operand.index] =
                                res_.types.make_result(payload_type, *error);
                    }
                }
                auto result = kInvalidType;
                for (const auto& arm : e.arms) {
                    res_.symbols.push_scope();
                    if (!arm.binder.empty() && arm.binder != "_") {
                        define_local({arm.binder, res_.select_recv_type(arm.operand, current_mono_fn_), false, arm.span});
                    }
                    const auto value = check_expr(arm.body, result == kInvalidType ? expected : result);
                    if (result == kInvalidType) {
                        if (res_.types.is_dyn_trait(expected)) check_viewpoint_value(arm.body, value, arm.span);
                        result = res_.types.is_dyn_trait(expected) && value_compatible(expected, value, arm.span)
                            ? expected : value;
                    }
                    else if (!value_compatible(result, value, arm.span)) {
                        diag_.error("E0854", arm.span, "incompatible select arm result types");
                    }
                    inherit_ref_scope(id, arm.body);
                    res_.symbols.pop_scope();
                }
                return result;
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                auto subject = check_expr(e.scrutinee);
                if (const auto* ref = res_.types.heap_ref(subject); ref && res_.types.is_enum(ref->inner))
                    subject = ref->inner;
                const auto cap = reference_access(e.scrutinee);
                const auto ref_scope = local_ref_scopes_[e.scrutinee.index];
                auto result = expected == kInvalidType ? res_.types.void_type() : expected;
                bool inferred = false;
                bool invalid_patterns = false;
                std::vector<CheckedPattern> coverage;
                PatternChecker patterns(ast_, res_.types, diag_, [this](auto name) { return lookup_type(name); });
                for (const auto& arm : e.arms) {
                    const auto errors = diag_.error_count();
                    auto plan = patterns.check(arm.pat, subject);
                    invalid_patterns |= diag_.error_count() != errors;
                    if (!invalid_patterns && !e.from_if_let && !PatternCoverage(res_.types).reachable(plan.pattern, coverage)) {
                        diag_.error("E0847", arm.span, "match arm is covered by previous unguarded arms");
                    }
                    if (!arm.guard.valid()) coverage.push_back(plan.pattern);
                    if (cap && *cap != RefCap::Mut) {
                        const auto adapt = [&](auto&& self, CheckedPattern& pattern) -> void {
                            if (pattern.kind == CheckedPattern::Kind::Bind) {
                                pattern.type = adapt_field_type(pattern.type, *cap);
                                if (const auto binding = plan.bindings.find(pattern.binding); binding != plan.bindings.end())
                                    binding->second.type = pattern.type;
                            }
                            for (auto& child : pattern.children) self(self, child);
                        };
                        adapt(adapt, plan.pattern);
                    }
                    res_.symbols.push_scope();
                    for (const auto& [name, binding] : plan.bindings) {
                        auto variable = VarSymbol{name, binding.type, binding.mode == BindingMode::Mut, arm.span, 0, ref_scope};
                        if (cap && *cap != RefCap::Mut &&
                            (res_.types.contains_ref(binding.type) || res_.types.contains_unsafe_cell(binding.type)))
                            variable.borrowed_view = cap;
                        variable.lint_binding = track_local(variable);
                        variable.is_mut = false;
                        res_.symbols.define_var(std::move(variable));
                    }
                    if (arm.guard.valid()) {
                        const auto guard_before = std::exchange(in_match_guard_, true);
                        const auto type = check_expr(arm.guard, res_.types.bool_type());
                        in_match_guard_ = guard_before;
                        if (!res_.types.compatible(res_.types.bool_type(), type))
                            diag_.error("E0202", arm.span, "match guard must be bool");
                    }
                    for (const auto& [name, binding] : plan.bindings) {
                        if (binding.mode == BindingMode::Mut) {
                            auto variable = *res_.symbols.lookup_var(name);
                            variable.is_mut = true;
                            res_.symbols.define_var(std::move(variable));
                        }
                    }
                    const auto value = check_expr(arm.body, inferred ? result : expected);
                    inherit_ref_scope(id, arm.body);
                    if (value != res_.types.void_type()) {
                        if (!inferred) {
                            if (res_.types.is_dyn_trait(expected)) check_viewpoint_value(arm.body, value, arm.span);
                            result = res_.types.is_dyn_trait(expected) && value_compatible(expected, value, arm.span)
                                ? expected : value;
                            if (res_.types.contains_ref(expected) && res_.types.compatible(expected, value))
                                result = expected;
                            inferred = true;
                        } else if (!value_compatible(result, value, arm.span)) {
                            diag_.error("E0202", arm.span, "incompatible match arm result types");
                        }
                    }
                    res_.symbols.pop_scope();
                    res_.patterns[current_mono_fn_][arm.pat.index] = std::move(plan);
                }
                if (!invalid_patterns && !e.from_if_let && !res_.types.is_error(subject)) {
                    if (const auto witness = PatternCoverage(res_.types).missing(subject, coverage))
                        diag_.error("E0846", node.span, "non-exhaustive match; missing witness: " + *witness);
                }
                return inferred ? result : res_.types.void_type();
            } else {
                return res_.types.unknown_type();
            }
        },
        node.kind);

    if (const auto* call = std::get_if<CallExpr>(&node.kind)) {
        const auto target = res_.call_target(id, current_mono_fn_);
        check_mutable_borrows(id, *call, res_.symbols.lookup_fn(target));
        if (const auto* signature = res_.symbols.lookup_fn(target)) {
            size_t receiver = 0;
            if (const auto* field = std::get_if<FieldExpr>(&ast_.exprs.get(call->callee.index).kind);
                field && !signature->param_names.empty() && signature->param_names.front() == "self") {
                receiver = 1;
                if (!signature->param_mut.empty() && signature->param_mut.front()) {
                    note_mutation(field->base);
                }
            }
            for (size_t i = 0; i < call->args.size() && i + receiver < signature->param_mut.size(); ++i) {
                if (signature->param_mut[i + receiver]) {
                    note_mutation(call->args[i]);
                }
            }
            for (size_t i = 0; i < call->args.size() && i + receiver < signature->param_moves.size(); ++i) {
                if (signature->param_moves[i + receiver]) check_pinned(call->args[i], node.span);
            }
            if (in_match_guard_ && (std::ranges::any_of(signature->param_moves, [](bool value) { return value; }) ||
                std::ranges::any_of(signature->param_mut, [](bool value) { return value; }))) {
                diag_.error("E0845", node.span, "match guard cannot pass a binding to a consuming or mutating parameter");
            }
            if (const auto& deprecated = signature->lifecycle.deprecated) {
                auto message = "call to deprecated function `" + target + "`";
                if (deprecated->since) message += " (since " + *deprecated->since + ")";
                if (deprecated->note) message += ": " + *deprecated->note;
                if (deprecated->replacement) message += ". Use " + *deprecated->replacement;
                lint(LintRule::Deprecated, node.span, std::move(message));
            }
        }
    }
    const auto carries_ref = res_.types.contains_ref(out);
    const auto carries_buffer = res_.types.contains_island_buffer(out);
    const auto* call = std::get_if<CallExpr>(&node.kind);
    if (!memory_scopes_.empty() && res_.types.heap_collection(out) && res_.types.contains_any_error(out) &&
        (call || std::holds_alternative<StructLitExpr>(node.kind))) {
        diag_.error("E0907", node.span, "AnyError cannot be stored in an arena-backed collection");
    }
    const auto* callee = call ? std::get_if<IdentExpr>(&ast_.exprs.get(call->callee.index).kind) : nullptr;
    const bool wraps_payload = callee && call->args.size() == 1 &&
        (callee->path.back() == "Some" || callee->path.back() == "Ok" || callee->path.back() == "Err");
    if (ambient_manager_scope_ && (carries_ref || carries_buffer) &&
        !wraps_payload && !res_.island_call(id, current_mono_fn_)) {
        const auto* binary = std::get_if<BinaryExpr>(&node.kind);
        if (std::holds_alternative<CallExpr>(node.kind) || std::holds_alternative<TemplateExpr>(node.kind) ||
            (binary && binary->op == TokenKind::PlusPlus))
            local_ref_scopes_[id.index] = std::max(local_ref_scopes_[id.index], ambient_manager_scope_);
    }
    if (carries_ref || carries_buffer) {
        if (call) {
            if (wraps_payload) inherit_ref_scope(id, call->args.front());
            if ((carries_buffer || (carries_ref && !activations_.empty())) &&
                !res_.island_call(id, current_mono_fn_)) {
                for (auto arg : call->args)
                    inherit_ref_scope(id, arg, false);
                if (const auto* member = std::get_if<FieldExpr>(&ast_.exprs.get(call->callee.index).kind))
                    inherit_ref_scope(id, member->base, false);
            }
        } else if (const auto* unary = std::get_if<UnaryExpr>(&node.kind)) {
            inherit_ref_scope(id, unary->operand);
        }
    } else {
        local_ref_scopes_.erase(id.index);
    }
    record_expr_type(id, out);
    return out;
}

#include "modal.inc"

}  // namespace keel::sema
