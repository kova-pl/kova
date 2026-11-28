#include "keel/build/global_cache.hpp"
#include "keel/build/registry.hpp"
#include "keel/shim/host_shim.h"

#include <cstdlib>
#include <fstream>
#include <sstream>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#elif defined(__linux__)
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/vfs.h>
#include <unistd.h>
#else
#include <sys/mount.h>
#include <unistd.h>
#endif

namespace keel::build {
namespace fs = std::filesystem;
namespace {

thread_local std::optional<fs::path> cli_hot_cache;
thread_local std::optional<CacheZones> active_zones;
thread_local uint64_t active_profile_generation;
thread_local CacheIoStats io_stats;

std::string environment(const char* key) {
    const char* value = std::getenv(key);
    return value ? value : "";
}

enum class Medium { Local, Network, Overlay, Rotational };

Medium medium_at(fs::path path) {
    std::error_code error;
    while (!path.empty() && !fs::exists(path, error) && path != path.parent_path())
        path = path.parent_path();
#ifdef _WIN32
    if (GetDriveTypeW(path.root_path().c_str()) == DRIVE_REMOTE) return Medium::Network;
#elif defined(__linux__)
    struct statfs volume{};
    if (::statfs(path.c_str(), &volume) != 0) return Medium::Local;
    switch (static_cast<unsigned long>(volume.f_type)) {
        case 0x6969:     // NFS
        case 0x517b:     // SMB
        case 0xff534d42: // CIFS
        case 0xfe534d42: // SMB2
        case 0x65735546: // FUSE
            return Medium::Network;
        case 0x794c7630: return Medium::Overlay;
        case 0x01021994: return Medium::Local; // tmpfs
    }
    struct stat info{};
    if (::stat(path.c_str(), &info) == 0) {
        const auto device = "/sys/dev/block/" + std::to_string(major(info.st_dev)) + ":" +
                            std::to_string(minor(info.st_dev));
        auto sys = fs::canonical(device, error);
        while (!sys.empty() && sys != sys.root_path()) {
            int rotational = 0;
            if (std::ifstream(sys / "queue/rotational") >> rotational)
                return rotational ? Medium::Rotational : Medium::Local;
            sys = sys.parent_path();
        }
    }
#else
    struct statfs volume{};
    if (::statfs(path.c_str(), &volume) != 0) return Medium::Local;
    const std::string_view name(volume.f_fstypename);
    if (name == "nfs" || name == "smbfs" || name == "webdav" || name.contains("fuse"))
        return Medium::Network;
#endif
    return Medium::Local;
}

fs::path machine_scratch() {
#ifdef _WIN32
    return fs::temp_directory_path() / "keel";
#else
    return fs::path("/var/tmp") / ("keel-" + std::to_string(::getuid()));
#endif
}

std::map<std::string, std::string> load_zones_config(const fs::path& workspace) {
    std::ifstream input(workspace / "zones.keel");
    std::map<std::string, std::string> config;
    for (std::string row; std::getline(input, row);) {
        const auto first = row.find_first_not_of(" \t\r");
        if (first == std::string::npos || row[first] == '#') continue;
        const auto equal = row.find('=', first);
        if (equal == std::string::npos) throw std::runtime_error("expected key = value in zones.keel");
        if (equal == first) throw std::runtime_error("missing key in zones.keel");
        const auto key_end = row.find_last_not_of(" \t", equal - 1);
        const auto start = row.find_first_not_of(" \t\r", equal + 1);
        if (start == std::string::npos) continue;
        auto value = row.substr(start, row.find_last_not_of(" \t\r") - start + 1);
        if (value.starts_with('"') && value.ends_with('"') && value.size() >= 2)
            value = value.substr(1, value.size() - 2);
        config[row.substr(first, key_end - first + 1)] = std::move(value);
    }
    return config;
}

std::string quote(std::string_view value) {
    std::string result = "\"";
    constexpr char hex[] = "0123456789abcdef";
    for (const unsigned char c : value) {
        if (c == '"' || c == '\\') result += '\\';
        if (c < 32) {
            result += "\\u00";
            result += hex[c >> 4];
            result += hex[c & 15];
        } else result += static_cast<char>(c);
    }
    return result + '"';
}

} // namespace

std::optional<IoProfile> parse_io_profile(std::string_view value) {
    if (value == "auto") return IoProfile::Auto;
    if (value == "local-nvme") return IoProfile::LocalNvme;
    if (value == "network-low-io") return IoProfile::NetworkLowIo;
    if (value == "overlay-sandbox") return IoProfile::OverlaySandbox;
    if (value == "hdd") return IoProfile::HddSequential;
    return std::nullopt;
}

std::string_view io_profile_name(IoProfile profile) {
    switch (profile) {
        case IoProfile::Auto: return "auto";
        case IoProfile::LocalNvme: return "local-nvme";
        case IoProfile::NetworkLowIo: return "network-low-io";
        case IoProfile::OverlaySandbox: return "overlay-sandbox";
        case IoProfile::HddSequential: return "hdd";
    }
    return "auto";
}

std::string_view storage_format_name(ZoneStorageFormat format) {
    switch (format) {
        case ZoneStorageFormat::LooseMmap: return "loose_mmap";
        case ZoneStorageFormat::ImmutablePack: return "immutable_pack";
        case ZoneStorageFormat::StreamBundle: return "stream_bundle";
        case ZoneStorageFormat::VirtualRoTree: return "virtual_ro_tree";
    }
    return {};
}

CacheZones resolve_cache_zones(const fs::path& workspace, std::optional<IoProfile> profile,
                               std::optional<fs::path> global, std::optional<fs::path> local) {
    CacheZones zones;
    std::error_code error;
    zones.workspace = fs::weakly_canonical(fs::absolute(workspace), error);
    if (error) zones.workspace = fs::absolute(workspace).lexically_normal();
    zones.workspace_id = blake3_hex(zones.workspace.generic_string());
    auto config = load_zones_config(zones.workspace);
    const auto setting = [&](const char* env, const char* key) {
        auto value = environment(env);
        return value.empty() ? config[key] : value;
    };
    const auto path_setting = [&](const char* env, const char* key, fs::path fallback = {}) {
        const auto value = environment(env);
        if (!value.empty()) return fs::absolute(value).lexically_normal();
        if (!config[key].empty()) return (zones.workspace / config[key]).lexically_normal();
        return fallback;
    };
    const auto requested = setting("KEEL_IO_PROFILE", "io_profile");
    if (!profile) profile = parse_io_profile(keel_host_cli_io_profile(nullptr));
    if (!profile && !requested.empty()) {
        profile = parse_io_profile(requested);
        if (!profile) throw std::runtime_error("invalid cache I/O profile: " + requested);
    }
    zones.profile = profile.value_or(IoProfile::Auto);
    if (zones.profile == IoProfile::Auto) {
        switch (medium_at(zones.workspace)) {
            case Medium::Network: zones.profile = IoProfile::NetworkLowIo; break;
            case Medium::Overlay: zones.profile = IoProfile::OverlaySandbox; break;
            case Medium::Rotational: zones.profile = IoProfile::HddSequential; break;
            case Medium::Local: zones.profile = IoProfile::LocalNvme; break;
        }
    }
    zones.scratch = path_setting("KEEL_SCRATCH_DIR", "scratch", machine_scratch() / "scratch");
    auto local_base = path_setting("KEEL_LOCAL_CACHE_DIR", "local_cache", zones.scratch);
    zones.local_cache = local ? local->lexically_normal() : local_base / "workspaces" / zones.workspace_id;
    auto hot = resolve_global_cache_root();
    const auto legacy = environment("KEEL_CACHE_DIR");
    if (!legacy.empty()) hot = fs::absolute(legacy);
    else if (environment("KEEL_GLOBAL_CACHE_DIR").empty() && medium_at(fs::absolute(hot)) == Medium::Network)
        hot = machine_scratch() / "hot";
    if (!global) global = cli_hot_cache;
    zones.hot_exec = global ? fs::absolute(*global).lexically_normal() : path_setting("KEEL_HOT_CACHE_DIR", "hot_exec", hot);
    zones.overlay_upperdir = path_setting("KEEL_OVERLAY_UPPERDIR", "overlay_upperdir");
    zones.cold_shared = path_setting("KEEL_SHARED_ARCHIVE_DIR", "cold_shared");
    const bool bases_from_environment = !environment("KEEL_BASE_CACHE_DIRS").empty();
    std::istringstream bases(setting("KEEL_BASE_CACHE_DIRS", "read_only_base_dirs"));
#ifdef _WIN32
    constexpr char separator = ';';
#else
    constexpr char separator = ':';
#endif
    for (std::string base; std::getline(bases, base, separator);) {
        if (base.empty()) continue;
        zones.read_only_base_dirs.push_back((bases_from_environment ? fs::absolute(base) :
            zones.workspace / base).lexically_normal());
    }
    return zones;
}

void set_cli_io_profile(IoProfile profile) {
    keel_host_set_io_profile(io_profile_name(profile).data());
}

void set_cli_hot_cache(const fs::path& path) {
    cli_hot_cache = path.empty() ? std::optional<fs::path>{} : fs::absolute(path).lexically_normal();
    active_zones.reset();
}

void set_cache_workspace(const fs::path& workspace) {
    active_zones = resolve_cache_zones(workspace);
    keel_host_cli_io_profile(&active_profile_generation);
}

CacheZones current_cache_zones() {
    uint64_t generation = 0;
    keel_host_cli_io_profile(&generation);
    return active_zones && active_profile_generation == generation
        ? *active_zones : resolve_cache_zones(fs::current_path());
}

CacheIoStats& cache_io_stats() {
    return io_stats;
}

fs::path create_cache_scratch_directory(const fs::path& root, std::string_view prefix) {
    ensure_cache_directory(root);
    for (int attempt = 0; attempt < 8; ++attempt) {
        auto path = root / (std::string(prefix) + cache_random_suffix());
        if (fs::create_directory(path)) return path;
    }
    throw std::runtime_error("cannot allocate scratch under " + root.string());
}

fs::path cache_lock_path(const fs::path& fallback, const fs::path& scratch) {
    const auto& tail = fallback.filename();
    return scratch / "locks" / fallback.parent_path().filename() / tail;
}

std::string cache_zones_json(const CacheZones& zones, const CacheIoStats& stats) {
    std::ostringstream out;
    auto zone = [&](std::string_view name, const fs::path& path, ZoneStorageFormat format) {
        out << quote(name) << ":{\"path\":" << quote(path.generic_string())
            << ",\"storage\":" << quote(storage_format_name(format)) << '}';
    };
    out << "{\"io_profile\":" << quote(io_profile_name(zones.profile)) << ",\"zones\":{";
    zone("workspace", zones.workspace, ZoneStorageFormat::VirtualRoTree);
    out << ',';
    zone("scratch", zones.scratch, ZoneStorageFormat::LooseMmap);
    out << ',';
    zone("hot_exec", zones.hot_exec, ZoneStorageFormat::LooseMmap);
    out << ',';
    zone("cold_shared", zones.cold_shared, ZoneStorageFormat::StreamBundle);
    out << "},\"read_only_base_dirs\":[";
    bool comma = false;
    for (const auto& base : zones.read_only_base_dirs) {
        if (comma) out << ',';
        comma = true;
        out << "{\"path\":" << quote(base.generic_string()) << ",\"storage\":\"immutable_pack\"}";
    }
    out << "],\"source_files_read\":" << stats.source_files_read << ",\"stat_count\":" << stats.stat_count
        << ",\"cross_zone_sequential_bytes\":" << stats.sequential_bytes << '}';
    return out.str();
}

bool WorkspaceDirectoryIndex::may_contain(const fs::path& path) {
    const auto parent = path.parent_path();
    const auto [position, inserted] = directories_.try_emplace(parent);
    auto& listing = position->second;
    if (inserted) {
        const auto dir = parent.empty() ? fs::path(".") : parent;
        std::error_code error;
        fs::directory_iterator it(dir, error), end;
        const bool missing = error == std::errc::no_such_file_or_directory ||
                             error == std::errc::not_a_directory;
        for (; !error && it != end; it.increment(error))
            listing.names.insert(it->path().filename());
        listing.complete = !error || missing;
        listing.exact = missing;
#if defined(_PC_CASE_SENSITIVE) && !defined(_WIN32)
        if (!error) listing.exact = ::pathconf(dir.c_str(), _PC_CASE_SENSITIVE) == 1;
#endif
    }
    if (!listing.complete || listing.names.contains(path.filename())) return true;
    if (listing.exact) return false;
    ++cache_io_stats().stat_count;
    std::error_code error;
    return fs::symlink_status(path, error).type() != fs::file_type::not_found &&
           error != std::errc::no_such_file_or_directory && error != std::errc::not_a_directory;
}

} // namespace keel::build
