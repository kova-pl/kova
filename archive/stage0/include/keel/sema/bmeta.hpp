#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/sema/checker.hpp"

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace keel::sema {

[[nodiscard]] std::string spell_type(const AstContext& ast, TypeId type);
[[nodiscard]] std::string spell_type(const TypePool& types, SemTypeId type);

struct BmetaAnnotation {
    std::string name;
    std::vector<std::string> args;
};

struct BmetaFnContract {
    std::string name;
    uint8_t effect_mask = 0;
    bool is_pure = false;
    bool is_no_alloc = false;
    bool is_may_suspend = false;
    bool receiver = false;
    int64_t slot = -1;
    std::vector<std::string> type_params;
    std::vector<std::string> param_types;
    std::vector<bool> param_mut;
    std::vector<bool> param_move;
    std::string ret_type = "void";
    LifecycleAnnotations lifecycle{};
    std::vector<std::string> effects_of{};
    std::vector<BmetaAnnotation> annotations{};
    bool is_comptime = false;
    std::string comptime_body{};
    std::vector<std::string> param_names{};
    std::string extern_abi{};

    // The chunk emitter supplies the lowered body size and layout visibility.
    [[nodiscard]] bool can_inline_accessor(size_t kir_ops, bool public_layout_only) const;
};

struct BmetaField {
    std::string name;
    std::string type;
    bool is_public = true;
    std::string default_source{};
    unsigned align = 0;
    std::vector<BmetaAnnotation> annotations{};
};

struct BmetaVariant {
    std::string name;
    std::vector<std::string> payload;
};

struct BmetaAnnotationSchema {
    std::vector<std::string> targets;
    bool repeatable = false;
    std::vector<BmetaField> fields;
};

struct BmetaNominal {
    std::string name;
    std::string owner;
    bool is_unique = false;
    bool is_view = false;
    bool is_enum = false;
    bool is_repr_c = false;
    bool has_private_fields = false;
    std::string layout_fingerprint;
    std::vector<std::string> type_params;
    std::vector<BmetaField> fields;
    std::vector<BmetaField> layout;
    std::vector<BmetaVariant> variants;
    std::string repr{};
    unsigned align = 0;
    LifecycleAnnotations lifecycle{};
    std::optional<BmetaAnnotationSchema> annotation_schema{};
    std::vector<BmetaAnnotation> annotations{};
};

struct BmetaAlias {
    std::string name;
    std::string target;
    std::vector<std::string> type_params;
};

struct BmetaTrait {
    std::string name;
    std::string owner;
    std::vector<BmetaField> associated;
    std::vector<BmetaFnContract> methods;
    std::vector<std::string> supertraits{};
    std::vector<std::string> type_params{};
    std::vector<BmetaAnnotation> annotations{};
};

struct BmetaDynContract {
    std::string type;
    std::vector<BmetaFnContract> slots;
};

struct BmetaKey {
    std::string name;
    std::string owner;
    uint64_t nominal_id = 0;
    std::string payload;
};

struct BmetaConstant {
    std::string name;
    std::string type;
    std::string value;
};

struct BmetaTargetLayout {
    std::optional<std::string> os;
    std::optional<std::string> arch;
    std::optional<unsigned> pointer_width;
    bool malformed = false;
};

struct BmetaSummary {
    std::string package_name;
    uint64_t semantic_fingerprint = 0;
    std::string semantic_hash_hex;
    std::vector<BmetaAlias> aliases;
    std::vector<BmetaNominal> nominals;
    std::vector<BmetaTrait> traits;
    std::vector<BmetaFnContract> pub_fns;
    std::vector<BmetaFnContract> methods;
    std::vector<TraitImplHead> impls;
    std::vector<BmetaKey> keys;
    std::vector<BmetaConstant> constants;
    std::vector<std::string> lazy_imports;
    std::string canonical_json;
    std::vector<std::string> required_features{};
    bool invalid_features = false;
    std::optional<BmetaTargetLayout> target_layout{};
    std::vector<BmetaDynContract> dynamic_contracts{};
    bool unsupported_version = false;
    bool invalid_contract = false;
};

class BmetaEmitter {
public:
    [[nodiscard]] static BmetaSummary emit(const FileAst& file,
                                           const AstContext& ast,
                                           const SemaResult& sema);
};

class BmetaReader {
public:
    [[nodiscard]] static bool parse(std::string_view json, BmetaSummary& out, std::string& err);
    [[nodiscard]] static bool import(const BmetaSummary& summary, AstContext& ast, FileAst& file, DiagEngine& diag);
};

}  // namespace keel::sema
