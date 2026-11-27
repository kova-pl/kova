#pragma once

#include <cstdint>
#include <string_view>

namespace keel::view_backend::detail {

inline bool valid_utf8(std::string_view bytes) noexcept {
    for (size_t i = 0; i < bytes.size();) {
        const auto first = static_cast<uint8_t>(bytes[i++]);
        if (first <= 0x7f) continue;
        if (first < 0xc2 || first > 0xf4) return false;

        const unsigned trailing = first < 0xe0 ? 1 : first < 0xf0 ? 2 : 3;
        if (trailing > bytes.size() - i) return false;
        const auto second = static_cast<uint8_t>(bytes[i]);
        if ((first == 0xe0 && second < 0xa0) || (first == 0xed && second >= 0xa0) ||
            (first == 0xf0 && second < 0x90) || (first == 0xf4 && second >= 0x90))
            return false;
        for (unsigned j = 0; j < trailing; ++j) {
            if ((static_cast<uint8_t>(bytes[i++]) & 0xc0) != 0x80) return false;
        }
    }
    return true;
}

} // namespace keel::view_backend::detail
