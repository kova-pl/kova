#pragma once

#include "keel/common/diag.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/sema/symbol.hpp"
#include "keel/sema/type.hpp"
#include "keel/sema/template_plan.hpp"
#include "keel/sema/templates.hpp"
#include "keel/sema/pattern.hpp"

#include <array>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::sema {

struct MonoFnInstance {
    std::string mangled_name;
    const FnDecl* ast_fn = nullptr;
    std::unordered_map<std::string, SemTypeId> type_subst;
    std::vector<SemTypeId> param_types;
    SemTypeId ret_type = kInvalidType;
    SemTypeId self_type = kInvalidType;
};

struct WithSlot {
    enum class Kind : uint8_t { Builtin, Mem, Key, Task, Err };
    static constexpr uint64_t task_id = 9;
    static constexpr uint64_t err_id = 10;
    Kind kind = Kind::Builtin;
    uint64_t key_id = 0;
    std::string decision{};
    bool legacy_decision = false;
    std::string trap_observer{};
};

struct TraitMethodSig {
    std::string name;
    std::vector<SemTypeId> param_types;  // excluding self
    SemTypeId ret_type = kInvalidType;
    uint8_t effects = 0;
    bool mut_receiver = false;
    std::vector<size_t> effect_parameters{};
};

struct TraitImplHead {
    std::string trait;
    std::string receiver;
    std::string owner;
};

struct VtableInfo {
    std::string trait_name;
    std::string concrete_struct;
    std::vector<std::string> method_fns;  // mangled impl fn names in trait method order
};

struct DynCallInfo {
    std::string trait_name;
    uint32_t method_index = 0;
    std::vector<SemTypeId> param_types;
    SemTypeId ret_type = kInvalidType;
};

struct SpawnClosureInfo {
    bool scoped;
    ExprId callable;
    ExprId body;
    std::vector<VarSymbol> captures;
};

struct LambdaInfo {
    std::vector<SemTypeId> params;
    SemTypeId result;
};

struct IsolateInfo {
    ExprId body;
    SemTypeId result;
    std::vector<VarSymbol> captures;
};

struct IslandCall {
    enum class Kind { WithMut, WithRef, WithFrozen, Freeze, Import, Adopt, Evacuate, Isolate };
    Kind kind;
    ExprId receiver{};
    ExprId operand{};
    std::string root_binding{};
    SemTypeId root_ref = kInvalidType;
    bool use_outer_manager = false;
};

struct ChannelSlotInfo {
    enum class Operation { Pack, Unpack, Discard };
    Operation operation;
    SemTypeId element;
};

struct ResolvedStructDefault {
    std::string name;
    ExprId value{};
    SemTypeId type = kInvalidType;
    std::unordered_map<uint32_t, SemTypeId> expr_types;
};

struct SemaResult {
    TypePool types;
    SymbolTable symbols;
    std::unordered_map<uint32_t, SemTypeId> expr_types;
    std::unordered_map<uint32_t, std::string> resolved_calls;
    // The load itself may suspend, independently of the callee's ABI.
    std::unordered_set<uint32_t> lazy_calls;
    std::unordered_map<std::string, std::unordered_set<uint32_t>> mono_lazy_calls;
    std::unordered_map<std::string, std::unordered_map<uint32_t, SpawnClosureInfo>> spawn_closures;
    std::unordered_map<std::string, std::unordered_map<uint32_t, IslandCall>> island_calls;
    std::unordered_map<std::string, std::unordered_map<uint32_t, IsolateInfo>> isolates;
    std::unordered_map<std::string, std::unordered_map<uint32_t, LambdaInfo>> lambdas;
    std::unordered_map<std::string, std::unordered_map<uint32_t, std::vector<std::string>>> reflected_fields;
    [[nodiscard]] const IsolateInfo* isolate(ExprId id, const std::string& function) const {
        auto instance = isolates.find(function);
        if (instance == isolates.end()) instance = isolates.find("");
        if (instance == isolates.end()) return nullptr;
        const auto found = instance->second.find(id.index);
        return found == instance->second.end() ? nullptr : &found->second;
    }
    std::unordered_map<std::string, std::unordered_set<uint32_t>> evacuation_scopes;
    std::unordered_map<std::string, std::unordered_map<uint32_t, std::vector<ExprId>>> mutable_borrows;
    std::unordered_set<std::string> place_functions;

