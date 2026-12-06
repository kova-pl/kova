#pragma once

#include <cstdint>
#include <filesystem>
#include <functional>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace keel::build {

struct WasmChunk;

// The emitter receives the chunk's own sources and logical imports. Its
// output must be independent of both upstream uses and dependency binaries.
using WasmChunkCompiler = std::function<bool(const WasmChunk&, std::string&, std::string&)>;

class GlobalCacheLayout {
public:
    explicit GlobalCacheLayout(std::filesystem::path root);

    [[nodiscard]] const std::filesystem::path& root() const noexcept { return root_; }
    [[nodiscard]] std::filesystem::path cas_path(std::string_view digest) const;
    [[nodiscard]] std::filesystem::path cgu_object_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path kir_manifest_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path action_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path lock_path(std::string_view key) const;

private:
    std::filesystem::path root_;
};

// Small, checksummed indexes for module CGU keys and per-CGU artifact digests.
// Missing or invalid indexes are cache misses. Publication is atomic.
[[nodiscard]] std::vector<std::string> read_cgu_cache_index(const std::filesystem::path& path);
void write_cgu_cache_index(const std::filesystem::path& path, std::span<const std::string> digests);

// Precedence: explicit override > KEEL_GLOBAL_CACHE_DIR > XDG/HOME/LOCALAPPDATA.
[[nodiscard]] std::filesystem::path resolve_global_cache_root(
    std::optional<std::filesystem::path> override = std::nullopt);

// Precedence: explicit override > KEEL_LOCAL_CACHE_DIR > <project>/.keel-cache.
[[nodiscard]] std::filesystem::path resolve_local_cache_root(
    const std::filesystem::path& project,
    std::optional<std::filesystem::path> override = std::nullopt);

// Normalizes separators and lexical `.`/`..` components without touching the disk.
[[nodiscard]] std::string normalize_cache_path(std::string_view path);

struct PathMapping {
    std::string real_prefix;
    std::string virtual_prefix;
};

// Maps absolute build-time paths onto stable logical roots so independent projects
// at different disk locations produce identical action keys.
class PathVirtualizer {
public:
    static constexpr std::string_view kPackageRoot = "/keel-pkg";
    static constexpr std::string_view kWorkspaceRoot = "/keel-ws";

    void add_mapping(std::string real_prefix, std::string virtual_prefix);
    [[nodiscard]] std::string virtualize(std::string_view path) const;
    [[nodiscard]] bool empty() const noexcept { return mappings_.empty(); }
    [[nodiscard]] const std::vector<PathMapping>& mappings() const noexcept { return mappings_; }

private:
    std::vector<PathMapping> mappings_;  // longest real prefix first
};

[[nodiscard]] std::string workspace_virtual_prefix(std::string_view package);

// RAII cross-process exclusive lock. POSIX uses flock(LOCK_EX); Windows uses LockFileEx.
class SingleflightLock {
public:
    explicit SingleflightLock(std::filesystem::path lock_path);
    ~SingleflightLock();

    SingleflightLock(SingleflightLock&& other) noexcept;
    SingleflightLock& operator=(SingleflightLock&& other) noexcept;
    SingleflightLock(const SingleflightLock&) = delete;
    SingleflightLock& operator=(const SingleflightLock&) = delete;

    [[nodiscard]] bool owns_lock() const noexcept { return locked_; }
    [[nodiscard]] const std::filesystem::path& path() const noexcept { return path_; }
    void unlock();

private:
#ifdef _WIN32
    void* handle_ = nullptr;
#else
    int fd_ = -1;
#endif
    std::filesystem::path path_;
    bool locked_ = false;
};

}  // namespace keel::build
