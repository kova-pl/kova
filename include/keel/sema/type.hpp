#pragma once

#include <cstdint>
#include <string>
#include <variant>
#include <vector>

namespace keel::sema {

using SemTypeId = uint32_t;
inline constexpr SemTypeId kInvalidType = 0xFFFF'FFFFu;

struct PrimType {
    enum class Kind : uint8_t { Void, Bool, I64, F64, String, Error, Unknown };
    Kind kind = Kind::Unknown;
};

struct StructFieldSem {
    std::string name;
    SemTypeId type = kInvalidType;
};

struct StructTypeSem {
    std::string name;
    bool is_value = false;
    std::vector<StructFieldSem> fields;
};

struct EnumTypeSem {
    std::string name;
    std::vector<std::string> variants;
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
    std::variant<PrimType, StructTypeSem, EnumTypeSem, OptionTypeSem, ResultTypeSem, FnTypeSem> kind;
};

class TypePool {
public:
    TypePool() {
        void_id_ = add(SemType{PrimType{PrimType::Kind::Void}});
        bool_id_ = add(SemType{PrimType{PrimType::Kind::Bool}});
        i64_id_ = add(SemType{PrimType{PrimType::Kind::I64}});
        f64_id_ = add(SemType{PrimType{PrimType::Kind::F64}});
        string_id_ = add(SemType{PrimType{PrimType::Kind::String}});
        error_id_ = add(SemType{PrimType{PrimType::Kind::Error}});
        unknown_id_ = add(SemType{PrimType{PrimType::Kind::Unknown}});
    }

    [[nodiscard]] SemTypeId void_type() const noexcept { return void_id_; }
    [[nodiscard]] SemTypeId bool_type() const noexcept { return bool_id_; }
    [[nodiscard]] SemTypeId i64_type() const noexcept { return i64_id_; }
    [[nodiscard]] SemTypeId f64_type() const noexcept { return f64_id_; }
    [[nodiscard]] SemTypeId string_type() const noexcept { return string_id_; }
    [[nodiscard]] SemTypeId error_type() const noexcept { return error_id_; }
    [[nodiscard]] SemTypeId unknown_type() const noexcept { return unknown_id_; }

    SemTypeId add(SemType t) {
        const auto id = static_cast<SemTypeId>(types_.size());
        types_.push_back(std::move(t));
        return id;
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

    [[nodiscard]] SemType& get(SemTypeId id) noexcept { return types_[id]; }
    [[nodiscard]] const SemType& get(SemTypeId id) const noexcept { return types_[id]; }
    [[nodiscard]] size_t size() const noexcept { return types_.size(); }

    [[nodiscard]] bool is_error(SemTypeId id) const noexcept { return id == error_id_ || id == kInvalidType; }
    [[nodiscard]] bool is_unknown(SemTypeId id) const noexcept { return id == unknown_id_; }
    [[nodiscard]] bool is_result(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<ResultTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_option(SemTypeId id) const noexcept {
        return id < types_.size() && std::holds_alternative<OptionTypeSem>(types_[id].kind);
    }
    [[nodiscard]] bool is_numeric(SemTypeId id) const noexcept {
        return id == i64_id_ || id == f64_id_;
    }

    [[nodiscard]] bool compatible(SemTypeId a, SemTypeId b) const noexcept {
        if (a == b) return true;
        if (is_error(a) || is_error(b) || is_unknown(a) || is_unknown(b)) return true;
        if (auto* oa = std::get_if<OptionTypeSem>(&types_[a].kind)) {
            if (auto* ob = std::get_if<OptionTypeSem>(&types_[b].kind)) {
                return compatible(oa->inner, ob->inner);
            }
        }
        if (auto* ra = std::get_if<ResultTypeSem>(&types_[a].kind)) {
            if (auto* rb = std::get_if<ResultTypeSem>(&types_[b].kind)) {
                return compatible(ra->ok, rb->ok) && compatible(ra->err, rb->err);
            }
        }
        return false;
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
                        case PrimType::Kind::Error: return "<error>";
                        case PrimType::Kind::Unknown: return "_";
                    }
                    return "?";
                } else if constexpr (std::is_same_v<T, StructTypeSem>) {
                    return v.name;
                } else if constexpr (std::is_same_v<T, EnumTypeSem>) {
                    return v.name;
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
    SemTypeId error_id_ = 0;
    SemTypeId unknown_id_ = 0;
};

}  // namespace keel::sema
