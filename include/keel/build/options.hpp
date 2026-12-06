#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>

namespace keel::build {

inline constexpr int opt_size = 4;
inline constexpr int opt_min_size = 5;

[[nodiscard]] constexpr bool valid_opt_level(int64_t level) {
    return level == 0 || (level >= 2 && level <= opt_min_size);
}

[[nodiscard]] std::optional<int> parse_opt_flag(std::string_view flag);
[[nodiscard]] std::optional<uint64_t> parse_cli_uint(std::string_view value);

struct TargetTriple {
    std::string arch = "x86_64";
    std::string os = "linux";
    std::string abi = "gnu";
    bool system_libs = false;

    [[nodiscard]] std::string str() const { return arch + "-" + os + "-" + abi; }
    [[nodiscard]] static bool parse(const std::string& triple, TargetTriple& out);
};

}  // namespace keel::build