    [[nodiscard]] const std::vector<ExprId>* borrowed_places(ExprId id, const std::string& function) const {
        auto instance = mutable_borrows.find(function);
        if (instance == mutable_borrows.end()) instance = mutable_borrows.find("");
        if (instance == mutable_borrows.end()) return nullptr;
        const auto call = instance->second.find(id.index);
        return call == instance->second.end() ? nullptr : &call->second;
    }

    [[nodiscard]] bool saves_evacuation_destination(ExprId id, const std::string& function) const {
        const auto scope = evacuation_scopes.find(function);
        return scope != evacuation_scopes.end() && scope->second.contains(id.index);
    }

    [[nodiscard]] const IslandCall* island_call(ExprId id, const std::string& function) const {
        const auto instance = island_calls.find(function);
        if (instance != island_calls.end()) {
            const auto found = instance->second.find(id.index);
            if (found != instance->second.end()) return &found->second;
        }
        const auto ordinary = island_calls.find("");
        if (ordinary == island_calls.end()) return nullptr;
        const auto found = ordinary->second.find(id.index);
        return found == ordinary->second.end() ? nullptr : &found->second;
    }

    [[nodiscard]] const SpawnClosureInfo* spawn_closure(ExprId id, const std::string& function) const {
        const auto find = [&](const std::string& name) -> const SpawnClosureInfo* {
            const auto instance = spawn_closures.find(name);
            if (instance == spawn_closures.end()) return nullptr;
            const auto call = instance->second.find(id.index);
            return call == instance->second.end() ? nullptr : &call->second;
        };
        if (!function.empty()) {
            if (const auto* binding = find(function)) return binding;
        }
        return find("");
    }
    std::unordered_map<uint32_t, SemTypeId> context_get_types;
    std::unordered_map<uint32_t, uint64_t> builtin_context_get;
    std::unordered_map<uint32_t, std::vector<WithSlot>> with_slots;
    std::unordered_map<std::string, std::unordered_map<uint32_t, std::string>> using_destructors;
    std::unordered_map<std::string, std::unordered_map<uint32_t, StmtId>> using_moves;
    std::unordered_map<std::string, SemTypeId> global_keys;
    std::unordered_map<uint32_t, ConstantValue> constant_uses;
    std::unordered_map<uint32_t, ConstantValue> folded_field_defaults;
    std::unordered_map<uint32_t, std::vector<ResolvedStructDefault>> struct_literal_defaults;
    std::unordered_map<std::string, std::unordered_map<uint32_t, uint64_t>> mono_const_uses;
    std::unordered_map<uint32_t, TemplatePlan> template_plans;
    TemplateTypes template_types{};
    std::unordered_map<std::string, std::unordered_map<uint32_t, PatternPlan>> patterns;

    [[nodiscard]] const PatternPlan* pattern(PatternId id, const std::string& function) const {
        const auto instance = patterns.find(function);
        if (instance != patterns.end()) {
            const auto found = instance->second.find(id.index);
            if (found != instance->second.end()) return &found->second;
        }
        const auto ordinary = patterns.find("");
        if (ordinary == patterns.end()) return nullptr;
        const auto found = ordinary->second.find(id.index);
        return found == ordinary->second.end() ? nullptr : &found->second;
    }
    std::unordered_map<std::string, std::unordered_map<uint32_t, SemTypeId>> select_recv_types;
    std::unordered_map<std::string, std::unordered_map<uint32_t, ChannelSlotInfo>> channel_slots;
    [[nodiscard]] SemTypeId select_recv_type(ExprId channel, const std::string& function) const {
        const auto instance = select_recv_types.find(function);
        if (instance != select_recv_types.end()) {
            if (auto found = instance->second.find(channel.index); found != instance->second.end())
                return found->second;
        }
        const auto ordinary = select_recv_types.find("");
        if (ordinary == select_recv_types.end()) return kInvalidType;
        const auto found = ordinary->second.find(channel.index);
        return found == ordinary->second.end() ? kInvalidType : found->second;
    }

