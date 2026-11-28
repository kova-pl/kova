#pragma once

#include <charconv>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>

namespace keel {

struct ParsedInteger {
    uint64_t magnitude = 0;
    std::errc error{};
};

inline bool valid_format_spec(std::string_view spec) {
    if (spec == "?" || spec == "x" || spec == "X") return true;
    if (spec.size() < 3 || spec.front() != '.' || spec.back() != 'f') return false;
    spec.remove_prefix(1);
    spec.remove_suffix(1);
    unsigned precision = 0;
    for (char digit : spec) {
        if (digit < '0' || digit > '9') return false;
        precision = precision * 10 + static_cast<unsigned>(digit - '0');
        if (precision > 18) return false;
    }
    return true;
}

inline std::string decode_string_literal(std::string_view text) {
    if (text.size() < 2 || text.front() != '"' || text.back() != '"') return std::string(text);
    std::string decoded;
    for (size_t index = 1; index + 1 < text.size(); ++index) {
        if (text[index] != '\\' || index + 2 >= text.size()) {
            decoded += text[index];
            continue;
        }
        switch (text[++index]) {
            case 'n': decoded += '\n'; break;
            case 't': decoded += '\t'; break;
            case 'r': decoded += '\r'; break;
            case '0': decoded += '\0'; break;
            default: decoded += text[index]; break;
        }
    }
    return decoded;
}

inline ParsedInteger parse_integer_magnitude(std::string_view text) {
    std::string digits;
    for (char byte : text) {
        if (byte != '_') digits += byte;
    }
    int base = 10;
    if (digits.size() >= 2 && digits[0] == '0') {
        switch (digits[1]) {
            case 'x': case 'X': base = 16; break;
            case 'b': case 'B': base = 2; break;
            case 'o': case 'O': base = 8; break;
        }
    }
    const auto* start = digits.data() + (base == 10 ? 0 : 2);
    const auto* end = digits.data() + digits.size();
    ParsedInteger result;
    const auto [next, error] = std::from_chars(start, end, result.magnitude, base);
    result.error = next == end ? error : std::errc::invalid_argument;
    return result;
}

inline std::optional<uint32_t> decode_character_literal(std::string_view text) {
    if (text.size() < 3 || text.front() != '\'' || text.back() != '\'') return std::nullopt;
    const auto bytes = text.substr(1, text.size() - 2);
    if (bytes[0] == '\\') {
        if (bytes.size() != 2) return std::nullopt;
        switch (bytes[1]) {
            case 'n': return '\n';
            case 'r': return '\r';
            case 't': return '\t';
            case '0': return 0;
            case '\'': case '"': case '\\': return bytes[1];
            default: return std::nullopt;
        }
    }
    const auto first = static_cast<uint8_t>(bytes[0]);
    if (first < 0x80 && bytes.size() == 1) return first;

    size_t width;
    uint32_t value;
    if (first >= 0xc2 && first <= 0xdf) {
        width = 2;
        value = first & 0x1f;
    } else if (first >= 0xe0 && first <= 0xef) {
        width = 3;
        value = first & 0x0f;
    } else if (first >= 0xf0 && first <= 0xf4) {
        width = 4;
        value = first & 0x07;
    } else {
        return std::nullopt;
    }
    if (width != bytes.size()) return std::nullopt;
    for (size_t i = 1; i < width; ++i) {
        const auto next = static_cast<uint8_t>(bytes[i]);
        if ((next & 0xc0) != 0x80) return std::nullopt;
        value = (value << 6) | (next & 0x3f);
    }
    if ((width == 3 && value < 0x800) || (width == 4 && value < 0x10000) ||
        (value >= 0xd800 && value <= 0xdfff) || value > 0x10ffff) return std::nullopt;
    return value;
}

}  // namespace keel
