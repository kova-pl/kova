#pragma once

#include <cstdint>
#include <string>
#include <unordered_map>
#include <vector>

namespace keel::build {

struct SemVer {
    uint32_t major = 0;
    uint32_t minor = 0;
    uint32_t patch = 0;

    [[nodiscard]] static bool parse(const std::string& raw, SemVer& out);
    [[nodiscard]] std::string str() const;
    [[nodiscard]] bool operator==(const SemVer& o) const noexcept = default;
    [[nodiscard]] bool operator<(const SemVer& o) const noexcept {
        if (major != o.major) return major < o.major;
        if (minor != o.minor) return minor < o.minor;
        return patch < o.patch;
    }
    // Compatibility family key: `1.x` -> "1", `0.y.z` -> "0.y"
    [[nodiscard]] std::string compat_family() const {
        return major >= 1 ? std::to_string(major) : ("0." + std::to_string(minor));
    }
};

struct DepOptionReq {
    std::string key;
    std::string value;
    bool is_additive = false;  // @additive bool option (idempotent union)
};

struct DepRequirement {
    std::string requester;     // package declaring this dependency
    std::string local_alias;   // local import name (e.g. "pg_wire", "pg_v1", "pg_v2")
    std::string name;
    uint64_t fingerprint = 0;
    SemVer min_version;
    std::vector<DepOptionReq> options;
};

struct ResolvedPackage {
    std::string name;
    uint64_t fingerprint = 0;
    std::string compat_family;
    SemVer selected_version;
    std::string mangled_id;  // (name, fingerprint, compat_family)
    std::unordered_map<std::string, std::string> resolved_options;
    std::string local_override_path;
};

struct ResolutionGraph {
    std::vector<ResolvedPackage> packages;
    // Maps (requester + "::" + local_alias) -> mangled_id
    std::unordered_map<std::string, std::string> alias_map;
};

// Deterministic linear-time MinVer resolver supporting same-major MVS,
// cross-major (v1/v2) side-by-side coexistence, typed package options, and keel.work overrides.
class MinVerResolver {
public:
    void add_requirement(DepRequirement req) { reqs_.push_back(std::move(req)); }
    void add_workspace_override(std::string pkg_name, std::string local_path) {
        overrides_[std::move(pkg_name)] = std::move(local_path);
    }

    [[nodiscard]] bool resolve(ResolutionGraph& out, std::string& err) const;

private:
    std::vector<DepRequirement> reqs_;
    std::unordered_map<std::string, std::string> overrides_;
};

}  // namespace keel::build
