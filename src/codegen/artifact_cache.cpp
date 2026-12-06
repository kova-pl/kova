#include "keel/build/global_cache.hpp"
#include "keel/build/obs_manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <atomic>
#include <charconv>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <utility>

#include <llvm/Support/BLAKE3.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <process.h>
#include <windows.h>
#else
#include <cerrno>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace keel::build {
namespace {
namespace fs = std::filesystem;

constexpr size_t kActionRecordLimit = 1024 * 1024;
constexpr size_t kCasBlobLimit = 256 * 1024 * 1024;
std::atomic<uint64_t> g_temp_counter{0};

bool valid_digest(std::string_view key) {
    return key.size() == 64 && key.find_first_not_of("0123456789abcdef") == std::string_view::npos;
}

bool valid_relative_path(std::string_view text, bool allow_parent = false, bool allow_glob = false) {
    if (text.empty() || text.front() == '/' || text.back() == '/' ||
        text.find_first_of("\\:") != std::string_view::npos) return false;
    if (std::ranges::any_of(text, [](unsigned char c) { return c < 32 || c == 127; })) return false;
    for (const auto& part : std::filesystem::path(text)) {
        const auto component = part.generic_string();
        if ((!allow_parent && part == "..") ||
            (component.find('*') != std::string::npos && (!allow_glob || component != "*"))) return false;
    }
    return true;
}

bool valid_wasm_package_path(std::string_view text) {
    // URL resolution strips leading spaces before recognizing a network-path reference.
    return valid_relative_path(text) && text.front() != ' ';
}

std::string shard_slot(std::string_view key) {
    if (key.size() < 2) return "00";
    return std::string(key.substr(0, 2));
}

const char* env_value(const char* name) {
    const auto* value = std::getenv(name);
    return value && *value ? value : nullptr;
}

bool load_cache_file(const fs::path& path, size_t limit, std::string& out) {
    std::error_code error;
    if (!fs::is_regular_file(fs::symlink_status(path, error)) || error) return false;
    const auto size = fs::file_size(path, error);
    if (error || size > limit) return false;
    std::ifstream input(path, std::ios::binary);
    if (!input) return false;
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!input.read(bytes.data(), static_cast<std::streamsize>(bytes.size())) ||
        input.peek() != std::ifstream::traits_type::eof() || input.bad()) return false;
    out = std::move(bytes);
    return true;
}

bool read_cas(const GlobalCacheLayout& layout, std::string_view digest, std::string& out) {
    if (!valid_digest(digest)) return false;
    std::string bytes;
    if (!load_cache_file(layout.cas_path(digest), kCasBlobLimit, bytes) || blake3_hex(bytes) != digest) {
        return false;
    }
    out = std::move(bytes);
    return true;
}

void set_read_only(const fs::path& path) {
#ifdef _WIN32
    const auto attributes = GetFileAttributesW(path.c_str());
    if (attributes == INVALID_FILE_ATTRIBUTES ||
        !SetFileAttributesW(path.c_str(), attributes | FILE_ATTRIBUTE_READONLY)) {
        throw std::runtime_error("cannot seal cache file " + path.string());
    }
#else
    if (::chmod(path.c_str(), 0444) != 0) {
        throw std::runtime_error("cannot seal cache file " + path.string());
    }
#endif
}

void make_writable(const fs::path& path) noexcept {
    std::error_code ignored;
#ifdef _WIN32
    const auto attributes = GetFileAttributesW(path.c_str());
    if (attributes != INVALID_FILE_ATTRIBUTES) {
        (void)SetFileAttributesW(path.c_str(), attributes & ~static_cast<DWORD>(FILE_ATTRIBUTE_READONLY));
    }
#else
    (void)::chmod(path.c_str(), 0644);
#endif
    (void)ignored;
}

uint64_t process_id() {
#ifdef _WIN32
    return static_cast<uint64_t>(_getpid());
#else
    return static_cast<uint64_t>(::getpid());
#endif
}

