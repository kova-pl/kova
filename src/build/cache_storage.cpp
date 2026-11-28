#include "keel/build/cache_storage.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/virtual_workspace.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <limits>
#include <system_error>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#else
#include <cerrno>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace keel::build {
namespace fs = std::filesystem;

namespace {

constexpr size_t alignment = 64;
constexpr size_t footer_size = 3 * 8 + 64 + 4;
constexpr std::string_view ar_header = "!<arch>\n";
constexpr std::array<std::string_view, 6> cache_dirs{"cas", "ac", "early", "frontend-v1", "lib", "rt"};

void append_uint(std::string& bytes, uint64_t value) {
    for (unsigned i = 0; i < 8; ++i)
        bytes += static_cast<char>((value >> (i * 8)) & 255);
}

uint64_t take_uint(std::string_view& bytes) {
    if (bytes.size() < 8) throw std::runtime_error("truncated KPK1 integer");
    uint64_t value = 0;
    for (unsigned i = 0; i < 8; ++i)
        value |= static_cast<uint64_t>(static_cast<unsigned char>(bytes[i])) << (i * 8);
    bytes.remove_prefix(8);
    return value;
}

void require(bool ok, std::string_view message) {
    if (!ok) throw std::runtime_error(std::string(message));
}

std::string decimal_field(uint64_t value, size_t width) {
    auto text = std::to_string(value);
    require(text.size() <= width, "ar member exceeds field size");
    text.resize(width, ' ');
    return text;
}

} // namespace

MappedCacheFile::MappedCacheFile(const fs::path& path) {
#ifdef _WIN32
    auto file = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (file == INVALID_HANDLE_VALUE)
        throw fs::filesystem_error("open cache file", path, {static_cast<int>(GetLastError()), std::system_category()});
    LARGE_INTEGER size{};
    const bool sized = GetFileSizeEx(file, &size) && size.QuadPart >= 0 &&
                       static_cast<uint64_t>(size.QuadPart) <= std::numeric_limits<size_t>::max();
    auto mapping = sized && size.QuadPart > 0 ? CreateFileMappingW(file, nullptr, PAGE_READONLY, 0, 0, nullptr) : nullptr;
    CloseHandle(file);
    if (sized && size.QuadPart == 0) return;
    if (!mapping) throw std::runtime_error("cannot map cache file " + path.string());
    const auto view = MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, 0);
    CloseHandle(mapping);
    if (!view) throw std::runtime_error("cannot map cache file " + path.string());
    bytes_ = {static_cast<const char*>(view), static_cast<size_t>(size.QuadPart)};
#else
    const auto fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) throw fs::filesystem_error("open cache file", path, {errno, std::generic_category()});
    struct stat info{};
    const bool sized = ::fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_size >= 0 &&
                       static_cast<uint64_t>(info.st_size) <= std::numeric_limits<size_t>::max();
    const auto size = sized ? static_cast<size_t>(info.st_size) : 0;
    const auto mapped = size ? ::mmap(nullptr, size, PROT_READ, MAP_SHARED, fd, 0) : MAP_FAILED;
    ::close(fd);
    if (sized && size == 0) return;
    if (mapped == MAP_FAILED) throw std::runtime_error("cannot map cache file " + path.string());
    bytes_ = {static_cast<const char*>(mapped), size};
#endif
}

MappedCacheFile::~MappedCacheFile() {
    if (bytes_.empty()) return;
#ifdef _WIN32
    UnmapViewOfFile(bytes_.data());
#else
    ::munmap(const_cast<char*>(bytes_.data()), bytes_.size());
#endif
}

bool is_shareable_cache_path(std::string_view relative) {
    if (relative.empty() || relative.size() > 4096 || relative.back() == '/' ||
        relative.find_first_of("\\:\"|<>?*") != std::string_view::npos ||
        std::ranges::any_of(relative, [](unsigned char c) { return c < 32 || c == 127; })) return false;
    auto slash = relative.find('/');
    if (slash == std::string_view::npos ||
        std::ranges::find(cache_dirs, relative.substr(0, slash)) == cache_dirs.end()) return false;
    while (slash != std::string_view::npos) {
        relative.remove_prefix(slash + 1);
        slash = relative.find('/');
        const auto part = relative.substr(0, slash);
        if (part.empty() || part.back() == '.' || part.back() == ' ' || part.ends_with(".tmp") ||
            part.ends_with(".tmp.o")) return false;
    }
    return true;
}

