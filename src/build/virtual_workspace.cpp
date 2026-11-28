#include "keel/build/virtual_workspace.hpp"
#include "keel/build/cache_storage.hpp"
#include "keel/build/registry.hpp"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <sstream>

#ifndef _WIN32
#include <sys/stat.h>
#endif
#ifdef __linux__
#include <sys/xattr.h>
#endif

namespace keel::build {
namespace fs = std::filesystem;
namespace {

constexpr std::string_view manifest_header = "keel.base-tree.v1\n";

std::string read_text(const fs::path& path, size_t limit) {
    std::error_code error;
    if (!fs::is_regular_file(path, error)) return {};
    const auto size = fs::file_size(path, error);
    if (error || size > limit) return {};
    std::ifstream input(path, std::ios::binary);
    std::string result(static_cast<size_t>(size), '\0');
    return input.read(result.data(), static_cast<std::streamsize>(result.size())) ? result : std::string{};
}

std::string trim_line(std::string text) {
    while (!text.empty() && (text.back() == '\n' || text.back() == '\r')) text.pop_back();
    return text;
}

struct GitPaths {
    fs::path root, dir, common;
};

GitPaths find_git(const fs::path& workspace) {
    for (auto root = workspace; !root.empty(); root = root.parent_path()) {
        auto dir = root / ".git";
        std::error_code error;
        if (fs::is_regular_file(dir, error)) {
            const auto file = trim_line(read_text(dir, 16 * 1024));
            if (!file.starts_with("gitdir: ")) return {};
            dir = (root / file.substr(8)).lexically_normal();
        }
        if (fs::is_directory(dir, error)) {
            const auto common = trim_line(read_text(dir / "commondir", 16 * 1024));
            return {root, dir, common.empty() ? dir : (dir / common).lexically_normal()};
        }
        if (root == root.parent_path()) break;
    }
    return {};
}

std::string hex(std::string_view bytes) {
    constexpr char alphabet[] = "0123456789abcdef";
    std::string result;
    result.reserve(bytes.size() * 2);
    for (const unsigned char byte : bytes) {
        result += alphabet[byte >> 4];
        result += alphabet[byte & 15];
    }
    return result;
}

bool lowercase_hex(std::string_view value) {
    return value.find_first_not_of("0123456789abcdef") == std::string_view::npos;
}

struct GitEntry {
    uint32_t ctime_s, ctime_ns, mtime_s, mtime_ns, dev, ino, mode, size;
    std::string oid;
};

bool take_be(std::string_view bytes, size_t position, uint32_t& result) {
    if (position > bytes.size() || 4 > bytes.size() - position) return false;
    result = 0;
    for (unsigned i = 0; i < 4; ++i)
        result = (result << 8) | static_cast<unsigned char>(bytes[position + i]);
    return true;
}

bool safe_git_name(std::string_view name) {
    if (name.empty() || name.front() == '/' || name.back() == '/' ||
        name.find_first_of("\\:") != std::string_view::npos) return false;
    for (const auto& component : fs::path(name))
        if (component == "." || component == "..") return false;
    return true;
}

std::map<std::string, GitEntry> read_git_index(const GitPaths& git, size_t oid_size) {
    if (git.dir.empty()) return {};
    try {
        const MappedCacheFile file(git.dir / "index");
        const auto bytes = file.bytes();
        if (bytes.size() < 12 + oid_size || bytes.size() > 256 * 1024 * 1024 ||
            !bytes.starts_with("DIRC")) return {};
        uint32_t version, count;
        if (!take_be(bytes, 4, version) || !take_be(bytes, 8, count) || version < 2 || version > 4)
            return {};
        const size_t end = bytes.size() - oid_size;
        std::map<std::string, GitEntry> entries;
        std::string previous;
        size_t position = 12;
        for (uint32_t i = 0; i < count; ++i) {
            const auto start = position;
            if (position > end || end - position < 42 + oid_size) return {};
            GitEntry item{};
            if (!take_be(bytes, start, item.ctime_s) || !take_be(bytes, start + 4, item.ctime_ns) ||
                !take_be(bytes, start + 8, item.mtime_s) || !take_be(bytes, start + 12, item.mtime_ns) ||
                !take_be(bytes, start + 16, item.dev) || !take_be(bytes, start + 20, item.ino) ||
                !take_be(bytes, start + 24, item.mode) || !take_be(bytes, start + 36, item.size)) return {};
            const auto flags = static_cast<unsigned char>(bytes[start + 40 + oid_size]);
            item.oid = hex(bytes.substr(start + 40, oid_size));
            position = start + 42 + oid_size;
            // Skip assume-unchanged, non-stage-zero and extended flags
            // (including skip-worktree and intent-to-add).
            if (flags & 0x40) {
                if (version == 2 || end - position < 2) return {};
                position += 2;
            }
            size_t strip = 0;
            if (version == 4) {
                for (;;) {
                    if (position >= end || strip > previous.size()) return {};
                    const auto byte = static_cast<unsigned char>(bytes[position++]);
                    strip = (strip << 7) + (byte & 127);
                    if (!(byte & 128)) break;
                    ++strip;
                }
                if (strip > previous.size()) return {};
            }
            const auto terminator = bytes.find('\0', position);
            if (terminator == std::string_view::npos || terminator >= end) return {};
            std::string name = version == 4 ? previous.substr(0, previous.size() - strip) : "";
            name += bytes.substr(position, terminator - position);
            previous = name;
            position = terminator + 1;
            if (version < 4) position = start + ((position - start + 7) & ~size_t(7));
            if (position > end) return {};
            if (flags & 0xf0 || (item.mode & 0170000) != 0100000 || !safe_git_name(name)) continue;
            if (!entries.emplace(std::move(name), std::move(item)).second) return {};
        }
        while (position < end) {
            if (end - position < 8) return {};
            uint32_t size;
            // Lowercase mandatory extensions include split and sparse indexes.
            if (bytes[position] < 'A' || bytes[position] > 'Z' ||
                !take_be(bytes, position + 4, size) || size > end - position - 8) return {};
            position += 8 + size;
        }
        return entries;
    } catch (const std::exception&) {
        return {};
    }
}

std::string git_config(const GitPaths& git) {
    auto config = read_text(git.common / "config", 1024 * 1024) + "\n" +
                  read_text(git.dir / "config.worktree", 1024 * 1024);
    std::ranges::transform(config, config.begin(), [](unsigned char c) {
        return static_cast<char>(c >= 'A' && c <= 'Z' ? c - 'A' + 'a' : c);
    });
    return config;
}

bool configured_transforms(const GitPaths& git, std::string config) {
    std::error_code error;
    if (fs::exists(git.common / "info/attributes", error)) return true;
    if (std::getenv("GIT_CONFIG_COUNT") || std::getenv("GIT_CONFIG_PARAMETERS") ||
        std::getenv("GIT_ATTR_SOURCE") || std::getenv("GIT_INDEX_FILE")) return true;
    const char* home = std::getenv("HOME");
    fs::path global;
    if (const char* xdg = std::getenv("XDG_CONFIG_HOME"); xdg && *xdg) global = xdg;
    else if (home && *home) global = fs::path(home) / ".config";
    if (!global.empty()) {
        if (fs::exists(global / "git/attributes", error)) return true;
        config += read_text(global / "git/config", 1024 * 1024);
    }
    if (const char* override = std::getenv("GIT_CONFIG_GLOBAL")) config += read_text(override, 1024 * 1024);
    else if (home) config += read_text(fs::path(home) / ".gitconfig", 1024 * 1024);
    if (const char* system = std::getenv("GIT_CONFIG_SYSTEM")) config += read_text(system, 1024 * 1024);
    else config += read_text("/etc/gitconfig", 1024 * 1024);
#if defined(__APPLE__)
    config += read_text("/opt/homebrew/etc/gitconfig", 1024 * 1024);
    config += read_text("/usr/local/etc/gitconfig", 1024 * 1024);
#endif
    std::ranges::transform(config, config.begin(), [](unsigned char c) {
        return static_cast<char>(c >= 'A' && c <= 'Z' ? c - 'A' + 'a' : c);
    });
    return config.contains("autocrlf") || config.contains("attributesfile") ||
           config.contains("[filter") || config.contains("[include");
}

bool git_stat_matches(const fs::path& path, const GitEntry& item) {
#ifdef _WIN32
    // Git for Windows synthesizes some of the index stat fields.
    (void)path;
    (void)item;
    return false;
#else
    struct stat info{};
    if (::lstat(path.c_str(), &info) != 0 || !S_ISREG(info.st_mode) ||
        info.st_size < 0 || static_cast<uint64_t>(info.st_size) > UINT32_MAX) return false;
#ifdef __APPLE__
    const auto mt = info.st_mtimespec, ct = info.st_ctimespec;
#else
    const auto mt = info.st_mtim, ct = info.st_ctim;
#endif
    using namespace std::chrono;
    const auto now = duration_cast<nanoseconds>(system_clock::now().time_since_epoch());
    const auto mtime = seconds(mt.tv_sec) + nanoseconds(mt.tv_nsec);
    const auto ctime = seconds(ct.tv_sec) + nanoseconds(ct.tv_nsec);
    return mtime < now - seconds(3) && ctime < now - seconds(3) &&
        item.mtime_s == static_cast<uint32_t>(mt.tv_sec) &&
        item.mtime_ns == static_cast<uint32_t>(mt.tv_nsec) &&
        item.ctime_s == static_cast<uint32_t>(ct.tv_sec) &&
        item.ctime_ns == static_cast<uint32_t>(ct.tv_nsec) &&
        item.dev == static_cast<uint32_t>(info.st_dev) &&
        item.ino == static_cast<uint32_t>(info.st_ino) &&
        item.size == static_cast<uint32_t>(info.st_size);
#endif
}

class GitSnapshot {
public:
    explicit GitSnapshot(const fs::path& workspace) : paths(find_git(workspace)) {
        if (paths.dir.empty()) return;
        const auto config = git_config(paths);
        if (!configured_transforms(paths, config))
            entries = read_git_index(paths, config.contains("sha256") ? 32 : 20);
    }