// Write to a unique same-directory temp file, seal it read-only, then atomically
// rename it into place. Any failure removes the temp file.
void publish_cache_file(const fs::path& path, std::string_view bytes) {
    std::error_code error;
    fs::create_directories(path.parent_path(), error);
    if (error) throw std::runtime_error("cannot create cache directory " + path.parent_path().string());

    const auto temp = path.parent_path() /
        (path.filename().string() + "." + std::to_string(process_id()) + "." +
         std::to_string(g_temp_counter.fetch_add(1)) + ".tmp");
    try {
        {
            std::ofstream output(temp, std::ios::binary | std::ios::trunc);
            output.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
            output.flush();
            if (!output) throw std::runtime_error("cannot write " + temp.string());
        }
        set_read_only(temp);
        fs::rename(temp, path, error);
        if (error) {
            std::error_code ignored;
            make_writable(path);
            fs::remove(path, ignored);
            error.clear();
            fs::rename(temp, path, error);
            if (error) throw std::runtime_error("cannot publish " + path.string());
        }
    } catch (...) {
        std::error_code ignored;
        fs::remove(temp, ignored);
        throw;
    }
}

bool write_atomic_file(const fs::path& path, std::string_view bytes) {
    std::error_code error;
    fs::create_directories(path.parent_path(), error);
    if (error) return false;
    const auto temp = path.parent_path() /
        (path.filename().string() + "." + std::to_string(process_id()) + "." +
         std::to_string(g_temp_counter.fetch_add(1)) + ".tmp");
    {
        std::ofstream output(temp, std::ios::binary | std::ios::trunc);
        output.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
        output.flush();
        if (!output) {
            std::error_code ignored;
            fs::remove(temp, ignored);
            return false;
        }
    }
    fs::rename(temp, path, error);
    if (error) {
        std::error_code ignored;
        fs::remove(temp, ignored);
        return false;
    }
    return true;
}

}  // namespace

GlobalCacheLayout::GlobalCacheLayout(std::filesystem::path root)
    : root_(std::move(root).lexically_normal()) {}

std::filesystem::path GlobalCacheLayout::cas_path(std::string_view digest) const {
    return root_ / "cas" / shard_slot(digest) / std::string(digest);
}

std::filesystem::path GlobalCacheLayout::cgu_object_path(std::string_view key) const {
    return root_ / "cas" / shard_slot(key) / ("cgu-" + std::string(key) + ".o");
}

std::filesystem::path GlobalCacheLayout::kir_manifest_path(std::string_view key) const {
    return root_ / "cas" / shard_slot(key) / ("kir-" + std::string(key) + ".cgu");
}

std::vector<std::string> read_cgu_cache_index(const std::filesystem::path& path) {
    constexpr size_t row_size = 65;  // 64 hex digits and a newline
    std::string bytes;
    if (!load_cache_file(path, kActionRecordLimit, bytes) ||
        bytes.size() < 2 * row_size || bytes.size() % row_size != 0 ||
        bytes[64] != '\n' ||
        bytes.compare(0, 64, blake3_hex(path.filename().string() + bytes.substr(row_size))) != 0) {
        return {};
    }
    std::vector<std::string> digests;
    for (size_t offset = row_size; offset < bytes.size(); offset += row_size) {
        const auto digest = std::string_view(bytes).substr(offset, 64);
        if (!valid_digest(digest) || bytes[offset + 64] != '\n') return {};
        digests.emplace_back(digest);
    }
    return digests;
}

void write_cgu_cache_index(const std::filesystem::path& path, std::span<const std::string> digests) {
    if (digests.empty() || digests.size() >= kActionRecordLimit / 65) return;
    std::string rows;
    for (const auto& digest : digests) {
        if (!valid_digest(digest)) return;
        rows += digest;
        rows.push_back('\n');
    }
    // An unwritable index is a cache miss on the next build.
    (void)write_atomic_file(path, blake3_hex(path.filename().string() + rows) + "\n" + rows);
}

std::filesystem::path GlobalCacheLayout::action_path(std::string_view key) const {
    return root_ / "ac" / shard_slot(key) / std::string(key);
}

std::filesystem::path GlobalCacheLayout::lock_path(std::string_view key) const {
    return root_ / "locks" / shard_slot(key) / (std::string(key) + ".lock");
}

