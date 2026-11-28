#pragma once

#include "keel/common/arena.hpp"

#include <cstdint>
#include <string_view>

namespace keel {

struct ExprTag {};
using ExprId = Handle<ExprTag>;

enum class RefCap : uint8_t { Any, Mut, Frozen, TempRo };
enum class BindingMode { Read, Mut, Move };

inline std::string_view ref_prefix(RefCap cap) {
    switch (cap) {
        case RefCap::Mut: return "ref mut ";
        case RefCap::Frozen: return "ref frozen ";
        default: return "ref ";
    }
}

}  // namespace keel