std::map<std::string, fs::path> shareable_cache_files(const fs::path& hot) {
    std::map<std::string, fs::path> entries;
    for (const auto slot : cache_dirs) {
        std::error_code error;
        const auto root = hot / slot;
        if (!fs::is_directory(fs::symlink_status(root, error))) continue;
        for (const auto& entry : fs::recursive_directory_iterator(root)) {
            if (!fs::is_regular_file(entry.symlink_status())) continue;
            auto name = entry.path().lexically_relative(hot).generic_string();
            if (is_shareable_cache_path(name)) entries.emplace(std::move(name), entry.path());
        }
    }
    return entries;
}

CachePack::CachePack(const fs::path& path) : mapping_(path) {
    const auto file = mapping_.bytes();
    require(file.size() >= alignment + footer_size && file.starts_with("KPK1") &&
            file.ends_with("KEND"), "invalid KPK1 envelope");
    auto footer = file.substr(file.size() - footer_size);
    const auto toc_offset = take_uint(footer);
    const auto toc_size = take_uint(footer);
    const auto archive_size = take_uint(footer);
    const auto footer_offset = file.size() - footer_size;
    require(toc_offset >= alignment && toc_offset <= footer_offset && toc_size == footer_offset - toc_offset &&
            archive_size <= toc_offset - alignment && toc_size <= 128 * 1024 * 1024,
            "invalid KPK1 table bounds");
    archive_size_ = static_cast<size_t>(archive_size);
    auto table = file.substr(static_cast<size_t>(toc_offset), static_cast<size_t>(toc_size));
    require(blake3_hex(table) == footer.substr(0, 64), "invalid KPK1 table checksum");
    while (!table.empty()) {
        const auto name_size = take_uint(table);
        const auto offset = take_uint(table);
        const auto size = take_uint(table);
        require(table.size() >= 64 && name_size <= table.size() - 64 && offset >= alignment &&
                offset % alignment == 0 && offset <= toc_offset && size <= toc_offset - offset,
                "invalid KPK1 entry bounds");
        const auto digest = table.substr(0, 64);
        table.remove_prefix(64);
        const auto name = table.substr(0, static_cast<size_t>(name_size));
        table.remove_prefix(name.size());
        require(name == "base-tree.manifest" || is_shareable_cache_path(name), "invalid KPK1 entry name");
        require(entries_.emplace(name, Entry{static_cast<size_t>(offset), static_cast<size_t>(size),
                                            digest}).second, "duplicate KPK1 entry");
    }
}

std::optional<std::string_view> CachePack::find(std::string_view path,
                                                std::string_view expected_digest) const {
    const auto found = entries_.find(path);
    if (found == entries_.end()) return std::nullopt;
    const auto& entry = found->second;
    if (!expected_digest.empty() && entry.digest != expected_digest) return std::nullopt;
    const auto bytes = mapping_.bytes().substr(entry.offset, entry.size);
    if (blake3_hex(bytes) != entry.digest) return std::nullopt;
    return bytes;
}

std::string_view CachePack::object_archive() const noexcept {
    return mapping_.bytes().substr(alignment, archive_size_);
}