    [[nodiscard]] std::optional<SemTypeId> channel_payload(SemTypeId type) const {
        if (types.is_heap_ref(type)) type = std::get<HeapRefSem>(types.get(type).kind).inner;
        if (type >= types.size()) return std::nullopt;
        const auto* structure = std::get_if<StructTypeSem>(&types.get(type).kind);
        if (!structure || structure->defining_pkg != "std.sync") return std::nullopt;
        if (structure->name == "Channel") return types.i64_type();
        if (structure->generic_name == "ChannelOf" && structure->type_arguments.size() == 1)
            return structure->type_arguments.front();
        return std::nullopt;
    }
    std::unordered_map<std::string, std::unordered_map<uint32_t, SemTypeId>> sizeof_types;
    std::unordered_map<std::string, std::unordered_map<uint32_t, SemTypeId>> alignof_types;
    std::unordered_map<std::string, std::vector<TraitMethodSig>> traits;
    std::vector<VtableInfo> vtables;
    std::unordered_set<std::string> trait_mut_receivers;
    std::vector<TraitImplHead> impl_heads;
    std::unordered_map<SemTypeId, std::vector<TraitMethodSig>> dynamic_methods;
    std::unordered_map<std::string, std::unordered_map<uint32_t, DynCallInfo>> dyn_calls;
    std::unordered_map<uint32_t, SemTypeId> let_declared_types;
    bool requires_ffi_cap = false;
    bool requires_unsafe_cap = false;
    std::vector<SemTypeId> mono_structs;
    std::vector<SemTypeId> mono_enums;
    std::vector<MonoFnInstance> mono_fns;
    std::unordered_map<std::string, std::unordered_map<uint32_t, SemTypeId>> mono_expr_types;
    std::unordered_map<std::string, std::unordered_map<uint32_t, std::string>> mono_resolved_calls;

    [[nodiscard]] SemTypeId type_of(ExprId id, const std::string& mono_fn = {}) const noexcept {
        if (!id.valid()) return types.void_type();
        if (!mono_fn.empty()) {
            if (auto mf = mono_expr_types.find(mono_fn); mf != mono_expr_types.end()) {
                if (auto it = mf->second.find(id.index); it != mf->second.end()) return it->second;
            }
        }
        if (auto it = expr_types.find(id.index); it != expr_types.end()) {
            return it->second;
        }
        return types.unknown_type();
    }

    [[nodiscard]] std::string call_target(ExprId id, const std::string& mono_fn = {}) const {
        if (!mono_fn.empty()) {
            if (auto mf = mono_resolved_calls.find(mono_fn); mf != mono_resolved_calls.end()) {
                if (auto it = mf->second.find(id.index); it != mf->second.end()) return it->second;
            }
        }
        if (auto it = resolved_calls.find(id.index); it != resolved_calls.end()) {
            return it->second;
        }
        return {};
    }
};

class Checker {
public:
    Checker(const AstContext& ast, DiagEngine& diag, bool local_warnings = false)
        : local_warnings_(local_warnings), ast_(ast), diag_(diag) {}

    void register_external_effect(const std::string& fn_name, uint8_t eff) {
        external_effects_[fn_name] = eff;
    }

    void register_external_impl(TraitImplHead head) {
        external_impls_.push_back(std::move(head));
    }

