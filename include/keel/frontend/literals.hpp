#pragma once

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

bool valid_format_spec(std::string_view spec);
std::string decode_string_literal(std::string_view text);
ParsedInteger parse_integer_magnitude(std::string_view text);
std::optional<uint32_t> decode_character_literal(std::string_view text);

}  // namespace keel
