#pragma once

#include "keel/build/manifest.hpp"

#include <cstdint>
#include <string>
#include <unordered_map>
#include <variant>
#include <vector>

namespace keel::build {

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