std::filesystem::path resolve_global_cache_root(std::optional<std::filesystem::path> override) {
    if (override) return override->lexically_normal();
    if (const auto* env = env_value("KEEL_GLOBAL_CACHE_DIR")) return fs::path(env).lexically_normal();
#ifdef _WIN32
    if (const auto* local = env_value("LOCALAPPDATA")) {
        return (fs::path(local) / "keel" / "cache").lexically_normal();
    }
#else
#if defined(__linux__)
    if (const auto* xdg = env_value("XDG_CACHE_HOME")) return (fs::path(xdg) / "keel").lexically_normal();
#endif
    if (const auto* home = env_value("HOME")) return (fs::path(home) / ".cache" / "keel").lexically_normal();
#endif
    return (fs::temp_directory_path() / "keel-cache").lexically_normal();
}

std::filesystem::path resolve_local_cache_root(const std::filesystem::path& project,
                                               std::optional<std::filesystem::path> override) {
    if (override) return override->lexically_normal();
    if (const auto* env = env_value("KEEL_LOCAL_CACHE_DIR")) return fs::path(env).lexically_normal();
    return (project / ".keel-cache").lexically_normal();
}

std::string normalize_cache_path(std::string_view path) {
    if (path.empty()) return {};
    auto normalized = fs::path(std::string(path)).lexically_normal().generic_string();
    while (normalized.size() > 1 && normalized.ends_with('/')) normalized.pop_back();
    return normalized;
}

namespace {

std::string strip_slashes(std::string value) {
    while (value.size() > 1 && value.ends_with('/')) value.pop_back();
    if (!value.empty() && value.front() != '/') value.insert(value.begin(), '/');
    return value;
}

}  // namespace

void PathVirtualizer::add_mapping(std::string real_prefix, std::string virtual_prefix) {
    auto normalized_real = normalize_cache_path(real_prefix);
    auto normalized_virtual = strip_slashes(normalize_cache_path(virtual_prefix));
    if (normalized_real.empty() || normalized_virtual.empty()) return;
    std::erase_if(mappings_, [&](const PathMapping& mapping) {
        return mapping.real_prefix == normalized_real || mapping.virtual_prefix == normalized_virtual;
    });
    mappings_.push_back({std::move(normalized_real), std::move(normalized_virtual)});
    std::ranges::sort(mappings_, [](const PathMapping& a, const PathMapping& b) {
        return a.real_prefix.size() > b.real_prefix.size();
    });
}

std::string PathVirtualizer::virtualize(std::string_view path) const {
    const auto normalized = normalize_cache_path(path);
    for (const auto& mapping : mappings_) {
        if (normalized == mapping.real_prefix) return mapping.virtual_prefix;
        if (mapping.real_prefix == "/") {
            if (normalized.starts_with('/') && normalized.size() > 1) {
                return mapping.virtual_prefix + normalized.substr(1);
            }
            continue;
        }
        if (normalized.size() > mapping.real_prefix.size() &&
            normalized.starts_with(mapping.real_prefix) &&
            normalized[mapping.real_prefix.size()] == '/') {
            return mapping.virtual_prefix + normalized.substr(mapping.real_prefix.size());
        }
    }
    return normalized;
}

std::string workspace_virtual_prefix(std::string_view package) {
    return "/keel-ws/" + std::string(package);
}

SingleflightLock::SingleflightLock(std::filesystem::path lock_path)
    : path_(std::move(lock_path)) {
    std::error_code error;
    fs::create_directories(path_.parent_path(), error);
    if (error) throw std::runtime_error("cannot create lock directory " + path_.parent_path().string());
#ifdef _WIN32
    handle_ = CreateFileW(path_.c_str(), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                          nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle_ == INVALID_HANDLE_VALUE) throw std::runtime_error("cannot open lock " + path_.string());
    OVERLAPPED overlapped{};
    if (!LockFileEx(handle_, LOCKFILE_EXCLUSIVE_LOCK, 0, MAXDWORD, MAXDWORD, &overlapped)) {
        CloseHandle(handle_);
        handle_ = nullptr;
        throw std::runtime_error("cannot acquire lock " + path_.string());
    }
#else
    fd_ = ::open(path_.c_str(), O_RDWR | O_CREAT | O_CLOEXEC, 0644);
    if (fd_ < 0) throw std::runtime_error("cannot open lock " + path_.string());
    while (::flock(fd_, LOCK_EX) != 0) {
        if (errno == EINTR) continue;
        const auto saved = errno;
        ::close(fd_);
        fd_ = -1;
        throw std::runtime_error("cannot acquire lock " + path_.string() + ": " + std::strerror(saved));
    }
#endif
    locked_ = true;
}

