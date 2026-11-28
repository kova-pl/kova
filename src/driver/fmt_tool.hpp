#pragma once

#include "keel/driver/stage1_bridge.hpp"

#if !KEEL_HOST_ONLY
#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/formatter.hpp"
#endif

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>
#include <unordered_set>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace keel::driver {

struct FmtOptions {
    bool check = false;
    bool diff = false;
};

namespace fmt_detail {

inline const std::unordered_set<std::string>& skipped_directories() {
    static const std::unordered_set<std::string> skipped = {
        ".git", "build", "keel-out", ".keel-cache", "node_modules",
    };
    return skipped;
}

inline bool read_file(const std::filesystem::path& path, std::string& contents) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return false;
    contents.assign(std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>());
    return input.good() || input.eof();
}

inline std::optional<std::string> format_source(const std::string& path,
                                                const std::string& source,
                                                std::ostream& err) {
#if !KEEL_HOST_ONLY
    if (!has_stage1_formatter()) {
        const SourceFile file(path, source);
        DiagEngine diagnostics;
        auto formatted = Formatter::format(file, diagnostics);
        if (!formatted) diagnostics.emit_human(file, err);
        return formatted;
    }
#endif
    const auto formatted = format_with_stage1(path, source);
    if (!formatted.ok) {
        err << "error: " << formatted.error << '\n';
        return std::nullopt;
    }
    return formatted.output;
}

inline bool write_file_atomic(const std::filesystem::path& path, std::string_view contents,
                              std::string& error) {
    static std::atomic<std::uint64_t> sequence{0};
    const auto id = sequence.fetch_add(1, std::memory_order_relaxed) + 1;
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
#if defined(_WIN32)
    const auto process = static_cast<long long>(_getpid());
#else
    const auto process = static_cast<long long>(getpid());
#endif
    auto temporary = path;
    temporary += ".keel-fmt-" + std::to_string(process) + "-" +
        std::to_string(static_cast<unsigned long long>(stamp)) + "-" + std::to_string(id) + ".tmp";
    std::error_code status_error;
    const auto permissions = std::filesystem::status(path, status_error).permissions();
    {
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        if (!output) {
            error = "cannot open temporary file for `" + path.string() + "`";
            return false;
        }
        output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
        output.flush();
        if (!output) {
            error = "cannot write `" + path.string() + "`";
            std::error_code ignored;
            std::filesystem::remove(temporary, ignored);
            return false;
        }
    }
    if (!status_error) {
        std::error_code ignored;
        std::filesystem::permissions(temporary, permissions, ignored);
    }
    std::error_code ec;
#if defined(_WIN32)
    if (!MoveFileExW(temporary.c_str(), path.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        error = "cannot replace `" + path.string() + "`";
        std::error_code ignored;
        std::filesystem::remove(temporary, ignored);
        return false;
    }
#else
    std::filesystem::rename(temporary, path, ec);
    if (ec) {
        error = "cannot replace `" + path.string() + "`: " + ec.message();
        std::error_code ignored;
        std::filesystem::remove(temporary, ignored);
        return false;
    }
#endif
    return true;
}

inline void collect_keel_files(const std::filesystem::path& path,
                               std::vector<std::filesystem::path>& files) {
    std::error_code ec;
    if (std::filesystem::is_regular_file(path, ec)) {
        files.push_back(path);
        return;
    }
    ec.clear();
    if (!std::filesystem::is_directory(path, ec)) return;

    std::error_code iterator_error;
    std::filesystem::recursive_directory_iterator iterator(
        path, std::filesystem::directory_options::skip_permission_denied, iterator_error);
    const std::filesystem::recursive_directory_iterator end;
    while (!iterator_error && iterator != end) {
        const auto& entry = *iterator;
        std::error_code type_error;
        if (entry.is_directory(type_error)) {
            if (skipped_directories().contains(entry.path().filename().string())) {
                iterator.disable_recursion_pending();
            }
        } else if (entry.is_regular_file(type_error) && entry.path().extension() == ".keel") {
            files.push_back(entry.path());
        }
        iterator.increment(iterator_error);
    }
}

inline std::vector<std::string> split_diff_lines(std::string_view text) {
    std::vector<std::string> lines;
    size_t start = 0;
    while (start < text.size()) {
        const auto newline = text.find('\n', start);
        if (newline == std::string_view::npos) {
            lines.emplace_back(text.substr(start));
            break;
        }
        auto line = std::string(text.substr(start, newline - start));
        if (!line.empty() && line.back() == '\r') line.pop_back();
        lines.push_back(std::move(line));
        start = newline + 1;
    }
    return lines;
}

inline std::string unified_diff(std::string_view path, std::string_view before,
                                std::string_view after) {
    const auto old_lines = split_diff_lines(before);
    const auto new_lines = split_diff_lines(after);
    size_t prefix = 0;
    while (prefix < old_lines.size() && prefix < new_lines.size() &&
           old_lines[prefix] == new_lines[prefix]) {
        ++prefix;
    }
    size_t suffix = 0;
    while (suffix < old_lines.size() - prefix && suffix < new_lines.size() - prefix &&
           old_lines[old_lines.size() - 1 - suffix] == new_lines[new_lines.size() - 1 - suffix]) {
        ++suffix;
    }

    constexpr size_t context = 3;
    const size_t old_start = prefix > context ? prefix - context : 0;
    const size_t new_start = old_start;
    const size_t old_end =
        std::min(old_lines.size(), old_lines.size() - suffix + context);
    const size_t new_end =
        std::min(new_lines.size(), new_lines.size() - suffix + context);

    std::string output;
    output += "--- " + std::string(path) + "\n";
    output += "+++ " + std::string(path) + "\n";
    output += "@@ -" + std::to_string(old_start + 1) + "," + std::to_string(old_end - old_start) +
              " +" + std::to_string(new_start + 1) + "," + std::to_string(new_end - new_start) +
              " @@\n";
    for (size_t i = old_start; i < prefix; ++i) {
        output += " " + old_lines[i] + "\n";
    }
    for (size_t i = prefix; i < old_lines.size() - suffix; ++i) {
        output += "-" + old_lines[i] + "\n";
    }
    for (size_t i = prefix; i < new_lines.size() - suffix; ++i) {
        output += "+" + new_lines[i] + "\n";
    }
    for (size_t i = old_lines.size() - suffix; i < old_end; ++i) {
        output += " " + old_lines[i] + "\n";
    }
    return output;
}

inline std::string_view trim_left(std::string_view text) {
    const auto start = text.find_first_not_of(" \t");
    return start == std::string_view::npos ? std::string_view{} : text.substr(start);
}

inline void print_usage(std::ostream& out) {
    out << "usage: keelc fmt [--check] [--diff] <file.keel | directory>...\n"
        << "       keelc fmt [--check] [--diff] --stdin\n";
}

}  // namespace fmt_detail

