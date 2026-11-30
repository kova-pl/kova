#pragma once

#include <cstdint>
#include <filesystem>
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
    std::string path;  // Relative to the package root for direct package dependencies.
    std::string url;
    std::string git;
    std::string rev;
    std::string hash;
    bool lazy = false;
    std::map<std::string, OptionValue> options;

    // An inherited dependency names a workspace pool entry. Only options may
    // accompany this reference, and the enclosing map still supplies the local alias.
    std::optional<std::string> workspace_alias;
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
    // Concrete dependencies keyed by pool alias. Paths are relative to the workspace root.
    std::map<std::string, ManifestDependency> deps;
};

struct ModKovaManifest {
    // A valid document declares a package, a workspace, or both.
    std::optional<Manifest> package;
    std::optional<WorkspaceManifest> workspace;
};

struct ManifestLocation {
    std::filesystem::path root;
    std::filesystem::path manifest_path;  // Absolute path to the selected file in root.
};

struct WorkspaceMember {
    ManifestLocation location;
    Manifest manifest;
};

struct ProjectContext {
    // A standalone package has no workspace. A workspace invocation can have
    // no selected package. A combined root can use the same file for both.
    std::optional<ManifestLocation> package;
    std::optional<ManifestLocation> workspace;
};

struct DefaultStepDag {
    std::string package_name;
    std::string entry_bin;   // e.g. src/main.keel
    std::string entry_lib;   // e.g. src/lib.keel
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

// Legacy pure-data codecs retain their grammar and filename diagnostics.
// They produce concrete dependencies and an empty workspace dependency pool.
// Success replaces out and clears err. Failure preserves out and sets err.
[[nodiscard]] bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err);
[[nodiscard]] bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err);

// Compatibility spelling for the keel.mod codec, also available through tidy.hpp.
[[nodiscard]] inline bool parse_manifest(const std::string& content, Manifest& out, std::string& err) {
    return parse_keel_mod(content, out, err);
}

// Success replaces out and clears err. Failure preserves out and sets err.
//
// Parses static mod.kova data with no filesystem access or code evaluation.
// Accepts Mod and Workspace record literals directly or in const declarations
// named mod and workspace. A typed declaration can use an anonymous record.
// Inherited references stay unresolved in all three package dependency scopes.
// .workspace uses the local alias. .workspace("alias") names a pool entry.
// A record with a workspace alias field can also supply an options record.
// Invalid data reports a mod.kova diagnostic with the source position.
[[nodiscard]] bool parse_mod_kova(const std::string& content, ModKovaManifest& out, std::string& err);

// Copies the referenced concrete pool entry and applies member options by key,
// with the member value taking precedence. The result has no workspace alias
// and its path, if present, is still relative to the workspace root.
// Missing aliases, inherited pool entries and mixed source/reference fields are errors.
// Success replaces out and clears err. Failure preserves out and sets err.
[[nodiscard]] bool inherit_workspace_dependency(const ManifestDependency& dependency,
                                                const WorkspaceManifest& workspace,
                                                ManifestDependency& out, std::string& err);

// Workspace member and project context discovery currently report UNIMPLEMENTED.
//
// Reads the selected workspace file and discovers its declared packages.
// Member paths are root-relative and '*' matches one directory component.
// Include a package declared at the combined root. Return each member once,
// in normalized path order. A wildcard may match no packages.
// Explicit missing packages, paths escaping the root, duplicate package names
// and unreadable or invalid manifests are errors.
[[nodiscard]] bool discover_workspace_members(const ManifestLocation& workspace,
                                              std::vector<WorkspaceMember>& out, std::string& err);

// Accepts a directory or a file within a project. An empty start uses the
// current directory. Returns absolute, normalized roots and manifest paths.
// Discovery selects mod.kova in a directory when present and otherwise selects
// the applicable legacy files keel.mod and keel.work. A selected file that
// cannot be read or parsed is an error, as is finding no project.
// The nearest package joins the nearest enclosing workspace only if it is
// a declared member or the workspace's own root package.
[[nodiscard]] bool locate_project_context(const std::filesystem::path& start,
                                          ProjectContext& out, std::string& err);

// Initializes a new Keel package directory (`keel init [--bin | --lib | --work]`).
[[nodiscard]] bool init_package(const std::string& dir, const std::string& name,
                                const std::string& mode, std::string& err);

// Synthesizes a zero-boilerplate default Step DAG from package directory layout.
[[nodiscard]] DefaultStepDag synthesize_default_dag(const std::string& pkg_dir, const Manifest& mod);

// Generates an explicit `build.keel` equivalent to the default Step DAG (`--eject-build`).
[[nodiscard]] std::string eject_build_keel(const Manifest& mod, const DefaultStepDag& dag);

}  // namespace keel::build
