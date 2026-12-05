#pragma once

#include "keel/sema/type.hpp"

#include <cstddef>
#include <cstdint>
#include <map>
#include <optional>
#include <string>
#include <vector>

namespace keel {

enum class BindingMode;

}  // namespace keel

namespace keel::sema {

struct PatternBinding {
    SemTypeId type;
    BindingMode mode;
    bool operator==(const PatternBinding&) const = default;
};

using PatternBindings = std::map<std::string, PatternBinding>;

struct CheckedPattern {
    enum class Kind { Any, Bind, Literal, Variant, Struct, Slice, Or };
    Kind kind = Kind::Any;
    SemTypeId type = kInvalidType;
    uint64_t value = 0;
    SemTypeId owner = kInvalidType;
    std::string binding{};
    BindingMode mode{};  // BindingMode::Read
    std::vector<CheckedPattern> children{};
    std::vector<uint64_t> widths{};
    std::optional<size_t> rest{};

    [[nodiscard]] bool unconstrained() const { return kind == Kind::Any || kind == Kind::Bind; }
};

struct PatternPlan {
    CheckedPattern pattern;
    PatternBindings bindings;
};

}  // namespace keel::sema