SingleflightLock::~SingleflightLock() {
    unlock();
}

SingleflightLock::SingleflightLock(SingleflightLock&& other) noexcept
    : path_(std::move(other.path_)) {
#ifdef _WIN32
    handle_ = std::exchange(other.handle_, nullptr);
#else
    fd_ = std::exchange(other.fd_, -1);
#endif
    locked_ = std::exchange(other.locked_, false);
}

SingleflightLock& SingleflightLock::operator=(SingleflightLock&& other) noexcept {
    if (this == &other) return *this;
    unlock();
    path_ = std::move(other.path_);
#ifdef _WIN32
    handle_ = std::exchange(other.handle_, nullptr);
#else
    fd_ = std::exchange(other.fd_, -1);
#endif
    locked_ = std::exchange(other.locked_, false);
    return *this;
}

void SingleflightLock::unlock() {
    if (!locked_) return;
#ifdef _WIN32
    OVERLAPPED overlapped{};
    (void)UnlockFileEx(handle_, 0, MAXDWORD, MAXDWORD, &overlapped);
    if (handle_) CloseHandle(handle_);
    handle_ = nullptr;
#else
    (void)::flock(fd_, LOCK_UN);
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
#endif
    locked_ = false;
}

std::optional<int> parse_opt_flag(std::string_view flag) {
    if (flag.starts_with("--opt=")) flag.remove_prefix(6);
    else if (flag.starts_with("-O")) flag.remove_prefix(2);
    else return std::nullopt;
    if (flag == "0" || flag == "2" || flag == "3") return flag.front() - '0';
    if (flag == "s") return opt_size;
    if (flag == "z") return opt_min_size;
    return std::nullopt;
}

std::optional<uint64_t> parse_cli_uint(std::string_view value) {
    if (value.empty()) return {};
    uint64_t result;
    const auto end = value.data() + value.size();
    const auto parsed = std::from_chars(value.data(), end, result);
    if (parsed.ec != std::errc{} || parsed.ptr != end) return {};
    return result;
}

bool TargetTriple::parse(const std::string& triple, TargetTriple& out) {
    size_t p1 = triple.find('-');
    if (p1 == std::string::npos) return false;
    size_t p2 = triple.find('-', p1 + 1);
    out.arch = triple.substr(0, p1);
    out.os = triple.substr(p1 + 1, p2 == std::string::npos ? p2 : p2 - p1 - 1);
    out.abi = "gnu";
    if (p2 != std::string::npos) {
        if (out.os == "unknown" || out.os == "pc" || out.os == "apple") {
            const auto p3 = triple.find('-', p2 + 1);
            out.os = triple.substr(p2 + 1, p3 == std::string::npos ? p3 : p3 - p2 - 1);
            if (p3 != std::string::npos) out.abi = triple.substr(p3 + 1);
        } else {
            out.abi = triple.substr(p2 + 1);
        }
    }
    return !out.arch.empty() && !out.os.empty();
}

std::string WasmStaticManifest::sri(std::string_view hash) {
    constexpr std::string_view alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    if (hash.size() != 64 || hash.find_first_not_of("0123456789abcdef") != std::string_view::npos)
        throw std::invalid_argument("invalid SHA-256 in WASM static manifest");
    std::string result = "sha256-";
    unsigned accumulator = 0, bits = 0;
    for (const char digit : hash) {
        accumulator = (accumulator << 4) | static_cast<unsigned>(digit <= '9' ? digit - '0' : digit - 'a' + 10);
        bits += 4;
        if (bits < 6) continue;
        bits -= 6;
        result += alphabet[(accumulator >> bits) & 63];
    }
    result += alphabet[(accumulator << (6 - bits)) & 63];
    result += '=';
    return result;
}

