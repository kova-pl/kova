#include "keel/build/global_cache.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <fstream>
#include <vector>
#include <system_error>
#include <utility>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <bcrypt.h>
#else
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#ifdef __APPLE__
#include <stdio.h>
#endif
#endif

namespace keel::build {
namespace fs = std::filesystem;

std::string cache_random_suffix() {
    std::array<unsigned char, 16> random{};
#ifdef _WIN32
    if (BCryptGenRandom(nullptr, random.data(), static_cast<ULONG>(random.size()),
                        BCRYPT_USE_SYSTEM_PREFERRED_RNG) < 0)
        throw std::runtime_error("cannot generate cache temporary filename");
#else
    std::ifstream entropy("/dev/urandom", std::ios::binary);
    if (!entropy.read(reinterpret_cast<char*>(random.data()), random.size()))
        throw std::runtime_error("cannot generate cache temporary filename");
#endif
    constexpr char hex[] = "0123456789abcdef";
    std::string result;
    for (const auto byte : random) {
        result += hex[byte >> 4];
        result += hex[byte & 15];
    }
    return result;
}

namespace {

[[noreturn]] void file_error(const fs::path& path, const char* operation) {
#ifdef _WIN32
    const std::error_code code(static_cast<int>(GetLastError()), std::system_category());
#else
    const std::error_code code(errno, std::generic_category());
#endif
    throw fs::filesystem_error(operation, path, code);
}

} // namespace

CacheTempFile::CacheTempFile(const fs::path& destination) {
    if (!destination.parent_path().empty()) fs::create_directories(destination.parent_path());
    for (unsigned attempt = 0; attempt < 8; ++attempt) {
        path_ = destination;
        path_ += "." + cache_random_suffix() + ".tmp";
#ifdef _WIN32
        const auto handle = CreateFileW(path_.c_str(), GENERIC_WRITE, FILE_SHARE_READ, nullptr,
                                        CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (handle != INVALID_HANDLE_VALUE) {
            handle_ = handle;
            return;
        }
        if (GetLastError() != ERROR_FILE_EXISTS && GetLastError() != ERROR_ALREADY_EXISTS)
            file_error(path_, "create cache temporary file");
#else
        fd_ = ::open(path_.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (fd_ >= 0) return;
        if (errno != EEXIST) file_error(path_, "create cache temporary file");
#endif
    }
    throw std::runtime_error("cannot reserve unique cache temporary file");
}

CacheTempFile::~CacheTempFile() {
#ifdef _WIN32
    if (handle_) CloseHandle(handle_);
#else
    if (fd_ >= 0) ::close(fd_);
#endif
    std::error_code ignored;
#ifdef _WIN32
    const auto attributes = GetFileAttributesW(path_.c_str());
    if (attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_READONLY))
        SetFileAttributesW(path_.c_str(), attributes & ~FILE_ATTRIBUTE_READONLY);
#endif
    fs::remove(path_, ignored);
}

void CacheTempFile::write(std::string_view bytes) {
    while (!bytes.empty()) {
        const auto chunk = std::min<size_t>(bytes.size(), 4 * 1024 * 1024);
#ifdef _WIN32
        DWORD count = 0;
        if (!WriteFile(handle_, bytes.data(), static_cast<DWORD>(chunk), &count, nullptr) || !count)
            file_error(path_, "write cache temporary file");
#else
        const auto count = ::write(fd_, bytes.data(), chunk);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) file_error(path_, "write cache temporary file");
#endif
        bytes.remove_prefix(static_cast<size_t>(count));
    }
}

bool install_cache_file(const fs::path& staged, const fs::path& destination, bool immutable) {
    if (!destination.parent_path().empty()) fs::create_directories(destination.parent_path());
#ifdef _WIN32
    if (!immutable) {
        // Windows treats the read-only attribute as a restriction on replacement.
        const auto previous = GetFileAttributesW(destination.c_str());
        if (previous != INVALID_FILE_ATTRIBUTES && (previous & FILE_ATTRIBUTE_READONLY))
            SetFileAttributesW(destination.c_str(), previous & ~FILE_ATTRIBUTE_READONLY);
    }
    const DWORD flags = MOVEFILE_WRITE_THROUGH | (immutable ? 0 : MOVEFILE_REPLACE_EXISTING);
    if (MoveFileExW(staged.c_str(), destination.c_str(), flags)) return true;
#else
    if (!immutable) {
        if (::rename(staged.c_str(), destination.c_str()) == 0) return true;
        file_error(destination, "replace cache file");
    }
    if (::link(staged.c_str(), destination.c_str()) == 0) return true;
    // Some network filesystems support exclusive rename but reject hardlinks.
    if (errno != EEXIST) {
#if defined(__APPLE__)
        if (::renamex_np(staged.c_str(), destination.c_str(), RENAME_EXCL) == 0) return true;
#elif defined(__linux__) && defined(SYS_renameat2)
        constexpr unsigned rename_noreplace = 1;
        if (::syscall(SYS_renameat2, AT_FDCWD, staged.c_str(), AT_FDCWD, destination.c_str(),
                      rename_noreplace) == 0) return true;
#endif
    }
#endif
    std::error_code error;
    if (immutable && fs::is_regular_file(fs::symlink_status(destination, error))) return false;
    file_error(destination, "publish cache file");
}

bool CacheTempFile::commit(const fs::path& destination, bool immutable, fs::perms mode) {
#ifdef _WIN32
    if (!FlushFileBuffers(handle_)) file_error(path_, "flush cache temporary file");
    const auto handle = std::exchange(handle_, nullptr);
    if (!CloseHandle(handle)) file_error(path_, "close cache temporary file");
    const bool readonly = immutable || (mode != fs::perms::unknown &&
        (mode & fs::perms::owner_write) == fs::perms::none);
    if (readonly && !SetFileAttributesW(path_.c_str(), FILE_ATTRIBUTE_READONLY))
        file_error(path_, "set cache file permissions");
#else
    const auto permissions = mode == fs::perms::unknown ? (immutable ? 0444 : 0644)
        : static_cast<unsigned>(mode & fs::perms::all);
    if (::fchmod(fd_, permissions) != 0) file_error(path_, "set cache file permissions");
    while (::fsync(fd_) != 0) {
        if (errno != EINTR) file_error(path_, "flush cache temporary file");
    }
    if (::close(std::exchange(fd_, -1)) != 0) file_error(path_, "close cache temporary file");
#endif
    return install_cache_file(path_, destination, immutable);
}

void publish_cache_file(const fs::path& path, std::string_view bytes, bool immutable, fs::perms mode) {
    CacheTempFile temp(path);
    temp.write(bytes);
    temp.commit(path, immutable, mode);
}

uint64_t deliver_cache_file(const fs::path& source, const fs::path& destination) {
    const auto mode = fs::status(source).permissions();
    std::ifstream input(source, std::ios::binary);
    if (!input) throw std::runtime_error("cannot open artifact " + source.string());
    CacheTempFile temp(destination);
    std::vector<char> buffer(4 * 1024 * 1024);
    uint64_t bytes = 0;
    while (input) {
        input.read(buffer.data(), static_cast<std::streamsize>(buffer.size()));
        const auto count = static_cast<size_t>(input.gcount());
        temp.write(std::string_view(buffer.data(), count));
        bytes += count;
    }
    if (!input.eof() || input.bad()) throw std::runtime_error("cannot read artifact " + source.string());
    temp.commit(destination, false, mode);
    return bytes;
}

} // namespace keel::build