    [[nodiscard]] SemaResult check(const FileAst& file);

private:
    enum class LintRule { MustUse, Deprecated, UnusedVariables, UnusedMut, Count };
    enum class LintLevel { Warn, Allow, Deny, Forbid };
    using LintPolicy = std::array<LintLevel, static_cast<size_t>(LintRule::Count)>;
    LintPolicy policy_{};
    std::unordered_map<std::string, LintPolicy> package_policies_;
    std::unordered_map<const FnDecl*, const std::vector<Annotation>*> impl_policies_;
    std::unordered_map<SemTypeId, LifecycleAnnotations> type_lifecycle_;

    void apply_policy(LintPolicy& policy, const std::vector<Annotation>& annotations);
    void lint(LintRule rule, Span span, std::string message);
    void lint(LintRule rule, LintLevel level, Span span, std::string message);
    static std::optional<LintRule> lint_rule(std::string_view name);
    static std::string_view lint_name(LintRule rule);
    struct LocalLint {
        std::string name;
        Span span;
        LintPolicy policy;
        bool is_mut;
        bool used = false;
        bool mutated = false;
    };
    bool local_warnings_;
    std::vector<LocalLint> local_lints_;
    std::unordered_set<uint64_t> reported_policy_errors_;
    ExprId write_only_{};
    size_t track_local(const VarSymbol& variable);
    void define_local(VarSymbol variable);
    void note_mutation(ExprId target);
    void finish_local_lints();
    void check_discard(ExprId expr, SemTypeId type, Span span);
    struct GlobalConstant { SemTypeId type; ConstantValue value; bool is_public; };
    std::unordered_map<std::string, GlobalConstant> constants_;
    struct ScalarSource {
        TypeId type;
        ExprId expression;
        std::string package;
    };
    std::unordered_map<std::string, ScalarSource> scalar_sources_;
    std::unordered_set<std::string> active_scalars_;
    SemTypeId const_parameter_type(const TypeParam& param);
    void validate_generic_array_types(const DeclNode& declaration);
    SemTypeId resolve_const_argument(TypeId argument, SemTypeId expected);
    SemTypeId resolve_scalar(ExprId expression, SemTypeId expected, bool array_length = false);
    SemTypeId scalar_name(std::string_view name, SemTypeId expected, Span span, bool array_length = false);
    SemTypeId canonical_scalar(SemTypeId type, uint64_t magnitude, bool negative, Span span);
    std::vector<SemTypeId> resolve_generic_arguments(const std::vector<TypeParam>& params,
        const std::vector<TypeId>& args);
    bool concrete_generic_argument(SemTypeId type) const;
    std::vector<SemTypeId> deduce_generic_arguments(const FnDecl& fn, const std::vector<SemTypeId>& types,
                                                    SemTypeId expected, Span span);
    const IdentExpr* generic_bracket_base(const IndexExpr& suffix, Span span);

