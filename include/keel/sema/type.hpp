#pragma once

#include "keel/common/arena.hpp"

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>
#include <optional>
#include <type_traits>
#include <utility>
#include <variant>
#include <algorithm>
#include <bit>
#include <vector>
#include <unordered_set>

namespace keel {

struct ExprTag;
using ExprId = Handle<ExprTag>;
enum class RefCap : uint8_t;

}  // namespace keel

namespace keel::sema {

using keel::RefCap;
using SemTypeId = uint32_t;
inline constexpr SemTypeId kInvalidType = 0xFFFF'FFFFu;

namespace detail {

// Match the RefCap enumerators defined in ast.hpp.
inline constexpr RefCap kRefCapAny{0};
inline constexpr RefCap kRefCapMut{1};
inline constexpr RefCap kRefCapFrozen{2};
inline constexpr RefCap kRefCapTempRo{3};

inline std::string_view ref_cap_prefix(RefCap cap) {
    switch (cap) {
        case kRefCapMut: return "ref mut ";
        case kRefCapFrozen: return "ref frozen ";
        default: return "ref ";
    }
}

}  // namespace detail

struct PrimType {
    enum class Kind : uint8_t { Void, Bool, I8, I16, I32, I64, I128, U8, U16, U32, U64, U128, ISize, USize, F32, F64, Char, String, Bytes, ArenaMgr, Error, Unknown };
    Kind kind = Kind::Unknown;
};

struct StructFieldSem {
    std::string name;
    SemTypeId type = kInvalidType;
    bool is_pub = true;
    uint32_t alignment = 0;
    ExprId default_value{};
};

struct StructTypeSem {
    std::string name;
    bool is_unique = false;
    bool is_view = false;
    std::vector<StructFieldSem> fields;
    std::string defining_pkg;
    bool is_repr_c = false;
    std::string generic_name;
    std::vector<SemTypeId> type_arguments;
    uint32_t alignment = 0;
    bool packed = false;
    bool transparent = false;
    std::string package_fingerprint{};
};

struct ConstScalarSem {
    SemTypeId declared_type;
    uint64_t value;
};
struct FixedArraySem { SemTypeId element; uint64_t length; };

inline std::string_view evacuation_insert_method(std::string_view collection) {
    if (collection == "HashMap" || collection == "HashSet") return "insert";
    if (collection == "Deque") return "push_back";
    if (collection == "BoundedVec") return "try_push";
    return {};
}
struct SliceTypeSem { SemTypeId element; bool is_mut = false; };

struct HeapRefSem {
    SemTypeId inner = kInvalidType;
    bool is_ffi_pointer = false;
    RefCap cap = detail::kRefCapAny;
};
struct RawPointerSem { SemTypeId pointee; bool is_mut; };

struct EnumVariantSem {
    std::string name;
    std::vector<SemTypeId> payload_types;
};

struct EnumTypeSem {
    std::string name;
    std::vector<EnumVariantSem> variants;
    std::string defining_pkg;
    bool is_unique = false;
    std::string generic_name;
    std::vector<SemTypeId> type_arguments;
    uint32_t alignment = 0;
    unsigned tag_width = 32;
    bool explicit_repr = false;
};

struct ErrorUnionTypeSem {
    std::vector<SemTypeId> members;
};

struct EnumVariantLookup {
    SemTypeId owner = kInvalidType;
    size_t index = 0;
    bool ambiguous = false;
};

struct OptionTypeSem {
    SemTypeId inner = kInvalidType;
};

struct KeyTypeSem {
    SemTypeId payload = kInvalidType;
    uint64_t nominal_id = 0;
};

struct ResultTypeSem {
    SemTypeId ok = kInvalidType;
    SemTypeId err = kInvalidType;
};

struct DynTraitSem {
    std::string trait_name;
    bool is_own = false;
    std::vector<SemTypeId> arguments{};
    std::vector<std::pair<std::string, SemTypeId>> associated{};
};

struct FnTypeSem {
    std::vector<SemTypeId> params;
    SemTypeId ret = kInvalidType;
    uint8_t effects = 0;
    bool requires_unsafe = false;
};

struct TypeVariableSem { size_t ordinal = 0; };

struct SemType {
    std::variant<PrimType, StructTypeSem, SliceTypeSem, ConstScalarSem, FixedArraySem, HeapRefSem, RawPointerSem, EnumTypeSem, ErrorUnionTypeSem, OptionTypeSem, KeyTypeSem, ResultTypeSem, DynTraitSem, FnTypeSem, TypeVariableSem> kind;
};

class TypePool {
public:
    TypePool() {
        void_id_ = add(SemType{PrimType{PrimType::Kind::Void}});
        bool_id_ = add(SemType{PrimType{PrimType::Kind::Bool}});
        i8_id_ = add(SemType{PrimType{PrimType::Kind::I8}});
        i16_id_ = add(SemType{PrimType{PrimType::Kind::I16}});
        i32_id_ = add(SemType{PrimType{PrimType::Kind::I32}});
        i64_id_ = add(SemType{PrimType{PrimType::Kind::I64}});
        i128_id_ = add(SemType{PrimType{PrimType::Kind::I128}});
        u8_id_ = add(SemType{PrimType{PrimType::Kind::U8}});
        u16_id_ = add(SemType{PrimType{PrimType::Kind::U16}});
        u32_id_ = add(SemType{PrimType{PrimType::Kind::U32}});
        u64_id_ = add(SemType{PrimType{PrimType::Kind::U64}});
        u128_id_ = add(SemType{PrimType{PrimType::Kind::U128}});
        isize_id_ = add(SemType{PrimType{PrimType::Kind::ISize}});
        usize_id_ = add(SemType{PrimType{PrimType::Kind::USize}});
        f32_id_ = add(SemType{PrimType{PrimType::Kind::F32}});
        f64_id_ = add(SemType{PrimType{PrimType::Kind::F64}});
        char_id_ = add(SemType{PrimType{PrimType::Kind::Char}});
        string_id_ = add(SemType{PrimType{PrimType::Kind::String}});
        bytes_id_ = add(SemType{PrimType{PrimType::Kind::Bytes}});
        arena_mgr_id_ = add(SemType{PrimType{PrimType::Kind::ArenaMgr}});
        error_id_ = add(SemType{PrimType{PrimType::Kind::Error}});
        unknown_id_ = add(SemType{PrimType{PrimType::Kind::Unknown}});
    }

