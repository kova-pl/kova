#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <stdexcept>
#include <string>

namespace ed25519_test {

inline void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

constexpr uint8_t hex_digit(char digit) {
    if (digit >= '0' && digit <= '9') return static_cast<uint8_t>(digit - '0');
    if (digit >= 'a' && digit <= 'f') return static_cast<uint8_t>(digit - 'a' + 10);
    throw std::runtime_error("invalid hex digit");
}

template <size_t N>
constexpr auto hex(const char (&text)[N]) {
    static_assert(N % 2 == 1, "hex text must contain whole bytes");
    std::array<uint8_t, (N - 1) / 2> bytes{};
    for (size_t i = 0; i < bytes.size(); ++i) {
        bytes[i] = static_cast<uint8_t>((hex_digit(text[2 * i]) << 4) | hex_digit(text[2 * i + 1]));
    }
    return bytes;
}

constexpr auto seed_one = hex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60");
constexpr auto key_one = hex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a");

} // namespace ed25519_test