    const AstContext& ast_;
    DiagEngine& diag_;
    SemaResult res_;
    SemTypeId current_fn_ret_ = kInvalidType;
    uint8_t current_effects_ = 0;
    bool in_defer_ = false;
    size_t pending_cleanups_ = 0;
    bool in_template_ = false;
    bool in_match_guard_ = false;
    bool in_unsafe_ = false;
    bool domain_entry_ = false;
    std::unordered_map<uint32_t, size_t> local_ref_scopes_;
    struct CaptureScope {
        size_t depth;
        std::vector<VarSymbol> bindings;
        bool modal = false;
    };
    std::vector<CaptureScope> spawn_captures_;
    std::vector<CaptureScope> isolate_captures_;
    SemTypeId trap_info_ = kInvalidType;
    std::unordered_set<std::string> error_decisions_;
    void register_trap_types();
    bool trap_info_compatible(SemTypeId type) const;
    struct FunctionReference {
        std::string package;
        std::string name;
        std::vector<TypeId> type_args;
    };
    std::optional<FunctionReference> function_reference(ExprId callee) const;
    bool match_isolate(const FunctionReference& reference) const;
    SemTypeId check_isolate(ExprId id, const CallExpr& call, const std::vector<TypeId>& type_args, SemTypeId expected);
    void record_isolate_capture(const VarSymbol& var, Span use);
    WithSlot check_error_evidence(SemTypeId receiver, Span span);
    void record_spawn_capture(const VarSymbol& var, Span use);
    SemTypeId check_spawn_closure(ExprId id, const CallExpr& call, bool scoped);
    bool validate_channel_element(SemTypeId element, Span span);
    size_t ambient_manager_scope_ = 0;
    struct Activation {
        IslandCall::Kind kind;
        std::string handle;
        size_t handle_depth;
        size_t depth;
        SemTypeId inferred_ret = kInvalidType;
    };
    std::vector<Activation> activations_;
    struct MemoryScope {
        ExprId expression;
        std::string handle;
        size_t handle_depth;
        size_t destination_depth;
    };
    std::vector<MemoryScope> memory_scopes_;
    std::unordered_set<uint32_t> downgraded_places_;
    std::unordered_map<uint32_t, RefCap> reference_views_;
    size_t loop_depth_ = 0;
    const VarSymbol* binding_of(ExprId expression) const;
    const Activation* activation_of(ExprId expression) const;
    const Activation* active_mut_island() const;
    bool check_pinned(ExprId expression, Span span);
    bool mode_crossing(SemTypeId type) const;
    void instantiate_evacuation_methods(SemTypeId type);
    void check_activation_result(ExprId value, SemTypeId type, Span span);
    std::optional<SemTypeId> check_island_method(ExprId id, const CallExpr& call,
        const FieldExpr& field, SemTypeId receiver, SemTypeId expected);
    SemTypeId check_activation(ExprId id, ExprId receiver, ExprId callable,
        SemTypeId root, IslandCall::Kind kind, SemTypeId expected);
    SemTypeId check_freeze(ExprId id, ExprId operand);
    SemTypeId check_evacuate(ExprId id, ExprId receiver, ExprId operand, SemTypeId expected);
    void check_modal_store(ExprId target, ExprId value, SemTypeId type, Span span, bool heap_storage = false);
    std::unordered_map<uint64_t, std::string> used_key_ids_;
    std::unordered_set<std::string> private_keys_;
    std::string current_fn_name_;
    std::string current_mono_fn_;
    std::string current_pkg_;
    std::unordered_map<std::string, SemTypeId> active_type_subst_;

    struct DefinitionBound {
        std::string trait;
        std::vector<SemTypeId> arguments;
    };
    bool checking_generic_definition_ = false;
    std::unordered_map<SemTypeId, std::vector<DefinitionBound>> definition_bounds_;
    std::unordered_map<SemTypeId, std::unordered_map<std::string, SemTypeId>> definition_associated_;
    void check_generic_definitions(const FileAst& file);
    void define_generic_bound(SemTypeId type, TypeId bound, Span span);
    bool has_definition_bound(SemTypeId type, std::string_view trait) const;
    SemTypeId check_bound_method(const CallExpr& call, const FieldExpr& field, SemTypeId receiver,
                                 bool static_call, Span span);