    [[nodiscard]] SemTypeId void_type() const noexcept { return void_id_; }
    [[nodiscard]] SemTypeId bool_type() const noexcept { return bool_id_; }
    [[nodiscard]] SemTypeId i8_type() const noexcept { return i8_id_; }
    [[nodiscard]] SemTypeId i16_type() const noexcept { return i16_id_; }
    [[nodiscard]] SemTypeId i32_type() const noexcept { return i32_id_; }
    [[nodiscard]] SemTypeId i64_type() const noexcept { return i64_id_; }
    [[nodiscard]] SemTypeId i128_type() const noexcept { return i128_id_; }
    [[nodiscard]] SemTypeId u8_type() const noexcept { return u8_id_; }
    [[nodiscard]] SemTypeId u16_type() const noexcept { return u16_id_; }
    [[nodiscard]] SemTypeId u32_type() const noexcept { return u32_id_; }
    [[nodiscard]] SemTypeId u64_type() const noexcept { return u64_id_; }
    [[nodiscard]] SemTypeId u128_type() const noexcept { return u128_id_; }
    [[nodiscard]] SemTypeId isize_type() const noexcept { return isize_id_; }
    [[nodiscard]] SemTypeId usize_type() const noexcept { return usize_id_; }
    [[nodiscard]] SemTypeId f32_type() const noexcept { return f32_id_; }
    [[nodiscard]] SemTypeId char_type() const noexcept { return char_id_; }
    [[nodiscard]] SemTypeId bytes_type() const noexcept { return bytes_id_; }
    [[nodiscard]] bool is_int_type(SemTypeId id) const noexcept { return int_bit_width(id) != 0; }
    [[nodiscard]] bool is_signed_int(SemTypeId id) const noexcept {
        switch (prim_kind(id)) {
            case PrimType::Kind::I8: case PrimType::Kind::I16: case PrimType::Kind::I32:
            case PrimType::Kind::I64: case PrimType::Kind::I128: case PrimType::Kind::ISize:
                return true;
            default: return false;
        }
    }
    [[nodiscard]] bool is_unsigned_int(SemTypeId id) const noexcept {
        return is_int_type(id) && !is_signed_int(id);
    }
    [[nodiscard]] bool is_float_type(SemTypeId id) const noexcept {
        const auto kind = prim_kind(id);
        return kind == PrimType::Kind::F32 || kind == PrimType::Kind::F64;
    }
    [[nodiscard]] bool is_char_type(SemTypeId id) const noexcept { return prim_kind(id) == PrimType::Kind::Char; }
    [[nodiscard]] unsigned int_bit_width(SemTypeId id, unsigned pointer_bits = sizeof(void*) * 8) const noexcept {
        switch (prim_kind(id)) {
            case PrimType::Kind::I8: case PrimType::Kind::U8: return 8;
            case PrimType::Kind::I16: case PrimType::Kind::U16: return 16;
            case PrimType::Kind::I32: case PrimType::Kind::U32: return 32;
            case PrimType::Kind::I64: case PrimType::Kind::U64: return 64;
            case PrimType::Kind::I128: case PrimType::Kind::U128: return 128;
            case PrimType::Kind::ISize: case PrimType::Kind::USize: return pointer_bits;
            default: return 0;
        }
    }
    [[nodiscard]] bool is_int(SemTypeId id) const noexcept { return is_int_type(id); }
    [[nodiscard]] bool is_float(SemTypeId id) const noexcept { return id == f32_id_ || id == f64_id_; }
    [[nodiscard]] SemTypeId f64_type() const noexcept { return f64_id_; }
    [[nodiscard]] SemTypeId string_type() const noexcept { return string_id_; }
    [[nodiscard]] SemTypeId arena_mgr_type() const noexcept { return arena_mgr_id_; }
    [[nodiscard]] SemTypeId error_type() const noexcept { return error_id_; }
    [[nodiscard]] SemTypeId unknown_type() const noexcept { return unknown_id_; }

    SemTypeId add(SemType t) {
        const auto id = static_cast<SemTypeId>(types_.size());
        types_.push_back(std::move(t));
        return id;
    }

