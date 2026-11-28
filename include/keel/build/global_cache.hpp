#pragma once

#include <cstdint>
#include <filesystem>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <span>
#include <set>
#include <string>
#include <string_view>
#include <vector>

namespace keel::build {

// A same-filesystem, exclusively reserved temporary file. Commit flushes data
// before publication. Immutable commits return false if another writer won.
class CacheTempFile {
public:
    explicit CacheTempFile(const std::filesystem::path& destination);
    ~CacheTempFile();
    CacheTempFile(const CacheTempFile&) = delete;
    CacheTempFile& operator=(const CacheTempFile&) = delete;

    void write(std::string_view bytes);
    bool reflink_from(const std::filesystem::path& source);
    bool commit(const std::filesystem::path& destination, bool immutable,
                std::filesystem::perms mode = std::filesystem::perms::unknown);
    [[nodiscard]] const std::filesystem::path& path() const noexcept { return path_; }

private:
    std::filesystem::path path_;
#ifdef _WIN32
    void* handle_ = nullptr;
#else
    int fd_ = -1;
#endif
};

// Install already-flushed data staged on the destination filesystem.
bool install_cache_file(const std::filesystem::path& staged, const std::filesystem::path& destination,
                        bool immutable);
void sync_cache_file(const std::filesystem::path& path);
// Flush directory entries from the given directory up through its ancestors.
void sync_cache_directory_chain(const std::filesystem::path& path);
void ensure_cache_directory(const std::filesystem::path& path);
[[nodiscard]] std::string cache_random_suffix();
void publish_cache_file(const std::filesystem::path& path, std::string_view bytes, bool immutable = true,
                        std::filesystem::perms mode = std::filesystem::perms::unknown);

// Deliver a completed artifact with atomic visibility and return its logical size.
[[nodiscard]] uint64_t deliver_cache_file(const std::filesystem::path& source,
                                          const std::filesystem::path& destination);

struct CachedActionResult;
struct WasmChunk;

// The emitter receives the chunk's own sources and logical imports. Its
// output must be independent of both upstream uses and dependency binaries.
using WasmChunkCompiler = std::function<bool(const WasmChunk&, std::string&, std::string&)>;

inline constexpr uint32_t kSpecializationAbiRevision = 1;

struct SpecializationSpec {
    // Content identity of the defining function, including its signature and
    // transitive implementation inputs used by the compiled specialization.
    std::string fn_id;
    // Canonical type spellings, in generic declaration order.
    std::vector<std::string> concrete_type_args;
    std::string target_abi_fingerprint;
    // Logical package or symbol identity -> public contract digest.
    std::map<std::string, std::string> bmeta_deps;
    uint32_t spec_abi_rev = kSpecializationAbiRevision;
};

[[nodiscard]] std::string specialization_key(const SpecializationSpec& spec);

// Canonical on-disk layout of the shared user cache:
//   cas/<2>/<digest>          immutable content-addressed blobs
//   cas/<2>/cgu-<key>.o      CGU objects and their digest/debug sidecars
//   cas/<2>/kir-<key>.cgu    ordered module CGU keys
//   ac/<2>/<key>              action cache records
//   p/<2>/<pkg_hash>/         read-only unpacked third-party packages
//   rt/<toolchain_target>/    shared runtime/std cache
//   locks/<2>/<key>.lock      cross-process singleflight locks
class GlobalCacheLayout {
public:
    explicit GlobalCacheLayout(std::filesystem::path root);

    [[nodiscard]] const std::filesystem::path& root() const noexcept { return root_; }
    [[nodiscard]] std::filesystem::path cas_path(std::string_view digest) const;
    [[nodiscard]] std::filesystem::path cgu_object_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path kir_manifest_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path action_path(std::string_view key) const;
    [[nodiscard]] std::filesystem::path package_shard(std::string_view hash) const;
    [[nodiscard]] std::filesystem::path package_path(std::string_view hash) const;
    [[nodiscard]] std::filesystem::path runtime_path(std::string_view target) const;
    [[nodiscard]] std::filesystem::path lock_path(std::string_view key) const;

private:
    std::filesystem::path root_;
};

// Small, checksummed indexes for module CGU keys and per-CGU artifact digests.
// Missing or invalid indexes are cache misses. Publication is atomic.
[[nodiscard]] std::vector<std::string> parse_cgu_cache_index(std::string_view filename,
                                                              std::string_view bytes);
[[nodiscard]] std::vector<std::string> read_cgu_cache_index(const std::filesystem::path& path);
void write_cgu_cache_index(const std::filesystem::path& path, std::span<const std::string> digests);

// Merged native dependencies carry a stable loader name and, on Windows,
// ship with an import archive. Publish the complete directory in one rename.
using NativeDylibBuilder = std::function<bool(const std::filesystem::path&, std::string&)>;
[[nodiscard]] bool cache_native_dylib(const GlobalCacheLayout& layout, std::string_view key,
                                      std::string_view suffix, const NativeDylibBuilder& link,
                                      std::filesystem::path& library, std::string& error);

enum class ZoneStorageFormat { LooseMmap, ImmutablePack, StreamBundle, VirtualRoTree };
enum class IoProfile { Auto, LocalNvme, NetworkLowIo, OverlaySandbox, HddSequential };

struct CacheZones {
    std::filesystem::path workspace, scratch, hot_exec, cold_shared, local_cache;
    std::filesystem::path overlay_upperdir;
    std::vector<std::filesystem::path> read_only_base_dirs;
    std::string workspace_id;
    IoProfile profile = IoProfile::Auto;