void seal_cache_pack(const CacheZones& zones, const fs::path& output) {
    const auto entries = shareable_cache_files(zones.hot_exec);
    CacheTempFile temp(output);
    std::string header(alignment, '\0');
    header.replace(0, 4, "KPK1");
    size_t offset = 0;
    const auto write = [&](std::string_view bytes) {
        temp.write(bytes);
        offset += bytes.size();
    };
    write(header);
    write(ar_header);
    std::string table;
    const auto emit = [&](std::string_view name, std::string_view bytes) {
        const auto digest = blake3_hex(bytes);
        append_uint(table, name.size());
        append_uint(table, offset);
        append_uint(table, bytes.size());
        table += digest;
        table += name;
        write(bytes);
    };
    for (const auto& [name, file] : entries) {
        if (file.extension() != ".o") continue;
        const MappedCacheFile mapping(file);
        auto member = file.filename().string();
        // A BSD ar long-name field may include trailing NUL padding. Extend
        // it until the object itself starts on a cache-line boundary.
        member.resize(member.size() + (alignment - (offset + 60 + member.size()) % alignment) % alignment, '\0');
        auto marker = "#1/" + std::to_string(member.size());
        marker.resize(16, ' ');
        write(marker + decimal_field(0, 12) + decimal_field(0, 6) + decimal_field(0, 6) +
              "100644  " + decimal_field(member.size() + mapping.bytes().size(), 10) + "`\n");
        write(member);
        emit(name, mapping.bytes());
        if (offset % 2) write("\n");
    }
    const auto archive_size = offset - alignment;
    const auto align = [&] {
        const std::array<char, alignment> zeros{};
        write(std::string_view(zeros.data(), (alignment - offset % alignment) % alignment));
    };
    for (const auto& [name, file] : entries) {
        if (file.extension() == ".o") continue;
        const MappedCacheFile mapping(file);
        align();
        emit(name, mapping.bytes());
    }
    align();
    emit("base-tree.manifest", make_base_tree_manifest(zones));
    const auto toc_offset = offset;
    write(table);
    std::string footer;
    append_uint(footer, toc_offset);
    append_uint(footer, table.size());
    append_uint(footer, archive_size);
    footer += blake3_hex(table);
    footer += "KEND";
    write(footer);
    if (!temp.commit(output, true)) throw std::runtime_error("pack output already exists: " + output.string());
}

namespace {

const std::vector<std::unique_ptr<CachePack>>& base_packs(const std::vector<fs::path>& bases) {
    struct BasePacks {
        std::vector<fs::path> roots;
        std::vector<std::unique_ptr<CachePack>> packs;
    };
    thread_local BasePacks opened;
    if (opened.roots != bases) {
        opened = {bases, {}};
        const auto open = [&](const fs::path& path) {
            try {
                opened.packs.push_back(std::make_unique<CachePack>(path));
            } catch (const std::exception&) {
                // A missing or invalid pack behaves like a cache miss.
            }
        };
        for (const auto& base : bases) {
            std::error_code error;
            const auto status = fs::symlink_status(base, error);
            if (fs::is_regular_file(status)) open(base);
            else if (fs::is_directory(status)) {
                std::vector<fs::path> paths;
                for (fs::directory_iterator it(base, error), end; !error && it != end; it.increment(error)) {
                    std::error_code entry_error;
                    if (it->path().extension() == ".kpk" && fs::is_regular_file(it->symlink_status(entry_error)))
                        paths.push_back(it->path());
                }
                std::ranges::sort(paths);
                for (const auto& path : paths) open(path);
            }
        }
    }
    return opened.packs;
}

} // namespace

std::optional<std::string_view> find_base_cache_entry(
    std::string_view entry, const std::vector<fs::path>& bases) {
    if (bases.empty()) return std::nullopt;
    for (const auto& pack : base_packs(bases)) {
        if (const auto bytes = pack->find(entry)) return bytes;
    }
    return std::nullopt;
}

std::optional<std::string_view> find_base_cache_entry(std::string_view entry) {
    return find_base_cache_entry(entry, current_cache_zones().read_only_base_dirs);
}

std::optional<BaseCgu> find_base_cgu(const fs::path& relative_object, bool split_dwarf,
                                    const std::vector<fs::path>& bases) {
    if (bases.empty()) return std::nullopt;
    const auto object_path = relative_object.generic_string();
    const auto dwo_path = object_path + ".dwo";
    const auto index_path = object_path + ".digests";
    const auto index_name = relative_object.filename().string() + ".digests";
    const size_t count = split_dwarf ? 2 : 1;
    for (const auto& pack : base_packs(bases)) {
        const auto index = pack->find(index_path);
        if (!index) continue;
        auto digests = parse_cgu_cache_index(index_name, *index);
        if (digests.size() != count && digests.size() != 2 * count) continue;
        const auto object = pack->find(object_path, digests[0]);
        if (!object || object->empty()) continue;
        const auto dwo = split_dwarf ? pack->find(dwo_path, digests[1]) : std::nullopt;
        if (split_dwarf && !dwo) continue;
        digests.resize(count);
        return BaseCgu{*object, dwo, std::move(digests)};
    }
    return std::nullopt;
}

} // namespace keel::build
