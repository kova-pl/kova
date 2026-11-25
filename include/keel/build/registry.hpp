#pragma once

#include <string>
#include <unordered_set>
#include <vector>

namespace keel::build {

struct SparseIndexRecord {
    std::string name;
    std::string version;
    std::string hash;  // deterministic 256-bit content hash
    std::string url;
    std::vector<std::string> capabilities;
};

struct LockEntry {
    std::string name;
    std::string version;
    std::string hash;
    std::string url;
    bool lazy = false;
    std::vector<std::string> capabilities;
};

struct Lockfile {
    std::vector<LockEntry> entries;
};

struct CapabilityEscalation {
    std::string package_name;
    std::string old_version;
    std::string new_version;
    std::vector<std::string> added_capabilities;
};

// Computes standard Sparse HTTP index relative path (`1/a`, `2/ab`, `3/a/abc`, `ab/cd/abcd`).
[[nodiscard]] std::string sparse_index_rel_path(const std::string& pkg_name);

// Parses NDJSON lines from a Sparse HTTP registry index.
[[nodiscard]] bool parse_sparse_index_ndjson(const std::string& ndjson,
                                             std::vector<SparseIndexRecord>& out,
                                             std::string& err);

// Computes deterministic 256-bit canonical directory-tree hash honoring `paths` whitelist
// (stripping host uid/gid/mtime).
[[nodiscard]] std::string compute_package_tree_hash(const std::string& dir,
                                                    const std::vector<std::string>& paths_whitelist);

// Serializes and parses `keel.lock`.
[[nodiscard]] std::string serialize_keel_lock(const Lockfile& lock);
[[nodiscard]] bool parse_keel_lock(const std::string& content, Lockfile& out, std::string& err);

// Verifies `--locked` hash integrity (skips inactive `lazy: true` entries with zero I/O).
[[nodiscard]] bool verify_locked_entry(const LockEntry& entry,
                                       bool is_active_platform,
                                       const std::string& pkg_dir,
                                       const std::vector<std::string>& paths_whitelist,
                                       std::string& err);

// Supply-chain Capability Escalation Gate: detects newly added privileged capabilities
// (`.net`, `.fs`, `.env`, `.proc`, `.ffi`, `.unsafe`) between old and new `keel.lock`.
[[nodiscard]] std::vector<CapabilityEscalation> audit_capability_escalation(
    const Lockfile& old_lock,
    const Lockfile& new_lock);

// Exports verified packages into an offline `vendor/` directory.
[[nodiscard]] bool vendor_packages(const Lockfile& lock,
                                   const std::string& cache_root,
                                   const std::string& vendor_dir,
                                   std::string& err);

}  // namespace keel::build