    // Generic templates, generic impls, trait impls, and caches
    std::unordered_map<std::string, const StructDecl*> generic_structs_;
    std::unordered_set<const StructDecl*> legacy_storage_;
    std::unordered_set<const FnDecl*> legacy_ref_writes_;
    std::unordered_set<const FnDecl*> legacy_island_snapshots_;
    bool legacy_ref_write_ = false;
    bool legacy_island_snapshot_ = false;
    void check_field_storage(const StructDecl& declaration, const StructTypeSem& layout);
    void check_enum_storage(const EnumDecl& declaration, SemTypeId type);
    std::optional<RefCap> reference_access(ExprId place) const;
    SemTypeId adapt_field_type(SemTypeId field, RefCap receiver);
    bool check_reference_write(RefCap cap, Span span);
    std::unordered_map<std::string, std::string> struct_owners_;
    std::unordered_set<std::string> private_records_;
    SemTypeId check_field_reflection(ExprId id, const CallExpr& call);
    std::unordered_map<std::string, const EnumDecl*> generic_enums_;
    std::unordered_map<const EnumDecl*, std::string> enum_owners_;
    std::unordered_map<std::string, SemTypeId> mono_enum_cache_;
    std::unordered_map<std::string, const FnDecl*> generic_fns_;
    std::unordered_map<std::string, const FnDecl*> qualified_functions_;
    std::unordered_map<std::string, std::vector<const ImplDecl*>> generic_impls_;
    std::unordered_map<std::string, std::unordered_map<std::string, const FnDecl*>> impl_methods_;
    std::unordered_map<std::string, std::unordered_set<std::string>> trait_impls_;
    struct TraitSource {
        std::string name;
        std::string owner;
        const TraitDecl* declaration = nullptr;
    };
    struct ConcreteImpl {
        std::string trait;
        SemTypeId receiver = kInvalidType;
        const ImplDecl* declaration = nullptr;
        Span span;
        std::unordered_map<std::string, SemTypeId> associated_types;
        std::unordered_map<std::string, std::string> method_targets;
        std::unordered_map<std::string, SemTypeId> type_subst;
        std::string owner;
        bool symbolic = false;
        bool compliant = false;
        std::vector<SemTypeId> trait_arguments{};
    };
    std::unordered_map<std::string, TraitSource> trait_sources_;
    std::unordered_map<std::string, std::string> trait_short_names_;
    std::unordered_map<std::string, std::vector<std::string>> trait_method_targets_;
    std::vector<ConcreteImpl> concrete_impls_;
    std::vector<ConcreteImpl> generic_trait_impls_;
    std::vector<ConcreteImpl> specialized_trait_impls_;
    std::vector<TraitImplHead> ambiguous_impls_;
    std::unordered_set<SemTypeId> resolving_dynamic_types_;
    std::unordered_set<SemTypeId> invalid_dynamic_types_;
    SemTypeId resolve_dynamic_type(const DynType& syntax, Span span);
    void validate_imported_dynamic_contracts(const FileAst& file);
    bool check_dynamic_coercion(SemTypeId destination, SemTypeId operand, Span span);
    bool implements_bound(SemTypeId type, const std::string& trait) const;
    bool dynamic_receiver_mutable(ExprId id) const;
    std::unordered_set<std::string> trait_specializations_;
    bool coherence_ready_ = false;
    bool checking_bodies_ = false;
    std::vector<TraitImplHead> external_impls_;
    std::unordered_map<std::string, std::pair<const TypeAliasDecl*, std::string>> type_aliases_;
    std::unordered_set<std::string> resolving_aliases_;
    std::unordered_map<std::string, uint8_t> external_effects_;
    std::unordered_map<const FnDecl*, std::string> fn_owners_;
    std::unordered_map<std::string, SemTypeId> mono_struct_cache_;
    std::unordered_map<std::string, size_t> mono_fn_cache_;
    // Map mangled struct name -> (template name, concrete type args) for generic impl method instantiation
    std::unordered_map<std::string, std::pair<std::string, std::vector<SemTypeId>>> mono_struct_origin_;