    [[nodiscard]] bool low_io() const noexcept {
        return profile == IoProfile::NetworkLowIo || profile == IoProfile::OverlaySandbox ||
               profile == IoProfile::HddSequential;
    }
};

struct CacheIoStats {
    uint64_t source_files_read = 0, stat_count = 0, sequential_bytes = 0;
};

[[nodiscard]] std::optional<IoProfile> parse_io_profile(std::string_view value);
[[nodiscard]] std::string_view io_profile_name(IoProfile profile);
[[nodiscard]] std::string_view storage_format_name(ZoneStorageFormat format);
[[nodiscard]] CacheZones resolve_cache_zones(
    const std::filesystem::path& workspace, std::optional<IoProfile> profile = {},
    std::optional<std::filesystem::path> global = {}, std::optional<std::filesystem::path> local = {});
void set_cli_io_profile(IoProfile profile);
void set_cli_hot_cache(const std::filesystem::path& path);
void set_cache_workspace(const std::filesystem::path& workspace);
[[nodiscard]] CacheZones current_cache_zones();
[[nodiscard]] CacheIoStats& cache_io_stats();
[[nodiscard]] std::optional<std::string> read_workspace_source(
    const std::filesystem::path& file, std::string& error);
[[nodiscard]] std::filesystem::path create_cache_scratch_directory(
    const std::filesystem::path& root, std::string_view prefix);
[[nodiscard]] std::filesystem::path cache_lock_path(const std::filesystem::path& fallback,
                                                     const std::filesystem::path& scratch);
[[nodiscard]] std::string cache_zones_json(const CacheZones& zones, const CacheIoStats& stats = {});

// Snapshot each queried directory once. Confirm misses with the filesystem
// when case-sensitive matching is uncertain. Callers still resolve symlinks.
class WorkspaceDirectoryIndex {
public:
    [[nodiscard]] bool may_contain(const std::filesystem::path& path);

private:
    struct Listing {
        std::set<std::filesystem::path> names;
        bool complete = false;
        bool exact = false;
    };
    std::map<std::filesystem::path, Listing> directories_;
};

struct CacheRoots {
    std::filesystem::path global;
    std::filesystem::path local;
    std::string global_source;  // "explicit" / "KEEL_GLOBAL_CACHE_DIR" / "XDG_CACHE_HOME" / ...
    bool global_packages_enabled = false;
};

// Precedence: explicit override > KEEL_GLOBAL_CACHE_DIR > XDG/HOME/LOCALAPPDATA.
[[nodiscard]] std::filesystem::path resolve_global_cache_root(
    std::optional<std::filesystem::path> override = std::nullopt);

// Precedence: explicit override > KEEL_LOCAL_CACHE_DIR > workspace-specific scratch.
[[nodiscard]] std::filesystem::path resolve_local_cache_root(
    const std::filesystem::path& project,
    std::optional<std::filesystem::path> override = std::nullopt);

[[nodiscard]] CacheRoots resolve_cache_roots(
    const std::filesystem::path& project,
    std::optional<std::filesystem::path> global_override = std::nullopt,
    std::optional<std::filesystem::path> local_override = std::nullopt);

// True when the caller explicitly opted into the shared package cache.
[[nodiscard]] bool global_package_cache_enabled();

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
    [[nodiscard]] std::string devirtualize(std::string_view path) const;
    [[nodiscard]] bool empty() const noexcept { return mappings_.empty(); }
    [[nodiscard]] const std::vector<PathMapping>& mappings() const noexcept { return mappings_; }

private:
    std::vector<PathMapping> mappings_;  // longest real prefix first
};

[[nodiscard]] std::string package_virtual_prefix(std::string_view name, std::string_view version,
                                                 std::string_view hash);
[[nodiscard]] std::string workspace_virtual_prefix(std::string_view package);
[[nodiscard]] std::string virtualize_path(std::string_view path, const PathVirtualizer& virtualizer);
[[nodiscard]] std::string devirtualize_path(std::string_view path, const PathVirtualizer& virtualizer);

