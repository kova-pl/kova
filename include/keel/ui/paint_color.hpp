#pragma once

#include <cstdint>

namespace keel::ui {

struct Rgba8 {
    uint8_t r;
    uint8_t g;
    uint8_t b;
    uint8_t a;
};

constexpr Rgba8 rgba8_from_rrggbbaa(uint32_t bits) noexcept {
    return {static_cast<uint8_t>((bits >> 24) & 0xff),
            static_cast<uint8_t>((bits >> 16) & 0xff),
            static_cast<uint8_t>((bits >> 8) & 0xff),
            static_cast<uint8_t>(bits & 0xff)};
}

} // namespace keel::ui
