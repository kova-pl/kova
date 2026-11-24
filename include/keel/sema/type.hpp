#pragma once

#include <cstdint>
#include <string>
#include <variant>
#include <vector>

namespace keel::sema {

using SemTypeId = uint32_t;
inline constexpr SemTypeId kInvalidType = 0xFFFF'FFFFu;

struct PrimType {
    enum class Kind : uint8_t { Void, Bool, I64, F64, String, ArenaMgr, Error, Unknown };
    Kind kind = Kind::Unknown;
};

struct StructFieldSem {
    std::string name;
    SemTypeId type = kInvalidType;
};

struct StructTypeSem {
    std::string name;
    bool is_value = false;
    bool is_context_value = false;
    uint64_t context_type_id = 0;
    std::vector<StructFieldSem> fields;
};

struct HeapRefSem {
    SemTypeId inner = kInvalidType;
};

struct EnumVariantSem {
    std::string name;
    std::vector<SemTypeId> payload_types;
};

struct EnumTypeSem {
    std::string name;
    std::vector<EnumVariantSem> variants;
};

struct ErrorUnionTypeSem {
    std::vector<SemTypeId> members;
};

struct OptionTypeSem {
    SemTypeId inner = kInvalidType;
};

struct ResultTypeSem {
    SemTypeId ok = kInvalidType;
    SemTypeId err = kInvalidType;
};

struct FnTypeSem {
    std::vector<SemTypeId> params;
    SemTypeId ret = kInvalidType;
};

struct SemType {
    std::variant<PrimType, StructTypeSem, HeapRefSem, EnumTypeSem, ErrorUnionTypeSem, OptionTypeSem, ResultTypeSem, FnTypeSem> kind;
};

class TypePool {
public:
    TypePool() {
        void_id_ = add(SemType{PrimType{PrimType::Kind::Void}});
        bool_id_ = add(SemType{PrimType{PrimType::Kind::Bool}});
        i64_id_ = add(SemType{PrimType{PrimType::Kind::I64}});
        f64_id_ = add(SemType{PrimType{PrimType::Kind::F64}});
        string_id_ = add(SemType{PrimType{PrimType::Kind::String}});
        arena_mgr_id_ = add(SemType{PrimType{PrimType::Kind::ArenaMgr}});
        error_id_ = add(SemType{PrimType{PrimType::Kind::Error}});
        unknown_id_ = add(SemType{PrimType{PrimType::Kind::Unknown}});
    }

    [[nodiscard]] SemTypeId void_type() const noexcept { return void_id_; }
    [[nodiscard]] SemTypeId bool_type() const noexcept { return bool_id_; }
    [[nodiscard]] SemTypeId i64_type() const noexcept { return i64_id_; }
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

    SemTypeId make_heap_ref(SemTypeId inner) {
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* h = std::get_if<HeapRefSem>(&types_[i].kind)) {
                if (h->inner == inner) return i;
            }
        }
        return add(SemType{HeapRefSem{inner}});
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
        for (SemTypeId i = 0; i < types_.size(); ++i) {
            if (auto* u = std::get_if<ErrorUnionTypeSem>(&types_[i].kind)) {
                if (u->members == members) return i;
            }
        }
        return add(SemType{ErrorUnionTypeSem{std::move(members)}});
    }

    [[nodiscard]] SemType& get(SemTypeId id) noexcept { return types_[id]; }
    [[nodiscard]] const SemType& get(SemTypeId id) const noexcept { return types_[id]; }
    [[nodiscard]] size_t size() const noexcept { return types_.size(); }

    [[nodiscard]] bool is_error(SemTypeId id) const noexcept { return id == error_id_ || id == kInvalidType; }
    [[nodiscard]] bool is_unknown(SemTypeId id) const noexcept { return id == unknown_id_; }
    [[nodiscard]] bool is_heap_ref(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<HeapRefSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_result(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<ResultTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_option(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<OptionTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_error_union(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<ErrorUnionTypeSem>(types_[id].kind);
    }
    [[nodiscard]] int error_union_member_index(SemTypeId union_id, SemTypeId member_id) const noexcept {
        if (!is_error_union(union_id)) return -1;
        const auto& u = std::get<ErrorUnionTypeSem>(types_[union_id].kind);
        for (size_t i = 0; i < u.members.size(); ++i) {
            if (u.members[i] == member_id) return static_cast<int>(i);
        }
        return -1;
    }

    [[nodiscard]] bool compatible(SemTypeId expected, SemTypeId actual) const noexcept {
        if (expected == actual) return true;
        if (is_error(expected) || is_error(actual) || is_unknown(expected) || is_unknown(actual)) return true;
        if (is_error_union(expected) && error_union_member_index(expected, actual) >= 0) return true;
        if (auto* ha = std::get_if<HeapRefSem>(&types_[expected].kind)) {
            if (auto* hb = std::get_if<HeapRefSem>(&types_[actual].kind)) {
                return compatible(ha->inner, hb->inner);
            }
        }
        if (auto* oa = std::get_if<OptionTypeSem>(&types_[expected].kind)) {
            if (auto* ob = std::get_if<OptionTypeSem>(&types_[actual].kind)) {
                return compatible(oa->inner, ob->inner);
            }
        }
        if (auto* ra = std::get_if<ResultTypeSem>(&types_[expected].kind)) {
            if (auto* rb = std::get_if<ResultTypeSem>(&types_[actual].kind)) {
                return compatible(ra->ok, rb->ok) && compatible(ra->err, rb->err);
            }
        }
        return false;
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
                        case PrimType::Kind::I64: return "i64";
                        case PrimType::Kind::F64: return "f64";
                        case PrimType::Kind::String: return "String";
                        case PrimType::Kind::ArenaMgr: return "ArenaMgr";
                        default: return "unk";
                    }
                } else if constexpr (std::is_same_v<T, StructTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                    std::string s = "Ref_";
                    s += mangle(v.inner);
                    return s;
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
                } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                    std::string s = "Res_";
                    s += mangle(v.ok);
                    s += '_';
                    s += mangle(v.err);
                    return s;
                } else {
                    return "fn";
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
                        case PrimType::Kind::I64: return "i64";
                        case PrimType::Kind::F64: return "f64";
                        case PrimType::Kind::String: return "String";
                        case PrimType::Kind::ArenaMgr: return "ArenaMgr";
                        case PrimType::Kind::Error: return "<error>";
                        case PrimType::Kind::Unknown: return "_";
                    }
                    return "?";
                } else if constexpr (std::is_same_v<T, StructTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, HeapRefSem>) {
                    return "new " + to_string(v.inner);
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
                } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
                    return "Result[" + to_string(v.ok) + ", " + to_string(v.err) + "]";
                } else if constexpr (std::is_same_v<T, FnTypeSem>) {
                    std::string s = "fn(";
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
    std::vector<SemType> types_;
    SemTypeId void_id_ = 0;
    SemTypeId bool_id_ = 0;
    SemTypeId i64_id_ = 0;
    SemTypeId f64_id_ = 0;
    SemTypeId string_id_ = 0;
    SemTypeId arena_mgr_id_ = 0;
    SemTypeId error_id_ = 0;
    SemTypeId unknown_id_ = 0;
};

}  // namespace keel::sema