struct FileStatKey {
    uint64_t device = 0;
    uint64_t inode = 0;
    uint64_t size = 0;
    uint64_t mtime_ns = 0;
    uint64_t ctime_ns = 0; // Zero when inode change time is unavailable.

    auto operator<=>(const FileStatKey&) const = default;
};

// Persistent `(device, inode, size, mtime_ns, ctime_ns) -> blake3` index. A hit avoids the
// full-file BLAKE3 read while still handing genuine content hashes to ActionKey.
class WorkspaceHashIndex {
public:
    explicit WorkspaceHashIndex(std::filesystem::path index_path);

    [[nodiscard]] static WorkspaceHashIndex for_local_cache(
        const std::filesystem::path& local_root);

    [[nodiscard]] std::optional<std::string> lookup(const std::filesystem::path& file) const;
    [[nodiscard]] std::optional<std::string> hash_file(const std::filesystem::path& file,
                                                       std::string& error);
    [[nodiscard]] std::optional<std::string> hash_file(const std::filesystem::path& file);
    [[nodiscard]] std::string hash_file_or_throw(const std::filesystem::path& file);
    void remember(const std::filesystem::path& file, std::string digest);
    void clear();

    [[nodiscard]] uint64_t hits() const noexcept;
    [[nodiscard]] uint64_t full_reads() const noexcept;
    [[nodiscard]] uint64_t stat_count() const noexcept;
    [[nodiscard]] bool load(std::string& error);
    [[nodiscard]] bool save(std::string& error) const;
    [[nodiscard]] const std::filesystem::path& index_path() const noexcept { return index_path_; }

private:
    struct Entry {
        FileStatKey key;
        std::string digest;
        std::string path;
    };

    std::filesystem::path index_path_;
    mutable std::mutex mutex_;
    std::map<FileStatKey, Entry> entries_;
    mutable uint64_t hits_ = 0;
    mutable uint64_t full_reads_ = 0;
    mutable uint64_t stat_count_ = 0;
    mutable uint64_t revision_ = 0, saved_revision_ = 0;

    [[nodiscard]] std::optional<FileStatKey> stat_file(const std::filesystem::path& file,
                                                       std::string& error) const;
};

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
    [[nodiscard]] bool degraded() const noexcept { return degraded_; }
    void unlock();

private:
#ifdef _WIN32
    void* handle_ = nullptr;
#else
    int fd_ = -1;
#endif
    std::filesystem::path path_;
    bool locked_ = false;
    bool degraded_ = false;
};

struct CacheDirSizes {
    uint64_t bytes = 0;
    uint64_t files = 0;
};

struct CacheInfo {
    std::filesystem::path global_root;
    std::filesystem::path local_root;
    uint64_t total_bytes = 0;
    uint64_t local_bytes = 0;
    uint64_t cas_bytes = 0;
    uint64_t ac_bytes = 0;
    uint64_t package_bytes = 0;
    uint64_t runtime_bytes = 0;
    uint64_t lock_bytes = 0;
    uint64_t cas_count = 0;
    uint64_t ac_count = 0;
    uint64_t package_count = 0;
};

[[nodiscard]] CacheInfo inspect_global_cache(
    const std::filesystem::path& global_root,
    const std::filesystem::path& local_root = {});

// Stat-only hot-path validation of a cached action result. When `full_integrity`
// is set every blob is read and re-hashed instead of trusting `stat` metadata.
[[nodiscard]] bool verify_cas(const std::filesystem::path& global_root,
                              const CachedActionResult& result, bool full_integrity,
                              std::string& error);
[[nodiscard]] bool verify_cas(const std::filesystem::path& global_root,
                              const CachedActionResult& result, std::string& error);

struct CacheIntegrityReport {
    uint64_t checked = 0;
    uint64_t corrupted = 0;
    std::vector<std::string> corrupt_digests;
};

[[nodiscard]] CacheIntegrityReport verify_integrity(
    const std::filesystem::path& global_root);
[[nodiscard]] bool verify_integrity(const std::filesystem::path& global_root,
                                    const CachedActionResult& result, std::string& error);

// Thin local step_dag snapshot used by the build host to skip graph evaluation.
[[nodiscard]] bool save_step_dag_snapshot(const std::filesystem::path& local_root,
                                          std::string_view bytes, std::string& error);
[[nodiscard]] bool load_step_dag_snapshot(const std::filesystem::path& local_root,
                                          std::string& bytes, std::string& error);

[[nodiscard]] std::optional<uint64_t> parse_human_size(std::string_view text);
[[nodiscard]] std::optional<uint64_t> parse_human_duration_seconds(std::string_view text);

// `keelc cache info|gc|verify|clean`. Returns a process exit code.
[[nodiscard]] int run_cache_cli(int argc, char** argv);

}  // namespace keel::build