    void register_builtins();
    std::optional<uint8_t> inferred_effects_;
    struct LambdaScope {
        size_t capture_depth;
        bool has_return = false;
    };
    std::vector<LambdaScope> lambda_scopes_;
    std::vector<size_t> effect_parameters(const FnDecl& fn, const std::vector<SemTypeId>* types = nullptr);
    std::unordered_map<const FnDecl*, std::vector<size_t>> declared_effect_parameters_;
    void check_call_effects(uint8_t callee, std::string_view name, Span span, bool forwarded = false);
    [[nodiscard]] bool is_lazy_import(ExprId use, std::string_view package, std::string_view name) const;
    void check_import_call_effects(ExprId call, uint8_t effects, std::string_view package,
                                   std::string_view name, SemTypeId receiver = kInvalidType);
    bool requires_effect(uint8_t unavailable);
    bool forwarded_effects(ExprId callable) const;
    uint8_t function_value_effects(const FnSymbol& function, uint8_t guarantees) const;
    SemTypeId check_lambda(ExprId id, const ClosureExpr& lambda, SemTypeId expected);
    [[nodiscard]] bool value_compatible(SemTypeId expected, SemTypeId actual, Span span);
    SemTypeId check_indirect_call(ExprId id, const CallExpr& call, FnTypeSem signature, Span span);
    void check_call_args(const CallExpr& call, const std::vector<SemTypeId>& params,
                         size_t receiver, std::string_view name, Span span,
                         const std::vector<size_t>& forwarded = {});
    void check_mutable_borrows(ExprId id, const CallExpr& call, const FnSymbol* signature);
    void collect_key(const GlobalDecl& global, Span span);
    SemTypeId name_key(SemTypeId type, ExprId init, std::string_view canonical_name, bool local, uint64_t imported = 0);
    std::optional<SemTypeId> lookup_key(std::string_view name, Span span);
    void inherit_ref_scope(ExprId target, ExprId source, bool inherit_view = true);
    void check_viewpoint_value(ExprId value, SemTypeId type, Span span);
    void check_ref_return(ExprId value, Span span);
    std::string canonical_name(std::string_view name) const;
    void collect_decls(const FileAst& file);
    void validate_exports(const FileAst& file);
    void collect_impl(const ImplDecl& declaration, Span span, SemTypeId specialization = kInvalidType);
    void specialize_trait_impls(SemTypeId receiver);
    bool match_impl_receiver(SemTypeId pattern, SemTypeId receiver, std::unordered_map<SemTypeId, SemTypeId>& bindings) const;
    void validate_impl(ConcreteImpl& impl);
    void collect_dynamic_traits();
    std::string resolve_trait(TypeId type) const;
    std::optional<SemTypeId> resolve_alias(std::string_view name, Span span);
    std::optional<SemTypeId> lookup_type(std::string_view name) const;
    void check_fn_body(const FnDecl& fn, SemTypeId self_type = kInvalidType,
                       const std::string& mangled_name = {});

    SemTypeId instantiate_struct(const StructDecl* decl, const std::vector<SemTypeId>& targs, Span span);
    SemTypeId instantiate_enum(const EnumDecl& decl, const std::vector<SemTypeId>& args, Span span);
    void populate_enum(const EnumDecl& decl, SemTypeId type);
    std::optional<SemTypeId> instantiate_named_type(std::string_view name, const std::vector<TypeId>& args, Span span);
    std::string instantiate_fn(const FnDecl* decl, const std::vector<SemTypeId>& targs, Span span);
    std::string instantiate_generic_impl_method(SemTypeId self_type, const std::string& method_name);

    SemTypeId resolve_type(TypeId id);
    SemTypeId check_expr(ExprId id, SemTypeId expected = kInvalidType);
    bool pure_field_default(ExprId id) const;
    bool validate_field_default(ExprId id, SemTypeId expected, Span span,
                                std::unordered_map<uint32_t, SemTypeId>* expr_types = nullptr,
                                std::string_view defining_pkg = {});
    void check_stmt(StmtId id);
    bool is_lvalue_mutable(ExprId id, Span span);
    void record_expr_type(ExprId id, SemTypeId ty);
    void record_call_target(ExprId id, std::string target);
    std::unordered_map<uint32_t, SemTypeId>* expr_type_sink_ = nullptr;
    std::unordered_set<uint32_t> active_field_defaults_;
    std::unordered_set<uint32_t> invalid_field_defaults_;
    bool checking_field_default_ = false;
    [[nodiscard]] const VarSymbol* lookup_variable(std::string_view name) const;
};

}  // namespace keel::sema