    bool has_attributes(const fs::path& file) {
        for (auto dir = file.parent_path(); !dir.empty(); dir = dir.parent_path()) {
            if (directories.may_contain(dir / ".gitattributes")) return true;
            if (dir == paths.root || dir == dir.parent_path()) break;
        }
        return false;
    }

    GitPaths paths;
    std::map<std::string, GitEntry> entries;
    WorkspaceDirectoryIndex directories;
};

#ifdef __linux__
bool opaque_upper_directory(const fs::path& path, const char* attribute) {
    char value = 0;
    return ::lgetxattr(path.c_str(), attribute, &value, 1) == 1 && value == 'y';
}

std::string unescape_mount_path(std::string_view encoded) {
    std::string decoded;
    for (size_t i = 0; i < encoded.size(); ++i) {
        if (encoded[i] == '\\' && encoded.size() - i >= 4 &&
            encoded.substr(i + 1, 3).find_first_not_of("01234567") == std::string_view::npos) {
            const int value = (encoded[i + 1] - '0') * 64 + (encoded[i + 2] - '0') * 8 + (encoded[i + 3] - '0');
            decoded += static_cast<char>(value);
            i += 3;
        } else decoded += encoded[i];
    }
    return decoded;
}

fs::path find_overlay_upper(const fs::path& workspace) {
    std::ifstream table("/proc/self/mountinfo");
    fs::path best, result;
    for (std::string line; std::getline(table, line);) {
        const auto divider = line.find(" - ");
        if (divider == std::string::npos) continue;
        std::istringstream fields(line.substr(0, divider));
        std::string id, parent, device, root, mount;
        if (!(fields >> id >> parent >> device >> root >> mount)) continue;
        const fs::path mountpoint(unescape_mount_path(mount));
        const auto relative = workspace.lexically_relative(mountpoint);
        if (relative.empty() || *relative.begin() == ".." || mount.size() < best.generic_string().size())
            continue;
        best = mountpoint;
        result.clear();
        std::istringstream details(line.substr(divider + 3));
        std::string type, source, options;
        if (!(details >> type >> source >> options) || type != "overlay") continue;
        const auto key = options.find(",upperdir=");
        if (key == std::string::npos) continue;
        const auto start = key + 10;
        const auto end = options.find(',', start);
        result = fs::path(unescape_mount_path(std::string_view(options).substr(start, end - start))) /
                 fs::path(unescape_mount_path(root)).relative_path() / relative;
    }
    return result;
}
#endif

struct OverlayDelta {
    struct Entry {
        uint64_t size;
        fs::file_time_type mtime;
        bool tombstone;
    };
    std::map<fs::path, Entry> entries;
    std::set<fs::path> opaque;