std::string WasmStaticManifest::json() const {
    std::string result = "{\"schema\":" + obs_detail::quote(schema) + ",\"target\":" + obs_detail::quote(target) +
        ",\"abi_fingerprint\":" + obs_detail::quote(abi_fingerprint) + ",\"base_url\":" + obs_detail::quote(base_url) +
        ",\"packages\":{";
    bool comma = false;
    for (const auto& [name, package] : packages) {
        if (comma) result += ',';
        comma = true;
        result += obs_detail::quote(name) + ":{\"logical_id\":" + obs_detail::quote(package.logical_id) +
            ",\"semantic_fingerprint\":" + obs_detail::quote(package.semantic_fingerprint) +
            ",\"key\":" + obs_detail::quote(package.key) + ",\"url\":" + obs_detail::quote(package.url) +
            ",\"sha256\":" + obs_detail::quote(package.sha256) + ",\"integrity\":" + obs_detail::quote(package.integrity) +
            ",\"preload\":[";
        for (size_t i = 0; i < package.preload.size(); ++i) {
            if (i) result += ',';
            result += obs_detail::quote(package.preload[i]);
        }
        result += "]}";
    }
    return result + "}}\n";
}

void WasmChunkPlan::apply_static_manifest(const WasmStaticManifest& manifest, std::string_view target,
                                         std::string_view base_url_override) {
    if (manifest.target != target)
        throw std::invalid_argument("WASM static manifest target mismatch");
    if (manifest.abi_fingerprint != target_abi_fingerprint)
        throw std::invalid_argument("WASM static manifest ABI fingerprint mismatch");
    const auto base = base_url_override.empty() ? std::string_view(manifest.base_url) : base_url_override;
    std::vector<std::pair<WasmChunk*, const WasmStaticPackage*>> external;
    for (auto& [name, chunk] : chunks) {
        const auto found = manifest.packages.find(name);
        if (!chunk.is_base() || found == manifest.packages.end()) continue;
        const auto& package = found->second;
        if (chunk.key != package.key || chunk.logical_id != package.logical_id ||
            chunk.package.semantic_fingerprint != package.semantic_fingerprint || chunk.preload != package.preload)
            throw std::invalid_argument("WASM static manifest mismatch for `" + name + "`");
        if (!valid_wasm_package_path(package.url))
            throw std::invalid_argument("invalid WASM static manifest URL for `" + name + "`");
        external.emplace_back(&chunk, &package);
    }
    for (const auto& [chunk, package] : external) {
        chunk->external = true;
        chunk->integrity = package->integrity;
        chunk->url = base.empty() ? package->url :
            std::string(base) + (base.ends_with('/') ? "" : "/") + package->url;
    }
}


std::string blake3_hex(std::string_view bytes) {
    llvm::BLAKE3 hash;
    hash.update(llvm::StringRef(bytes.data(), bytes.size()));
    const auto digest = hash.final();
    constexpr std::string_view hex = "0123456789abcdef";
    std::string text;
    text.reserve(digest.size() * 2);
    for (const auto byte : digest) {
        text.push_back(hex[byte >> 4]);
        text.push_back(hex[byte & 15]);
    }
    return text;
}

std::string package_fingerprint(std::string_view canonical_package) {
    return blake3_hex("keel.package.v1::" + std::string(canonical_package));
}

uint64_t semantic_id_64(std::string_view fingerprint, std::string_view canonical_name) {
    const auto digest = blake3_hex(std::string(fingerprint) + "::" + std::string(canonical_name));
    uint64_t id = 0;
    std::from_chars(digest.data(), digest.data() + 16, id, 16);
    return id;
}

