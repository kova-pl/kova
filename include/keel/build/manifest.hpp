#pragma once

#include <cstdint>
#include <map>
#include <optional>
#include <string>
#include <string_view>
#include <variant>
#include <vector>

namespace keel::build {

struct EnumOptionValue {
    std::string tag;
    bool operator==(const EnumOptionValue&) const = default;
};

using OptionValue = std::variant<bool, int64_t, std::string, EnumOptionValue>;

struct ManifestDependency {
    std::string package;
    std::string version;
    uint64_t fingerprint = 0;
    std::string path;
    std::string url;
    std::string git;
    std::string rev;
    std::string hash;
    bool lazy = false;
    std::map<std::string, OptionValue> options;
    bool workspace = false;
};

struct Manifest {
    std::string name;
    std::string version = "0.1.0";
    uint64_t fingerprint = 0;
    std::string min_keel_version = "0.1.0";
    std::vector<std::string> paths;
    std::vector<std::string> capabilities;  // .net, .fs, .env, .proc, .ffi, .unsafe
    std::vector<std::string> dependencies;
    std::string links_native;
    std::map<std::string, ManifestDependency> deps;
    std::map<std::string, ManifestDependency> build_deps;
    std::map<std::string, ManifestDependency> dev_deps;
    bool has_explicit_version = false;
    bool publish = true;

    [[nodiscard]] bool has_dependency_alias(const std::string& alias) const {
        return deps.contains(alias) || dev_deps.contains(alias) || build_deps.contains(alias);
    }
};

struct WorkspaceManifest {
    std::vector<std::string> members;
    std::string min_keel_version = "0.1.0";
    std::map<std::string, std::string> overrides;
    std::map<std::string, std::string> registries;
    std::string remote_cache_url;
    std::string remote_cache_mode;
    std::vector<std::string> default_members;
    std::vector<std::string> exclude;
    std::map<std::string, ManifestDependency> deps;
    std::vector<std::string> only_host_build_deps;
};

struct ModKovaDocument {
    std::optional<Manifest> mod_info;
    std::optional<WorkspaceManifest> workspace;
    bool has_build_fn = false;
    std::string build_fn_source;
};

struct DefaultStepDag {
    std::string package_name;
    std::string entry_bin;   // e.g. src/main.kova or src/main.keel
    std::string entry_lib;   // e.g. src/lib.kova or src/lib.keel
    std::string out_prefix = "keel-out";
    std::vector<std::string> test_files;
    std::vector<std::string> benchmark_files;
};

// The high word carries the persisted package identity. The low word binds its name.
// The one-argument overload provides a deterministic name-derived fingerprint.
[[nodiscard]] uint64_t generate_fingerprint(const std::string& pkg_name);
[[nodiscard]] uint64_t generate_fingerprint(const std::string& pkg_name, uint32_t identity);
[[nodiscard]] bool verify_fingerprint(const std::string& pkg_name, uint64_t fp) noexcept;
[[nodiscard]] std::string format_fingerprint_hex(uint64_t fp);
[[nodiscard]] bool valid_package_name(std::string_view name) noexcept;
[[nodiscard]] bool valid_capability(std::string_view capability) noexcept;

// Pure-data isomorphic parser for `keel.mod`, `keel.work`, and unified `mod.kova` (zero code execution).
[[nodiscard]] bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err);
[[nodiscard]] bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err);
[[nodiscard]] bool parse_mod_kova(const std::string& content, ModKovaDocument& out, std::string& err);

[[nodiscard]] std::string render_mod_kova(const Manifest& mod,
                                          const WorkspaceManifest* workspace = nullptr,
                                          std::string_view build_fn_source = {});

[[nodiscard]] bool match_workspace_glob(std::string_view pattern, std::string_view candidate) noexcept;
[[nodiscard]] bool is_workspace_path_excluded(const WorkspaceManifest& workspace,
                                              std::string_view relative_path) noexcept;

[[nodiscard]] bool resolve_workspace_inheritance(Manifest& member,
                                                 const WorkspaceManifest& workspace,
                                                 const std::string& workspace_root,
                                                 const std::string& member_dir,
                                                 std::string& err);

// Initializes a new Keel package directory (`keel init [--bin | --lib | --work]`).
[[nodiscard]] bool init_package(const std::string& dir, const std::string& name,
                                const std::string& mode, std::string& err);

// Synthesizes a zero-boilerplate default Step DAG from package directory layout.
[[nodiscard]] DefaultStepDag synthesize_default_dag(const std::string& pkg_dir, const Manifest& mod);

// Generates an explicit `build.keel` equivalent to the default Step DAG (`--eject-build`).
[[nodiscard]] std::string eject_build_keel(const Manifest& mod, const DefaultStepDag& dag);

}  // namespace keel::build