    explicit OverlayDelta(const CacheZones& zones) {
        auto upper = zones.overlay_upperdir;
#ifdef __linux__
        if (upper.empty() && zones.profile == IoProfile::OverlaySandbox)
            upper = find_overlay_upper(zones.workspace);
#endif
        if (upper.empty()) return;
        std::error_code error;
        for (fs::recursive_directory_iterator it(upper, error), end; !error && it != end; it.increment(error)) {
            auto relative = it->path().lexically_relative(upper);
            const auto name = relative.filename().string();
            if (name == ".wh..wh..opq") {
                opaque.insert(relative.parent_path());
                continue;
            }
            bool whiteout = name.starts_with(".wh.") && name != ".wh..wh..opq";
#ifdef __linux__
            struct stat info{};
            if (::lstat(it->path().c_str(), &info) == 0 && S_ISCHR(info.st_mode) && info.st_rdev == 0)
                whiteout = true;
            if (S_ISDIR(info.st_mode) &&
                (opaque_upper_directory(it->path(), "trusted.overlay.opaque") ||
                 opaque_upper_directory(it->path(), "user.overlay.opaque")))
                opaque.insert(relative);
            if (!whiteout && it->is_regular_file(error) &&
                (::lgetxattr(it->path().c_str(), "trusted.overlay.whiteout", nullptr, 0) >= 0 ||
                 ::lgetxattr(it->path().c_str(), "user.overlay.whiteout", nullptr, 0) >= 0))
                whiteout = true;
            error.clear();
#endif
            if (whiteout && name.starts_with(".wh.")) relative = relative.parent_path() / name.substr(4);
            std::error_code size_error, time_error;
            const auto size = whiteout ? 0 : it->file_size(size_error);
            const auto stamp = it->last_write_time(time_error);
            if (whiteout || (!size_error && !time_error))
                entries.insert_or_assign(relative, Entry{size, stamp, whiteout});
        }
    }
};

} // namespace

struct VirtualWorkspaceTree::State {
    explicit State(const CacheZones& zones)
        : workspace(zones.workspace), index(WorkspaceHashIndex::for_local_cache(zones.local_cache)),
          overlay(zones) {
        const auto base = find_base_cache_entry("base-tree.manifest", zones.read_only_base_dirs);
        if (!base || !base->starts_with(manifest_header) || base->size() > 64 * 1024 * 1024) return;
        std::istringstream rows(std::string(base->substr(manifest_header.size())));
        for (std::string oid, digest; rows >> oid >> digest;) {
            if ((oid.size() == 40 || oid.size() == 64) && digest.size() == 64 &&
                lowercase_hex(oid) && lowercase_hex(digest)) hashes.emplace(std::move(oid), std::move(digest));
        }
        if (!hashes.empty()) git = std::make_unique<GitSnapshot>(workspace);
    }

