#pragma once

#include "keel/build/manifest.hpp"

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <variant>
#include <vector>

namespace keel::build {

inline constexpr int opt_size = 4;
inline constexpr int opt_min_size = 5;

[[nodiscard]] constexpr bool valid_opt_level(int64_t level) {
    return level == 0 || (level >= 2 && level <= opt_min_size);
}

[[nodiscard]] std::optional<int> parse_opt_flag(std::string_view flag);
[[nodiscard]] std::optional<uint64_t> parse_cli_uint(std::string_view value);

enum class LinkageMode { Auto, Dynamic, Static };
enum class NativeLinker { Lld, Mold };
[[nodiscard]] std::optional<LinkageMode> parse_linkage_mode(std::string_view value);
[[nodiscard]] std::optional<NativeLinker> parse_native_linker(std::string_view value);

enum class ReleaseSymbols { None, LineTables };
[[nodiscard]] std::optional<ReleaseSymbols> parse_release_symbols(std::string_view value);

struct BuildOptionDef {
    std::string name;
    std::string description;
    OptionValue default_value;
    OptionValue current_value;
    std::vector<std::string> enum_tags;
    bool additive = false;
};

struct TargetTriple {
    std::string arch = "x86_64";
    std::string os = "linux";
    std::string abi = "gnu";
    bool system_libs = false;

    [[nodiscard]] std::string str() const { return arch + "-" + os + "-" + abi; }
    [[nodiscard]] static bool parse(const std::string& triple, TargetTriple& out);
};

// Strongly-typed `b.option[T]` registry, `-D` CLI parser, `--help` generator,
// and `build_cfg` Keel source module emitter.
class BuildOptions {
public:
    void declare_bool(std::string name, std::string desc, bool def);
    void declare_i64(std::string name, std::string desc, int64_t def);
    void declare_string(std::string name, std::string desc, std::string def);
    [[nodiscard]] bool declare(BuildOptionDef definition, std::string& err);
    [[nodiscard]] bool declare_enum(std::string name, std::string desc, std::vector<std::string> tags,
                                    std::string def, std::string& err);

    // Parses `-Dkey=val` arguments with strict type checking.
    [[nodiscard]] bool apply_flag(const std::string& key, const std::string& raw_val, std::string& err);
    [[nodiscard]] bool apply_value(const std::string& key, const OptionValue& value, std::string& err);
    [[nodiscard]] const BuildOptionDef* find(const std::string& key) const;
    [[nodiscard]] const std::vector<BuildOptionDef>& definitions() const noexcept { return defs_; }
    [[nodiscard]] std::string render_help() const;
    [[nodiscard]] std::string emit_build_cfg_keel() const;
    [[nodiscard]] uint64_t option_hash() const;

private:
    void declare_scalar(std::string name, std::string desc, OptionValue def);
    std::vector<BuildOptionDef> defs_;
    std::unordered_map<std::string, size_t> index_;
};

// Enforces global uniqueness of `links_native` across a dependency closure to prevent C symbol collisions.
[[nodiscard]] bool validate_links_native_unique(const std::vector<Manifest>& closure, std::string& err);

}  // namespace keel::build