std::string cached_wasm_chunk(const GlobalCacheLayout& layout, const WasmChunk& chunk,
                              const WasmChunkCompiler& compile, bool& hit) {
    if (!valid_digest(chunk.key))
        throw std::runtime_error("invalid WASM chunk key for `" + chunk.package.name + "`");
    const auto action = layout.action_path(chunk.key);
    const auto read = [&]() -> std::optional<std::string> {
        std::string record;
        if (!load_cache_file(action, kActionRecordLimit, record) || record.empty() || record.back() != '\n')
            return {};
        std::istringstream input(record);
        std::string header, metadata, artifact, extra;
        if (!std::getline(input, header) || !std::getline(input, metadata) || !std::getline(input, artifact) ||
            std::getline(input, extra) || artifact.size() < 75 || artifact[64] != '\t')
            return {};
        const std::string_view row(artifact);
        const auto digest = row.substr(0, 64);
        const auto name = row.substr(65);
        if (!valid_digest(digest)) return {};
        std::optional<uint64_t> expected;
        if (header == "keel.action.v1" && metadata == "-" && name == "chunk.wasm") {
            // This format omitted size information.
        } else if (header == "keel.action.v2" && metadata == "-\t-" && name.starts_with("chunk.wasm\t")) {
            expected = parse_cli_uint(name.substr(11));
            if (!expected) return {};
        } else {
            return {};
        }
        std::string bytes;
        if (!read_cas(layout, digest, bytes) || (expected && bytes.size() != *expected)) return {};
        return bytes;
    };
    if (auto bytes = read()) {
        hit = true;
        return std::move(*bytes);
    }
    const SingleflightLock lock(layout.lock_path(chunk.key));
    if (auto bytes = read()) {
        hit = true;
        return std::move(*bytes);
    }
    hit = false;
    std::string bytes, error;
    if (!compile || !compile(chunk, bytes, error))
        throw std::runtime_error(error.empty() ? "cannot compile WASM chunk " + chunk.package.name : error);
    if (!std::string_view(bytes).starts_with(std::string_view{"\0asm\1\0\0\0", 8}))
        throw std::runtime_error("chunk compiler returned invalid WebAssembly for `" + chunk.package.name + "`");
    const auto digest = blake3_hex(bytes);
    if (std::string existing; !read_cas(layout, digest, existing))
        publish_cache_file(layout.cas_path(digest), bytes);
    publish_cache_file(action, "keel.action.v2\n-\t-\n" + digest + "\tchunk.wasm\t" + std::to_string(bytes.size()) + "\n");
    return bytes;
}

WasmStaticManifest WasmStaticManifest::parse(std::string_view text) {
    const auto root = sema::JsonReader(text).read();
    const auto fingerprint = [](std::string_view value) {
        return value.size() >= 16 && value.find_first_not_of("0123456789abcdef") == std::string_view::npos;
    };
    const auto* fields = std::get_if<sema::Json::Object>(&root.value);
    const auto* base_url = std::get_if<std::string>(&root.at("base_url").value);
    const auto* packages = std::get_if<sema::Json::Object>(&root.at("packages").value);
    WasmStaticManifest manifest{root.at("target").text(), root.at("abi_fingerprint").text(), base_url ? *base_url : "", {}};
    if (!fields || fields->size() != 5 || root.at("schema").text() != schema || manifest.target.empty() ||
        !fingerprint(manifest.abi_fingerprint) || !base_url || !packages)
        throw std::invalid_argument("invalid WASM static manifest header");
    for (const auto& [name, row] : *packages) {
        const auto* members = std::get_if<sema::Json::Object>(&row.value);
        const auto* preloads = std::get_if<sema::Json::Array>(&row.at("preload").value);
        WasmStaticPackage package{row.at("logical_id").text(), row.at("semantic_fingerprint").text(),
            row.at("key").text(), row.at("url").text(), row.at("sha256").text(), row.at("integrity").text(), {}};
        if (!is_wasm_base_package(name) || !members || members->size() != 7 || !preloads ||
            !fingerprint(package.semantic_fingerprint) ||
            package.logical_id != "keel:" + name + "@" + package.semantic_fingerprint.substr(0, 16) ||
            !valid_digest(package.key) || !valid_wasm_package_path(package.url) ||
            !valid_digest(package.sha256) || package.integrity != sri(package.sha256))
            throw std::invalid_argument("invalid base package `" + name + "`");
        for (const auto& preload : *preloads) {
            const auto* value = std::get_if<std::string>(&preload.value);
            if (!value) throw std::invalid_argument("invalid WASM static manifest preload");
            package.preload.push_back(*value);
        }
        manifest.packages.emplace(name, std::move(package));
    }
    return manifest;
}

}  // namespace keel::build