    fs::path workspace;
    WorkspaceHashIndex index;
    OverlayDelta overlay;
    std::unique_ptr<GitSnapshot> git;
    std::map<std::string, std::string> hashes;
    uint64_t base_hits = 0, git_stats = 0;
};

VirtualWorkspaceTree::VirtualWorkspaceTree(const CacheZones& zones) : state_(std::make_unique<State>(zones)) {}
VirtualWorkspaceTree::~VirtualWorkspaceTree() = default;
WorkspaceHashIndex& VirtualWorkspaceTree::index() { return state_->index; }
uint64_t VirtualWorkspaceTree::base_hits() const { return state_->base_hits; }
uint64_t VirtualWorkspaceTree::stat_count() const { return state_->git_stats + state_->index.stat_count(); }

bool VirtualWorkspaceTree::is_tombstoned(const fs::path& file) const {
    auto relative = file.lexically_relative(state_->workspace);
    if (relative.empty() || *relative.begin() == "..") return false;
    const bool in_upper = state_->overlay.entries.contains(relative);
    if (!in_upper && state_->overlay.opaque.contains(fs::path{})) return true;
    while (!relative.empty() && relative != ".") {
        const auto found = state_->overlay.entries.find(relative);
        if (found != state_->overlay.entries.end() && found->second.tombstone) return true;
        if (!in_upper && state_->overlay.opaque.contains(relative)) return true;
        relative = relative.parent_path();
    }
    return false;
}

std::optional<std::string> VirtualWorkspaceTree::hash_file(const fs::path& file, std::string& error) {
    if (is_tombstoned(file)) {
        error = "workspace entry deleted by overlay: " + file.string();
        return std::nullopt;
    }
    const auto relative = file.lexically_relative(state_->workspace);
    if (auto* git = state_->git.get(); git && !state_->overlay.entries.contains(relative)) {
        const auto key = file.lexically_relative(git->paths.root).generic_string();
        const auto entry = git->entries.find(key);
        if (entry != git->entries.end()) {
            const auto hash = state_->hashes.find(entry->second.oid);
            if (hash != state_->hashes.end() && !git->has_attributes(file)) {
                ++state_->git_stats;
                if (git_stat_matches(file, entry->second)) {
                    ++state_->base_hits;
                    error.clear();
                    return hash->second;
                }
            }
        }
    }
    return state_->index.hash_file(file, error);
}

std::string make_base_tree_manifest(const CacheZones& zones) {
    GitSnapshot git(zones.workspace);
    WorkspaceHashIndex index({});
    std::map<std::string, std::string> hashes;
    for (const auto& [relative, item] : git.entries) {
        const auto path = git.paths.root / relative;
        const auto local = path.lexically_relative(zones.workspace);
        if (local.empty() || *local.begin() == ".." ||
            (path.extension() != ".keel" && path.extension() != ".bmeta") ||
            hashes.contains(item.oid) || git.has_attributes(path) || !git_stat_matches(path, item)) continue;
        const auto digest = index.hash_file(path);
        if (digest && git_stat_matches(path, item)) hashes.emplace(item.oid, *digest);
    }
    std::string manifest(manifest_header);
    for (const auto& [oid, digest] : hashes) manifest += oid + " " + digest + "\n";
    return manifest;
}

std::string workspace_git_branch(const fs::path& workspace) {
    const auto paths = find_git(workspace);
    if (paths.dir.empty()) return "main";
    const auto head = trim_line(read_text(paths.dir / "HEAD", 4096));
    constexpr std::string_view prefix = "ref: refs/heads/";
    if (!head.starts_with(prefix)) return "detached";
    const auto branch = head.substr(prefix.size());
    if (!branch.empty() && branch.size() <= 128 && branch.front() != '.' && branch.back() != '.' &&
        branch.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") ==
            std::string::npos) return branch;
    return blake3_hex(branch);
}

} // namespace keel::build
