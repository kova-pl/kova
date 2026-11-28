#pragma once

#include "keel/build/global_cache.hpp"

#include <memory>

namespace keel::build {

// Read-only mappings own the backing bytes for all returned views.
class MappedCacheFile {
public:
    explicit MappedCacheFile(const std::filesystem::path& path);
    ~MappedCacheFile();
    MappedCacheFile(const MappedCacheFile&) = delete;
    MappedCacheFile& operator=(const MappedCacheFile&) = delete;

    [[nodiscard]] std::string_view bytes() const noexcept { return bytes_; }

private:
    std::string_view bytes_;
};

class CachePack {
public:
    explicit CachePack(const std::filesystem::path& path);
    [[nodiscard]] std::optional<std::string_view> find(std::string_view path,
                                                       std::string_view expected_digest = {}) const;
    [[nodiscard]] std::string_view object_archive() const noexcept;

private:
    struct Entry {
        size_t offset, size;
        std::string_view digest;
    };

    MappedCacheFile mapping_;
    std::map<std::string_view, Entry> entries_;
    size_t archive_size_ = 0;
};

void seal_cache_pack(const CacheZones& zones, const std::filesystem::path& output);

// The returned view is valid until the next lookup on this thread using a
// different set of bases. Accept individual packs or directories of packs.
[[nodiscard]] std::optional<std::string_view> find_base_cache_entry(
    std::string_view entry, const std::vector<std::filesystem::path>& bases);
[[nodiscard]] std::optional<std::string_view> find_base_cache_entry(std::string_view entry);

struct BaseCgu {
    std::string_view object;
    std::optional<std::string_view> dwo;
    std::vector<std::string> digests;
};

// The index and all validated artifacts come from the same pack. The views
// have the same lifetime as find_base_cache_entry's result.
[[nodiscard]] std::optional<BaseCgu> find_base_cgu(
    const std::filesystem::path& relative_object, bool split_dwarf,
    const std::vector<std::filesystem::path>& bases);

// Enumerate the shareable files below the hot cache, using normalized names.
[[nodiscard]] std::map<std::string, std::filesystem::path> shareable_cache_files(
    const std::filesystem::path& hot);
[[nodiscard]] bool is_shareable_cache_path(std::string_view relative);

struct CacheRef {
    std::string workspace, branch, client;
};

[[nodiscard]] std::string push_cache_bundle(const CacheZones& zones, const CacheRef& ref);
[[nodiscard]] uint64_t pull_cache_bundle(const CacheZones& zones, const CacheRef& ref);
[[nodiscard]] uint64_t gc_cache_bundles(const std::filesystem::path& archive,
                                        uint64_t min_age_seconds);

} // namespace keel::build