    SemTypeId make_heap_ref(SemTypeId inner, RefCap cap = detail::kRefCapAny) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* h = std::get_if<HeapRefSem>(&types_[i].kind)) {
                if (h->inner == inner && !h->is_ffi_pointer && h->cap == cap) return i;
            }
        }
        return add(SemType{HeapRefSem{inner, false, cap}});
    }

    [[nodiscard]] const RawPointerSem* raw_pointer(SemTypeId id) const noexcept {
        return id < types_.size() ? std::get_if<RawPointerSem>(&types_[id].kind) : nullptr;
    }

    SemTypeId make_raw_pointer(SemTypeId pointee, bool is_mut) {
        for (SemTypeId id = 0; id < types_.size(); ++id) {
            if (const auto* p = raw_pointer(id); p && p->pointee == pointee && p->is_mut == is_mut) return id;
        }
        return add(SemType{RawPointerSem{pointee, is_mut}});
    }

    SemTypeId make_function(std::vector<SemTypeId> params, SemTypeId ret, uint8_t effects,
                            bool requires_unsafe = false) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (const auto* f = function(i); f && f->params == params && f->ret == ret &&
                f->effects == effects && f->requires_unsafe == requires_unsafe) return i;
        }
        return add(SemType{FnTypeSem{std::move(params), ret, effects, requires_unsafe}});
    }

    [[nodiscard]] const FnTypeSem* function(SemTypeId id) const noexcept {
        return id < types_.size() ? std::get_if<FnTypeSem>(&types_[id].kind) : nullptr;
    }

    [[nodiscard]] bool weak_function_effects(SemTypeId expected, SemTypeId actual) const noexcept {
        const auto* dest = function(expected);
        const auto* src = function(actual);
        if (dest && src) return dest->params == src->params && dest->ret == src->ret &&
            dest->requires_unsafe == src->requires_unsafe &&
            (src->effects & dest->effects) != dest->effects;
        if (is_option(expected) && is_option(actual)) {
            return weak_function_effects(std::get<OptionTypeSem>(get(expected).kind).inner,
                                         std::get<OptionTypeSem>(get(actual).kind).inner);
        }
        if (is_result(expected) && is_result(actual)) {
            const auto& a = std::get<ResultTypeSem>(get(expected).kind);
            const auto& b = std::get<ResultTypeSem>(get(actual).kind);
            return weak_function_effects(a.ok, b.ok) || weak_function_effects(a.err, b.err);
        }
        return false;
    }

    SemTypeId make_key(SemTypeId payload, uint64_t nominal_id = 0) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (const auto* key = std::get_if<KeyTypeSem>(&types_[i].kind);
                key && key->payload == payload && key->nominal_id == nominal_id) return i;
        }
        return add(SemType{KeyTypeSem{payload, nominal_id}});
    }

    [[nodiscard]] const KeyTypeSem* key(SemTypeId id) const noexcept {
        return id < types_.size() ? std::get_if<KeyTypeSem>(&types_[id].kind) : nullptr;
    }

    [[nodiscard]] std::optional<std::string_view> nominal_owner(SemTypeId id) const noexcept {
        if (id >= types_.size()) return {};
        if (const auto* st = std::get_if<StructTypeSem>(&types_[id].kind)) return st->defining_pkg;
        if (const auto* en = std::get_if<EnumTypeSem>(&types_[id].kind)) return en->defining_pkg;
        return {};
    }

    [[nodiscard]] std::string nominal_name(SemTypeId id) const {
        const auto owner = nominal_owner(id);
        const auto type = generic_spelling(id);
        return owner && !owner->empty() ? std::string(*owner) + "." + type : type;
    }

    [[nodiscard]] std::string generic_spelling(SemTypeId id) const {
        if (id >= types_.size()) return to_string(id);
        return std::visit([&](const auto& type) -> std::string {
            using T = std::decay_t<decltype(type)>;
            if constexpr (std::is_same_v<T, StructTypeSem> || std::is_same_v<T, EnumTypeSem>) {
                if (!type.generic_name.empty()) {
                    auto name = type.generic_name + "[";
                    for (size_t i = 0; i < type.type_arguments.size(); ++i) {
                        if (i) name += ',';
                        name += generic_spelling(type.type_arguments[i]);
                    }
                    return name + "]";
                }
            } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                return std::string(detail::ref_cap_prefix(type.cap)) + generic_spelling(type.inner);
            } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
                return "Option[" + generic_spelling(type.inner) + "]";
            } else if constexpr (std::is_same_v<T, KeyTypeSem>) {
                return "Key[" + generic_spelling(type.payload) + "]";
            } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                return "Result[" + generic_spelling(type.ok) + "," + generic_spelling(type.err) + "]";
            }
            return to_string(id);
        }, types_[id].kind);
    }

    [[nodiscard]] bool is_symbolic(SemTypeId id) const {
        if (id >= types_.size()) return false;
        return std::visit([&](const auto& type) {
            using T = std::decay_t<decltype(type)>;
            if constexpr (std::is_same_v<T, TypeVariableSem>) return true;
            else if constexpr (std::is_same_v<T, StructTypeSem> || std::is_same_v<T, EnumTypeSem>) {
                return std::ranges::any_of(type.type_arguments, [&](auto argument) { return is_symbolic(argument); });
            } else if constexpr (std::is_same_v<T, HeapRefSem> || std::is_same_v<T, OptionTypeSem>) return is_symbolic(type.inner);
            else if constexpr (std::is_same_v<T, SliceTypeSem> || std::is_same_v<T, FixedArraySem>) return is_symbolic(type.element);
            else if constexpr (std::is_same_v<T, KeyTypeSem>) return is_symbolic(type.payload);
            else if constexpr (std::is_same_v<T, ResultTypeSem>) return is_symbolic(type.ok) || is_symbolic(type.err);
            return false;
        }, types_[id].kind);
    }

    [[nodiscard]] bool is_mem_manager(SemTypeId id) const noexcept {
        if (id == arena_mgr_id_) return true;
        if (id >= types_.size()) return false;
        const auto* st = std::get_if<StructTypeSem>(&types_[id].kind);
        return st && st->defining_pkg == "std.mem" && st->name == "ArenaMgr" &&
            std::any_of(st->fields.begin(), st->fields.end(), [&](const auto& field) {
                return field.name == "handle" && field.type == i64_id_;
            });
    }

    [[nodiscard]] bool is_ref_option(SemTypeId id) const noexcept {
        return is_option(id) && is_heap_ref(std::get<OptionTypeSem>(types_[id].kind).inner);
    }

    [[nodiscard]] bool is_niche_option(SemTypeId id) const noexcept {
        return is_option(id) && (is_ref_option(id) || is_dyn_trait(std::get<OptionTypeSem>(types_[id].kind).inner));
    }

    SemTypeId make_option(SemTypeId inner) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* o = std::get_if<OptionTypeSem>(&types_[i].kind)) {
                if (o->inner == inner) return i;
            }
        }
        return add(SemType{OptionTypeSem{inner}});
    }

    SemTypeId make_result(SemTypeId ok, SemTypeId err) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* r = std::get_if<ResultTypeSem>(&types_[i].kind)) {
                if (r->ok == ok && r->err == err) return i;
            }
        }
        return add(SemType{ResultTypeSem{ok, err}});
    }

    SemTypeId make_error_union(std::vector<SemTypeId> members) {
        std::vector<SemTypeId> flat;
        for (auto m : members) {
            if (is_error_union(m)) {
                for (auto sub : std::get<ErrorUnionTypeSem>(types_[m].kind).members) flat.push_back(sub);
            } else {
                flat.push_back(m);
            }
        }
        std::sort(flat.begin(), flat.end());
        flat.erase(std::unique(flat.begin(), flat.end()), flat.end());
        if (flat.size() == 1) return flat[0];
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* u = std::get_if<ErrorUnionTypeSem>(&types_[i].kind)) {
                if (u->members == flat) return i;
            }
        }
        return add(SemType{ErrorUnionTypeSem{std::move(flat)}});
    }

    [[nodiscard]] SemType& get(SemTypeId id) noexcept { return types_[id]; }
    [[nodiscard]] const SemType& get(SemTypeId id) const noexcept { return types_[id]; }
    [[nodiscard]] size_t size() const noexcept { return types_.size(); }

    [[nodiscard]] bool is_error(SemTypeId id) const noexcept { return id == error_id_ || id == kInvalidType; }
    [[nodiscard]] bool is_unknown(SemTypeId id) const noexcept { return id == unknown_id_; }
    [[nodiscard]] const HeapRefSem* heap_ref(SemTypeId id) const noexcept {
        const auto* ref = id < types_.size() ? std::get_if<HeapRefSem>(&types_[id].kind) : nullptr;
        return ref && !ref->is_ffi_pointer ? ref : nullptr;
    }
    [[nodiscard]] bool is_heap_ref(SemTypeId id) const noexcept { return heap_ref(id) != nullptr; }
    [[nodiscard]] bool is_result(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<ResultTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_dyn_trait(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<DynTraitSem>(types_[id].kind);
    }

    [[nodiscard]] bool is_enum(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<EnumTypeSem>(types_[id].kind);
    }
    [[nodiscard]] SemTypeId make_dyn_trait(std::string trait_name, bool is_own = false,
        std::vector<SemTypeId> arguments = {}, std::vector<std::pair<std::string, SemTypeId>> associated = {}) {
        std::ranges::sort(associated, {}, &std::pair<std::string, SemTypeId>::first);
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* d = std::get_if<DynTraitSem>(&types_[i].kind)) {
                if (d->trait_name == trait_name && d->is_own == is_own &&
                    d->arguments == arguments && d->associated == associated) return i;
            }
        }
        return add(SemType{DynTraitSem{std::move(trait_name), is_own, std::move(arguments), std::move(associated)}});
    }
    [[nodiscard]] bool is_option(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<OptionTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_unique(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::Unique, active);
    }

    [[nodiscard]] bool contains_view(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::View, active);
    }

    [[nodiscard]] bool contains_ref(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::Reference, active);
    }

    [[nodiscard]] bool contains_mut_ref(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::MutableRef, active);
    }

    [[nodiscard]] bool contains_arena_handle(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::ArenaHandle, active);
    }

    [[nodiscard]] bool contains_string(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::String, active);
    }

    [[nodiscard]] bool contains_universal_ref(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::UniversalRef, active);
    }

    [[nodiscard]] bool contains_slice(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::Slice, active);
    }

    [[nodiscard]] bool contains_any_error(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::AnyError, active);
    }

    [[nodiscard]] bool contains_temp_ref(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::TempRef, active);
    }

    [[nodiscard]] bool contains_island_buffer(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::IslandBuffer, active);
    }

    [[nodiscard]] bool contains_opaque_storage(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::OpaqueStorage, active);
    }

    [[nodiscard]] bool contains_unsafe_cell(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return has_property(id, Property::UnsafeCell, active);
    }

    [[nodiscard]] const StructTypeSem* heap_collection(SemTypeId id) const noexcept {
        const auto* type = id < types_.size() ? std::get_if<StructTypeSem>(&types_[id].kind) : nullptr;
        if (type && type->defining_pkg == "std.collections") {
            const auto& name = type->generic_name;
            if (name == "Vec" || name == "HashMap" || name == "HashSet" || name == "Deque" ||
                name == "BoundedVec" || name == "PriorityQueue" || name == "MinHeap" ||
                name == "MaxHeap" || name == "SlotMap" || name == "TaggedSlotMap")
                return type;
        }
        return nullptr;
    }

    [[nodiscard]] const StructTypeSem* unsafe_cell(SemTypeId id) const noexcept {
        const auto* type = id < types_.size() ? std::get_if<StructTypeSem>(&types_[id].kind) : nullptr;
        return type && type->defining_pkg == "std.mem" && type->generic_name == "UnsafeCell" &&
            type->type_arguments.size() == 1 ? type : nullptr;
    }

    [[nodiscard]] const StructTypeSem* island(SemTypeId id) const noexcept {
        const auto* type = id < types_.size() ? std::get_if<StructTypeSem>(&types_[id].kind) : nullptr;
        if (!type || type->defining_pkg != "std.mem" || !type->is_unique || type->type_arguments.size() != 1 ||
            (type->generic_name != "MutIsland" && type->generic_name != "FrozenIsland") ||
            type->fields.size() != 1 || type->fields.front().name != "handle") return nullptr;
        const auto handle = type->fields.front().type;
        if (const auto* pointer = raw_pointer(handle); pointer && pointer->pointee == void_id_) return type;
        // The Stage-0 driver normalizes C pointers before IR lowering.
        const auto* ffi = handle < types_.size() ? std::get_if<HeapRefSem>(&types_[handle].kind) : nullptr;
        return ffi && ffi->is_ffi_pointer && ffi->inner == void_id_ ? type : nullptr;
    }

    [[nodiscard]] bool supports_equality(SemTypeId id) const {
        std::unordered_set<SemTypeId> active;
        return !has_property(id, Property::NoEquality, active);
    }

    [[nodiscard]] bool is_error_union(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<ErrorUnionTypeSem>(types_[id].kind);
    }
    [[nodiscard]] EnumVariantLookup find_enum_variant(SemTypeId id, std::string_view name,
                                                     std::optional<SemTypeId> qualifier = {}) const {
        EnumVariantLookup result;
        const auto consider = [&](SemTypeId member) {
            if (member >= types_.size() || (qualifier && member != *qualifier)) return;
            const auto* type = std::get_if<EnumTypeSem>(&types_[member].kind);
            if (!type) return;
            for (size_t i = 0; i < type->variants.size(); ++i) {
                if (type->variants[i].name != name) continue;
                if (result.owner == kInvalidType) {
                    result = {member, i, false};
                } else {
                    result.ambiguous = true;
                }
                break;
            }
        };
        if (is_error_union(id)) {
            for (auto member : std::get<ErrorUnionTypeSem>(types_[id].kind).members) consider(member);
        } else {
            consider(id);
        }
        return result;
    }
    [[nodiscard]] int error_union_member_index(SemTypeId union_id, SemTypeId member_id) const noexcept {
        if (!is_error_union(union_id)) return -1;
        const auto& u = std::get<ErrorUnionTypeSem>(types_[union_id].kind);
        for (size_t i = 0; i < u.members.size(); ++i) {
            if (u.members[i] == member_id) return static_cast<int>(i);
        }
        return -1;
    }

    [[nodiscard]] const SliceTypeSem* slice(SemTypeId id) const noexcept {
        return id < types_.size() ? std::get_if<SliceTypeSem>(&types_[id].kind) : nullptr;
    }

    const ConstScalarSem* constant(SemTypeId id) const {
        return id < types_.size() ? std::get_if<ConstScalarSem>(&types_[id].kind) : nullptr;
    }
    const FixedArraySem* fixed_array(SemTypeId id) const {
        return id < types_.size() ? std::get_if<FixedArraySem>(&types_[id].kind) : nullptr;
    }
    SemTypeId make_constant(SemTypeId declared_type, uint64_t value) {
        for (SemTypeId id = 0; id < types_.size(); ++id) {
            if (const auto* scalar = constant(id); scalar && scalar->declared_type == declared_type &&
                scalar->value == value) return id;
        }
        return add(SemType{ConstScalarSem{declared_type, value}});
    }
    SemTypeId make_fixed_array(SemTypeId element, uint64_t length) {
        for (SemTypeId id = 0; id < types_.size(); ++id) {
            if (const auto* type = fixed_array(id); type && type->element == element && type->length == length) return id;
        }
        return add(SemType{FixedArraySem{element, length}});
    }

    SemTypeId make_slice(SemTypeId element, bool is_mut = false) {
        for (SemTypeId id = 0; id < types_.size(); ++id) {
            if (const auto* existing = slice(id); existing && existing->element == element && existing->is_mut == is_mut) return id;
        }
        return add(SemType{SliceTypeSem{element, is_mut}});
    }

    [[nodiscard]] bool compatible(SemTypeId expected, SemTypeId actual) const noexcept {
        if (expected == actual) return true;
        if (is_error(expected) || is_error(actual) || is_unknown(expected) || is_unknown(actual)) return true;
        if (const auto* dest = slice(expected)) {
            const auto* src = slice(actual);
            return src && dest->element == src->element && (!dest->is_mut || src->is_mut);
        }
        if (const auto* dest = function(expected)) {
            const auto* src = function(actual);
            return src && dest->params == src->params && dest->ret == src->ret &&
                dest->requires_unsafe == src->requires_unsafe &&
                (src->effects & dest->effects) == dest->effects;
        }
        if (const auto* dest = raw_pointer(expected)) {
            const auto* src = raw_pointer(actual);
            return src && dest->pointee == src->pointee && (!dest->is_mut || src->is_mut);
        }
        if (is_error_union(expected)) {
            if (error_union_member_index(expected, actual) >= 0) return true;
            if (is_error_union(actual)) {
                const auto& sub = std::get<ErrorUnionTypeSem>(types_[actual].kind).members;
                bool all_in = true;
                for (auto m : sub) if (error_union_member_index(expected, m) < 0) { all_in = false; break; }
                if (all_in) return true;
            }
        }
        if (auto* ha = std::get_if<HeapRefSem>(&types_[expected].kind)) {
            if (auto* hb = std::get_if<HeapRefSem>(&types_[actual].kind)) {
                return ha->inner == hb->inner && ha->is_ffi_pointer == hb->is_ffi_pointer &&
                    (ha->cap == hb->cap || ha->cap == detail::kRefCapAny);
            }
        }
        if (auto* oa = std::get_if<OptionTypeSem>(&types_[expected].kind)) {
            if (auto* ob = std::get_if<OptionTypeSem>(&types_[actual].kind)) {
                return compatible(oa->inner, ob->inner);
            }
        }
        if (auto* da = std::get_if<DynTraitSem>(&types_[expected].kind)) {
            if (auto* db = std::get_if<DynTraitSem>(&types_[actual].kind)) {
                return da->trait_name == db->trait_name && (!da->is_own || db->is_own) &&
                       da->arguments == db->arguments && da->associated == db->associated;
            }
        }
        if (const auto* destination = key(expected)) {
            const auto* source = key(actual);
            return source && destination->payload == source->payload &&
                (destination->nominal_id == 0 || destination->nominal_id == source->nominal_id);
        }
        if (auto* ra = std::get_if<ResultTypeSem>(&types_[expected].kind)) {
            if (auto* rb = std::get_if<ResultTypeSem>(&types_[actual].kind)) {
                return compatible(ra->ok, rb->ok) && compatible(ra->err, rb->err);
            }
        }
        return false;
    }

    [[nodiscard]] std::string dyn_dispatch_key(SemTypeId id) const {
        const auto& type = std::get<DynTraitSem>(types_[id].kind);
        auto key = type.trait_name;
        for (const auto argument : type.arguments) key += "__arg_" + mangle(argument);
        for (const auto& [name, binding] : type.associated) key += "__" + name + "_" + mangle(binding);
        return key;
    }

    [[nodiscard]] std::string mangle(SemTypeId id) const {
        if (id >= types_.size()) return "inv";
        return std::visit(
            [&](const auto& v) -> std::string {
                using T = std::decay_t<decltype(v)>;
                if constexpr (std::is_same_v<T, PrimType>) {
                    switch (v.kind) {
                        case PrimType::Kind::Void: return "void";
                        case PrimType::Kind::Bool: return "bool";
                        case PrimType::Kind::I8: return "i8";
                        case PrimType::Kind::I16: return "i16";
                        case PrimType::Kind::I32: return "i32";
                        case PrimType::Kind::I64: return "i64";
                        case PrimType::Kind::I128: return "i128";
                        case PrimType::Kind::U8: return "u8";
                        case PrimType::Kind::U16: return "u16";
                        case PrimType::Kind::U32: return "u32";
                        case PrimType::Kind::U64: return "u64";
                        case PrimType::Kind::U128: return "u128";
                        case PrimType::Kind::ISize: return "isize";
                        case PrimType::Kind::USize: return "usize";
                        case PrimType::Kind::F32: return "f32";
                        case PrimType::Kind::F64: return "f64";
                        case PrimType::Kind::Char: return "char";
                        case PrimType::Kind::String: return "String";
                        case PrimType::Kind::Bytes: return "Bytes";
                        case PrimType::Kind::ArenaMgr: return "ArenaMgr";
                        default: return "unk";
                    }
                } else if constexpr (std::is_same_v<T, StructTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, SliceTypeSem>) {
                    return std::string(v.is_mut ? "MutSlice_" : "Slice_") + mangle(v.element);
                } else if constexpr (std::is_same_v<T, ConstScalarSem>) {
                    return "Const_" + mangle(v.declared_type) + "_" + std::to_string(v.value);
                } else if constexpr (std::is_same_v<T, FixedArraySem>) {
                    return "Array_" + std::to_string(v.length) + "_" + mangle(v.element);
                } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                    std::string s = v.cap == detail::kRefCapMut ? "MutRef_" :
                        v.cap == detail::kRefCapFrozen ? "FrozenRef_" :
                        v.cap == detail::kRefCapTempRo ? "TempRoRef_" : "Ref_";
                    s += mangle(v.inner);
                    return s;
                } else if constexpr (std::is_same_v<T, RawPointerSem>) {
                    return std::string(v.is_mut ? "MutPtr_" : "Ptr_") + mangle(v.pointee);
                } else if constexpr (std::is_same_v<T, EnumTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, ErrorUnionTypeSem>) {
                    std::string s = "Union";
                    for (auto m : v.members) {
                        s += '_';
                        s += mangle(m);
                    }
                    return s;
                } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
                    std::string s = "Opt_";
                    s += mangle(v.inner);
                    return s;
                } else if constexpr (std::is_same_v<T, KeyTypeSem>) {
                    return "Key_" + mangle(v.payload);
                } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                    std::string s = "Res_";
                    s += mangle(v.ok);
                    s += '_';
                    s += mangle(v.err);
                    return s;
                } else if constexpr (std::is_same_v<T, DynTraitSem>) {
                    return std::string(v.is_own ? "OwnDyn_" : "Dyn_") + dyn_dispatch_key(id);
                } else if constexpr (std::is_same_v<T, TypeVariableSem>) {
                    return "TypeVar" + std::to_string(id);
                } else {
                    std::string name = (v.requires_unsafe ? "UnsafeFn" : "Fn") + std::to_string(v.effects);
                    for (auto param : v.params) name += "_" + mangle(param);
                    return name + "_R_" + mangle(v.ret);
                }
            },
            types_[id].kind);
    }

    [[nodiscard]] std::string to_string(SemTypeId id) const {
        if (id >= types_.size()) return "<invalid>";
        return std::visit(
            [&](const auto& v) -> std::string {
                using T = std::decay_t<decltype(v)>;
                if constexpr (std::is_same_v<T, PrimType>) {
                    switch (v.kind) {
                        case PrimType::Kind::Void: return "void";
                        case PrimType::Kind::Bool: return "bool";
                        case PrimType::Kind::I8: return "i8";
                        case PrimType::Kind::I16: return "i16";
                        case PrimType::Kind::I32: return "i32";
                        case PrimType::Kind::I64: return "i64";
                        case PrimType::Kind::I128: return "i128";
                        case PrimType::Kind::U8: return "u8";
                        case PrimType::Kind::U16: return "u16";
                        case PrimType::Kind::U32: return "u32";
                        case PrimType::Kind::U64: return "u64";
                        case PrimType::Kind::U128: return "u128";
                        case PrimType::Kind::ISize: return "isize";
                        case PrimType::Kind::USize: return "usize";
                        case PrimType::Kind::F32: return "f32";
                        case PrimType::Kind::F64: return "f64";
                        case PrimType::Kind::Char: return "char";
                        case PrimType::Kind::String: return "String";
                        case PrimType::Kind::Bytes: return "Bytes";
                        case PrimType::Kind::ArenaMgr: return "ArenaMgr";
                        case PrimType::Kind::Error: return "<error>";
                        case PrimType::Kind::Unknown: return "_";
                    }
                    return "?";
                } else if constexpr (std::is_same_v<T, StructTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                    return std::string(detail::ref_cap_prefix(v.cap)) + to_string(v.inner);
                } else if constexpr (std::is_same_v<T, RawPointerSem>) {
                    return std::string(v.is_mut ? "*mut " : "*") + to_string(v.pointee);
                } else if constexpr (std::is_same_v<T, SliceTypeSem>) {
                    return std::string(v.is_mut ? "[]mut " : "[]") + to_string(v.element);
                } else if constexpr (std::is_same_v<T, ConstScalarSem>) {
                    if (v.declared_type == bool_type()) return v.value ? "true" : "false";
                    if (is_signed_int(v.declared_type)) return std::to_string(std::bit_cast<int64_t>(v.value));
                    return std::to_string(v.value);
                } else if constexpr (std::is_same_v<T, FixedArraySem>) {
                    return "[" + std::to_string(v.length) + "]" + to_string(v.element);
                } else if constexpr (std::is_same_v<T, EnumTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, ErrorUnionTypeSem>) {
                    std::string s;
                    for (size_t i = 0; i < v.members.size(); ++i) {
                        if (i > 0) s += " | ";
                        s += to_string(v.members[i]);
                    }
                    return s;
                } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
                    return "Option[" + to_string(v.inner) + "]";
                } else if constexpr (std::is_same_v<T, KeyTypeSem>) {
                    return "Key[" + to_string(v.payload) + "]";
                } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                    return "Result[" + to_string(v.ok) + ", " + to_string(v.err) + "]";
                } else if constexpr (std::is_same_v<T, DynTraitSem>) {
                    std::string spelling = (v.is_own ? "own dyn " : "dyn ") + v.trait_name;
                    if (v.arguments.empty() && v.associated.empty()) return spelling;
                    std::string separator = "[";
                    for (const auto argument : v.arguments) {
                        spelling += separator + to_string(argument);
                        separator = ", ";
                    }
                    for (const auto& [name, binding] : v.associated) {
                        spelling += separator + name + " = " + to_string(binding);
                        separator = ", ";
                    }
                    return spelling + "]";
                } else if constexpr (std::is_same_v<T, TypeVariableSem>) {
                    return "$" + std::to_string(v.ordinal);
                } else if constexpr (std::is_same_v<T, FnTypeSem>) {
                    std::string s;
                    if (v.effects & 0x04) s += "@pure ";
                    if (v.effects & 0x02) s += "@no_alloc ";
                    if (v.effects & 0x01) s += "@no_suspend ";
                    s += "fn(";
                    for (size_t i = 0; i < v.params.size(); ++i) {
                        if (i > 0) s += ", ";
                        s += to_string(v.params[i]);
                    }
                    return s + ") -> " + to_string(v.ret);
                }
            },
            types_[id].kind);
    }

