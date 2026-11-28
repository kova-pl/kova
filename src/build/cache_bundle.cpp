#include "keel/build/cache_storage.hpp"
#include "keel/build/registry.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <fstream>
#include <limits>

namespace keel::build {
namespace fs = std::filesystem;
namespace {

constexpr size_t frame_size = 4 * 1024 * 1024;
constexpr std::string_view header = "KSB1\n";
constexpr auto read_only = fs::perms::owner_read | fs::perms::group_read | fs::perms::others_read;

void require(bool ok, std::string_view message) {
    if (!ok) throw std::runtime_error(std::string(message));
}

std::string number(uint64_t value) {
    std::string bytes;
    for (int i = 0; i < 8; ++i) bytes += static_cast<char>((value >> (8 * i)) & 255);
    return bytes;
}

std::string read(std::istream& input, size_t count) {
    std::string bytes(count, '\0');
    if (count && !input.read(bytes.data(), static_cast<std::streamsize>(count)))
        throw std::runtime_error("truncated cache bundle");
    return bytes;
}

uint64_t number(std::istream& input) {
    uint64_t value = 0;
    for (int i = 0; i < 8; ++i) {
        const auto byte = input.get();
        require(byte != std::char_traits<char>::eof(), "truncated cache bundle length");
        value |= static_cast<uint64_t>(byte) << (8 * i);
    }
    return value;
}

// PackBits-style RLE with up to 128 bytes per run or literal. Frames that
// don't shrink are stored verbatim, so arbitrary inputs stay bounded.
std::string compress(std::string_view raw) {
    std::string packed;
    packed.reserve(raw.size());
    size_t pos = 0;
    const auto repeated = [&](size_t at) {
        for (size_t count = 1;; ++count) {
            if (count == 128 || at + count == raw.size() || raw[at] != raw[at + count])
                return count;
        }
    };
    while (pos < raw.size()) {
        const auto run = repeated(pos);
        if (run >= 3) {
            packed += static_cast<char>(128 + run - 1);
            packed += raw[pos];
            pos += run;
        } else {
            const auto first = pos++;
            while (pos < raw.size() && pos - first < 128 && repeated(pos) < 3) ++pos;
            packed += static_cast<char>(pos - first - 1);
            packed += raw.substr(first, pos - first);
        }
    }
    return packed;
}

std::string decompress(std::string_view packed, size_t size) {
    std::string raw;
    raw.reserve(size);
    while (!packed.empty()) {
        const auto control = static_cast<unsigned char>(packed.front());
        packed.remove_prefix(1);
        const size_t count = (control & 127) + 1;
        require(count <= size - raw.size(), "cache bundle frame overflow");
        if (control & 128) {
            require(!packed.empty(), "truncated compressed run");
            raw.append(count, packed.front());
            packed.remove_prefix(1);
        } else {
            require(packed.size() >= count, "truncated compressed literal");
            raw += packed.substr(0, count);
            packed.remove_prefix(count);
        }
    }
    require(raw.size() == size, "incorrect decompressed frame size");
    return raw;
}

bool hex(std::string_view text) {
    return text.find_first_not_of("0123456789abcdef") == std::string_view::npos;
}

bool bundle_name(std::string_view name) {
    return name.size() == 101 && name[64] == '-' && name.ends_with(".kbs") &&
           hex(name.substr(0, 64)) && hex(name.substr(65, 32));
}

bool ref_component(std::string_view value) {
    return !value.empty() && value.size() <= 128 && value.front() != '.' && value.back() != '.' &&
           value.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") ==
               std::string_view::npos;
}

fs::path ref_directory(const CacheZones& zones, const CacheRef& ref) {
    require(!zones.cold_shared.empty(), "set KEEL_SHARED_ARCHIVE_DIR to use the shared archive");
    require(ref_component(ref.workspace) && ref_component(ref.branch) &&
            (ref.client.empty() || ref_component(ref.client)), "invalid cache ref component");
    return zones.cold_shared / "refs" / ref.workspace / ref.branch;
}

std::string read_ref(const fs::path& path) {
    constexpr std::string_view prefix = "{\"bundle\":\"";
    constexpr std::string_view suffix = "\"}\n";
    try {
        const MappedCacheFile file(path);
        const auto contents = file.bytes();
        if (!contents.starts_with(prefix) || !contents.ends_with(suffix)) return {};
        const auto name = contents.substr(prefix.size(), contents.size() - prefix.size() - suffix.size());
        return bundle_name(name) ? std::string(name) : std::string{};
    } catch (const std::exception&) {
        return {};
    }
}

bool cas_blob(std::string_view name) {
    const auto slash = name.rfind('/');
    return name.starts_with("cas/") && name.size() - slash - 1 == 64 && hex(name.substr(slash + 1));
}

void require_safe_parent(const fs::path& hot, const fs::path& relative) {
    auto cursor = hot;
    for (const auto& part : relative.parent_path()) {
        cursor /= part;
        std::error_code error;
        const auto status = fs::symlink_status(cursor, error);
        require(status.type() == fs::file_type::not_found || fs::is_directory(status),
                "cache bundle destination has an unsafe parent");
    }
}

struct RemovePath {
    fs::path path;
    ~RemovePath() {
        std::error_code error;
#ifdef _WIN32
        if (fs::is_directory(path, error)) {
            for (fs::recursive_directory_iterator it(path, error), end; !error && it != end; it.increment(error)) {
                if (it->is_regular_file(error))
                    fs::permissions(it->path(), fs::perms::owner_write, fs::perm_options::add, error);
            }
        }
#endif
        fs::remove_all(path, error);
    }
};

} // namespace

std::string push_cache_bundle(const CacheZones& zones, const CacheRef& ref) {
    const auto refs = ref_directory(zones, ref);
    require(!ref.client.empty(), "cache push requires a client ref");
    const auto entries = shareable_cache_files(zones.hot_exec);
    const auto bundles = zones.cold_shared / "bundles";
    CacheTempFile temp(bundles / "bundle");
    uint64_t transferred = 0;
    const auto write = [&](std::string_view bytes) {
        temp.write(bytes);
        transferred += bytes.size();
    };
    write(header);
    auto checksum = blake3_hex(header);
    for (const auto& [name, path] : entries) {
        const MappedCacheFile file(path);
        const auto bytes = file.bytes();
        const auto mode = static_cast<unsigned>(fs::status(path).permissions() & fs::perms::all) & 0777;
        const auto entry = "E" + number(name.size()) + name + number(bytes.size()) + number(mode);
        write(entry);
        checksum = blake3_hex(checksum + entry);
        for (size_t pos = 0; pos < bytes.size();) {
            const auto raw = bytes.substr(pos, frame_size);
            const auto packed = compress(raw);
            const auto digest = blake3_hex(raw);
            const bool compressed = packed.size() < raw.size();
            const std::string_view payload = compressed ? packed : raw;
            write(number(payload.size()));
            write(compressed ? "R" : "L");
            write(digest);
            write(payload);
            checksum = blake3_hex(checksum + digest);
            pos += raw.size();
        }
    }
    write("Z" + checksum);
    // Unique generations keep old, unreferenced bundles from being revived
    // while GC is scanning. The prefix commits to the deterministic contents.
    const auto name = checksum + "-" + cache_random_suffix() + ".kbs";
    const RemovePath pending{zones.cold_shared / "pending" / name};
    publish_cache_file(pending.path, "", false);
    temp.commit(bundles / name, true);
    sync_cache_directory_chain(bundles);
    publish_cache_file(refs / (ref.client + ".json"), "{\"bundle\":\"" + name + "\"}\n", false);
    sync_cache_directory_chain(refs);
    cache_io_stats().sequential_bytes += transferred;
    return name;
}

uint64_t pull_cache_bundle(const CacheZones& zones, const CacheRef& ref) {
    const auto refs = ref_directory(zones, ref);
    const auto select = [&]() {
        if (!ref.client.empty()) return read_ref(refs / (ref.client + ".json"));
        fs::file_time_type newest = fs::file_time_type::min();
        std::string selected;
        std::error_code error;
        for (fs::directory_iterator it(refs, error), end; !error && it != end; it.increment(error)) {
            if (it->path().extension() != ".json") continue;
            std::error_code stamp_error;
            const auto stamp = it->last_write_time(stamp_error);
            if (stamp_error || stamp < newest) continue;
            auto name = read_ref(it->path());
            if (!name.empty() && (stamp > newest || name > selected)) {
                newest = stamp;
                selected = std::move(name);
            }
        }
        return selected;
    };
    std::ifstream input;
    std::string name;
    // A ref may advance between selecting it and opening its bundle.
    for (int attempt = 0; attempt < 3; ++attempt) {
        name = select();
        if (name.empty()) break;
        input.open(zones.cold_shared / "bundles" / name, std::ios::binary);
        if (input) break;
        input.clear();
    }
    require(input.is_open(), "no readable bundle at the requested cache ref");
    require(read(input, header.size()) == header, "invalid cache bundle header");
    auto checksum = blake3_hex(header);
    const RemovePath staged{create_cache_scratch_directory(zones.hot_exec, ".pull-")};
    std::map<std::string, bool> entries;
    uint64_t transferred = header.size();
    for (;;) {
        const auto tag = input.get();
        if (tag == 'Z') break;
        require(tag == 'E', "invalid cache bundle entry");
        const auto length = number(input);
        require(length > 0 && length <= 4096, "invalid cache bundle path length");
        const auto relative = read(input, static_cast<size_t>(length));
        const auto size = number(input);
        const auto mode = number(input);
        require(is_shareable_cache_path(relative) && mode <= 0777, "unsafe cache bundle entry");
        const auto immutable = cas_blob(relative);
        require(entries.emplace(relative, immutable).second, "duplicate cache bundle entry");
        const auto metadata = "E" + number(length) + relative + number(size) + number(mode);
        checksum = blake3_hex(checksum + metadata);
        transferred += metadata.size();
        const auto path = staged.path / relative;
        CacheTempFile temp(path);
        for (uint64_t remaining = size; remaining;) {
            const auto raw_size = static_cast<size_t>(std::min<uint64_t>(remaining, frame_size));
            const auto stored = number(input);
            const auto codec = input.get();
            const auto digest = read(input, 64);
            require(stored <= raw_size && (codec == 'R' || (codec == 'L' && stored == raw_size)),
                    "invalid compressed cache bundle frame");
            auto payload = read(input, static_cast<size_t>(stored));
            auto raw = codec == 'R' ? decompress(payload, raw_size) : std::move(payload);
            require(blake3_hex(raw) == digest, "cache bundle frame checksum mismatch");
            checksum = blake3_hex(checksum + digest);
            temp.write(raw);
            remaining -= raw_size;
            transferred += 8 + 1 + 64 + stored;
        }
        temp.commit(path, false, immutable ? read_only : static_cast<fs::perms>(mode));
        if (immutable) {
            const MappedCacheFile file(path);
            require(relative.ends_with(blake3_hex(file.bytes())), "bundle CAS digest mismatch");
        }
    }
    require(read(input, 64) == checksum && name.starts_with(checksum) &&
            input.peek() == std::char_traits<char>::eof() && !input.bad(), "invalid cache bundle checksum");
    transferred += 65;
    // Publish blobs before records. Everything in the bundle has passed
    // validation before any hot-cache entry is installed.
    const auto record = [](std::string_view path) {
        return path.starts_with("ac/") || path.starts_with("early/") ||
               path.starts_with("frontend-v1/entries/") || path.ends_with(".digests") ||
               path.ends_with(".cgu");
    };
    for (const bool records : {false, true}) {
        for (const auto& [relative, immutable] : entries) {
            if (record(relative) != records) continue;
            require_safe_parent(zones.hot_exec, relative);
            install_cache_file(staged.path / relative, zones.hot_exec / relative, immutable);
        }
    }
    cache_io_stats().sequential_bytes += transferred;
    return transferred;
}

uint64_t gc_cache_bundles(const fs::path& archive, uint64_t min_age_seconds) {
    const auto now = fs::file_time_type::clock::now();
    const auto age = std::min<uint64_t>(min_age_seconds, 365ull * 24 * 60 * 60);
    const auto cutoff = now - std::chrono::seconds(age);
    std::vector<fs::path> candidates;
    std::error_code error;
    const auto bundles = archive / "bundles";
    for (fs::directory_iterator it(bundles, error), end; !error && it != end; it.increment(error)) {
        const auto name = it->path().filename().string();
        if (!bundle_name(name)) continue;
        std::error_code entry_error;
        if (!fs::is_regular_file(it->symlink_status(entry_error)) || entry_error ||
            it->last_write_time(entry_error) > cutoff || entry_error) continue;
        // Check pins before scanning refs. A successful writer removes its pin
        // only after publishing the ref. Expired pins recover crashed writers.
        const auto pending = archive / "pending" / name;
        const auto pin = fs::last_write_time(pending, entry_error);
        if (!entry_error && pin > now - std::chrono::hours(24 * 7)) continue;
        if (entry_error && entry_error != std::errc::no_such_file_or_directory) continue;
        candidates.push_back(it->path());
    }
    if (error && error != std::errc::no_such_file_or_directory)
        throw fs::filesystem_error("scan cache bundles", bundles, error);
    if (candidates.empty()) return 0;
    std::set<std::string> live;
    const auto refs = archive / "refs";
    error.clear();
    for (fs::recursive_directory_iterator it(refs, error), end; !error && it != end; it.increment(error)) {
        if (it->path().extension() != ".json") continue;
        std::error_code entry_error;
        if (fs::is_regular_file(it->symlink_status(entry_error))) {
            const auto name = read_ref(it->path());
            // An unreadable ref might still be live. Retry the collection
            // after the storage service recovers.
            if (name.empty()) return 0;
            live.insert(name);
        }
    }
    if (error && error != std::errc::no_such_file_or_directory)
        throw fs::filesystem_error("scan cache refs", refs, error);
    uint64_t removed = 0;
    for (const auto& candidate : candidates) {
        const auto name = candidate.filename().string();
        if (live.contains(name)) continue;
        error.clear();
#ifdef _WIN32
        fs::permissions(candidate, fs::perms::owner_write, fs::perm_options::add, error);
        if (error) continue;
#endif
        if (fs::remove(candidate, error)) {
            ++removed;
            fs::remove(archive / "pending" / name, error);
        }
    }
    return removed;
}

} // namespace keel::build