// Minimal unified diff for the formatter CLI. The hunk keeps three lines of
// context around the first and last changed lines.
inline std::string unified_diff(std::string_view path, std::string_view before,
                                std::string_view after) {
    return fmt_detail::unified_diff(path, before, after);
}

// Formats every `.keel` file reachable from `paths`. Directories are scanned
// recursively while `.git`, `build`, `keel-out`, `.keel-cache` and
// `node_modules` are skipped. Returns 0 when everything is clean or written,
// 1 when `--check` found unformatted files, and 2 on syntax or I/O errors.
inline int format_paths(const std::vector<std::string>& paths, const FmtOptions& options,
                        std::ostream& out = std::cout, std::ostream& err = std::cerr) {
    std::vector<std::filesystem::path> files;
    bool failed = false;
    for (const auto& path : paths) {
        std::error_code error;
        if (!std::filesystem::exists(path, error)) {
            err << "error: cannot read `" << path << "`\n";
            failed = true;
            continue;
        }
        fmt_detail::collect_keel_files(path, files);
    }
    std::ranges::sort(files);
    files.erase(std::unique(files.begin(), files.end()), files.end());

    bool needs_changes = false;
    for (const auto& file : files) {
        std::string source;
        if (!fmt_detail::read_file(file, source)) {
            err << "error: cannot read `" << file.string() << "`\n";
            failed = true;
            continue;
        }
        const auto formatted = fmt_detail::format_source(file.string(), source, err);
        if (!formatted) {
            failed = true;
            continue;
        }
        if (*formatted == source) continue;

        needs_changes = true;
        if (options.diff) {
            out << fmt_detail::unified_diff(file.string(), source, *formatted);
        }
        if (options.check) {
            out << file.string() << "\n";
            continue;
        }
        std::string error;
        if (!fmt_detail::write_file_atomic(file, *formatted, error)) {
            err << "error: " << error << "\n";
            failed = true;
        }
    }
    if (failed) return 2;
    return options.check && needs_changes ? 1 : 0;
}

inline int run_fmt_cli(int argc, char** argv) {
    FmtOptions options;
    bool stdin_mode = false;
    std::vector<std::string> paths;
    for (int i = 1; i < argc; ++i) {
        const std::string_view argument = argv[i];
        if (i == 1 && argument == "fmt") continue;
        if (argument == "--stdin") {
            stdin_mode = true;
        } else if (argument == "--check") {
            options.check = true;
        } else if (argument == "--diff") {
            options.diff = true;
        } else if (argument == "--help" || argument == "-h") {
            fmt_detail::print_usage(std::cout);
            return 0;
        } else if (!argument.empty() && argument.front() == '-') {
            std::cerr << "error: unknown fmt option `" << argument << "`\n";
            fmt_detail::print_usage(std::cerr);
            return 2;
        } else {
            paths.emplace_back(argument);
        }
    }

    if (stdin_mode) {
        if (!paths.empty()) {
            std::cerr << "error: `--stdin` cannot be combined with file paths\n";
            return 2;
        }
        const std::string source{std::istreambuf_iterator<char>(std::cin),
                                 std::istreambuf_iterator<char>()};
        const auto formatted = fmt_detail::format_source("<stdin>", source, std::cerr);
        if (!formatted) {
            return 2;
        }
        const bool changed = *formatted != source;
        if (options.check) {
            if (changed && options.diff) {
                std::cout << fmt_detail::unified_diff("<stdin>", source, *formatted);
            }
            return changed ? 1 : 0;
        }
        if (options.diff) {
            std::cout << fmt_detail::unified_diff("<stdin>", source, *formatted);
        }
        std::cout << *formatted;
        return 0;
    }

    if (paths.empty()) {
        fmt_detail::print_usage(std::cerr);
        return 2;
    }
    return format_paths(paths, options);
}

}  // namespace keel::driver
