#pragma once

#include <cstdint>
#include <string>
#include <string_view>

namespace keel::codegen {

enum class Endian : uint8_t { Little, Big };

struct TargetDescriptor {
    std::string triple;
    std::string os;
    std::string arch;
    std::string abi;
    uint16_t pointer_width = 0;  // Bits.
    Endian endian = Endian::Little;
    uint32_t abi_version = 1;
    uint32_t kir_version = 2;

    [[nodiscard]] constexpr uint16_t pointer_bytes() const noexcept { return pointer_width / 8; }

    bool operator==(const TargetDescriptor&) const = default;
};

// Stable FNV-1a over the length-prefixed strings and fixed-width little-endian fields.
[[nodiscard]] uint64_t target_abi_fingerprint(const TargetDescriptor& target) noexcept;
// Stable FNV-1a over the package fingerprint, "::", and the canonical mangled name.
[[nodiscard]] uint64_t keel_semantic_type_id_64(std::string_view package_fingerprint,
                                              std::string_view canonical_name) noexcept;
[[nodiscard]] bool is_abi_compatible(const TargetDescriptor& a, const TargetDescriptor& b) noexcept;

}  // namespace keel::codegen