private:
    enum class Property {
        Unique, View, NoEquality, Reference, ArenaHandle, String, UniversalRef, Slice, AnyError,
        TempRef, IslandBuffer, OpaqueStorage, UnsafeCell, MutableRef
    };

    bool has_property(SemTypeId id, Property property, std::unordered_set<SemTypeId>& active) const {
        if (is_unknown(id) || is_error(id)) return false;
        if (property == Property::ArenaHandle && is_mem_manager(id)) return true;
        if (property == Property::String && id == string_id_) return true;
        if (property == Property::IslandBuffer && (id == string_id_ || id == bytes_id_)) return true;
        if (id >= types_.size()) return property == Property::NoEquality;
        if (!active.insert(id).second) return property == Property::NoEquality;
        const auto has = [&](SemTypeId nested) { return has_property(nested, property, active); };
        const bool result = std::visit([&](const auto& type) {
            using T = std::decay_t<decltype(type)>;
            if constexpr (std::is_same_v<T, StructTypeSem>) {
                if (island(id)) return property == Property::Unique || property == Property::NoEquality;
                if (heap_collection(id)) {
                    if (property == Property::IslandBuffer) return true;
                    if (property == Property::OpaqueStorage &&
                        (type.generic_name == "SlotMap" || type.generic_name == "TaggedSlotMap")) return true;
                    if (std::ranges::any_of(type.type_arguments, has)) return true;
                }
                if (property == Property::IslandBuffer && type.defining_pkg == "std.bytes" &&
                    type.name == "Bytes") return true;
                if (unsafe_cell(id)) {
                    if (property == Property::OpaqueStorage || property == Property::UnsafeCell ||
                        property == Property::IslandBuffer) return true;
                    if ((property == Property::UniversalRef || property == Property::Reference) &&
                        has(type.type_arguments.front())) return true;
                }
                if (property == Property::AnyError && type.defining_pkg == "std.err" &&
                    type.name == "AnyError") return true;
                if ((type.is_unique && (property == Property::Unique || property == Property::NoEquality)) ||
                    (type.is_view && (property == Property::View || property == Property::NoEquality))) return true;
                return std::ranges::any_of(type.fields, [&](const auto& f) { return has(f.type); });
            } else if constexpr (std::is_same_v<T, EnumTypeSem>) {
                if (type.is_unique && (property == Property::Unique || property == Property::NoEquality)) return true;
                return std::ranges::any_of(type.variants, [&](const auto& v) {
                    return std::ranges::any_of(v.payload_types, has);
                });
            } else if constexpr (std::is_same_v<T, ErrorUnionTypeSem>) {
                return std::ranges::any_of(type.members, has);
            } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
                return has(type.inner);
            } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                return has(type.ok) || has(type.err);
            } else if constexpr (std::is_same_v<T, PrimType>) {
                return property == Property::NoEquality && !is_int(id) &&
                    id != bool_id_ && id != char_id_ && id != string_id_ && id != void_id_;
            } else if constexpr (std::is_same_v<T, SliceTypeSem>) {
                return property == Property::NoEquality || property == Property::Slice || has(type.element);
            } else if constexpr (std::is_same_v<T, FixedArraySem>) {
                return property == Property::NoEquality || has(type.element);
            } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                return !type.is_ffi_pointer && (property == Property::Reference ||
                    (property == Property::MutableRef && type.cap == detail::kRefCapMut) ||
                    (property == Property::TempRef && type.cap == detail::kRefCapTempRo) ||
                    (property == Property::UniversalRef && (type.cap == detail::kRefCapAny || type.cap == detail::kRefCapTempRo)) ||
                    (property == Property::UnsafeCell && type.cap == detail::kRefCapMut && has(type.inner)) ||
                    (property == Property::ArenaHandle && has(type.inner)));
            } else if constexpr (std::is_same_v<T, DynTraitSem>) {
                return property == Property::Reference || property == Property::NoEquality;
            } else if constexpr (std::is_same_v<T, RawPointerSem> || std::is_same_v<T, FnTypeSem>) {
                return property == Property::OpaqueStorage || property == Property::NoEquality;
            } else {
                return property == Property::NoEquality;
            }
        }, types_[id].kind);
        active.erase(id);
        return result;
    }

    [[nodiscard]] PrimType::Kind prim_kind(SemTypeId id) const noexcept {
        if (id < types_.size()) {
            if (const auto* prim = std::get_if<PrimType>(&types_[id].kind)) return prim->kind;
        }
        return PrimType::Kind::Unknown;
    }

    std::vector<SemType> types_;
    SemTypeId void_id_ = 0;
    SemTypeId bool_id_ = 0;
    SemTypeId i8_id_ = 0, i16_id_ = 0, i32_id_ = 0, i64_id_ = 0, i128_id_ = 0;
    SemTypeId u8_id_ = 0, u16_id_ = 0, u32_id_ = 0, u64_id_ = 0, u128_id_ = 0;
    SemTypeId isize_id_ = 0, usize_id_ = 0, f32_id_ = 0, f64_id_ = 0, char_id_ = 0, bytes_id_ = 0;
    SemTypeId string_id_ = 0;
    SemTypeId arena_mgr_id_ = 0;
    SemTypeId error_id_ = 0;
    SemTypeId unknown_id_ = 0;
};

inline bool c_layout_type(const TypePool& types, SemTypeId type, bool allow_void = false,
                          bool allow_transparent = false, unsigned depth = 0) {
    if (depth > 64 || type >= types.size()) return false;
    if (type == types.void_type()) return allow_void;
    if ((types.is_int_type(type) && types.int_bit_width(type) <= 64) || types.is_float_type(type) ||
        type == types.bool_type() || type == types.char_type() || type == types.string_type() ||
        types.raw_pointer(type)) return true;
    if (const auto* array = types.fixed_array(type)) {
        return array->length > 0 && c_layout_type(types, array->element, false, false, depth + 1);
    }
    if (const auto* record = std::get_if<StructTypeSem>(&types.get(type).kind);
        record && !record->is_view && !record->fields.empty() &&
        (record->is_repr_c || (allow_transparent && record->transparent))) {
        return std::ranges::all_of(record->fields, [&](const auto& field) {
            return c_layout_type(types, field.type, record->transparent, record->transparent, depth + 1);
        });
    }
    return false;
}

inline bool c_abi_type(const TypePool& types, SemTypeId type, bool allow_void = false) {
    return !types.fixed_array(type) && c_layout_type(types, type, allow_void, true);
}

}  // namespace keel::sema
