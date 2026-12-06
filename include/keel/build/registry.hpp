#pragma once

#include <cstdint>
#include <string>
#include <string_view>

namespace keel::build {

// BLAKE3-256 in lowercase hexadecimal, without a format prefix.
[[nodiscard]] std::string blake3_hex(std::string_view bytes);

// Stable namespace identity. It is independent of private source edits and
// of metadata that itself contains IDs derived from this fingerprint.
[[nodiscard]] std::string package_fingerprint(std::string_view canonical_package);
// First eight digest bytes, interpreted in digest (big-endian) order.
[[nodiscard]] uint64_t semantic_id_64(std::string_view fingerprint, std::string_view canonical_name);

}  // namespace keel::build
