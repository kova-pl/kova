#pragma once

#include "keel/driver/stage1_bridge.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <system_error>
#include <tuple>
#include <unordered_set>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#include <windows.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace keel::driver::detail {

namespace fs = std::filesystem;

struct ProcessOutput {
    int status = 1;
    std::string out;
    std::string err;
};

inline std::string shell_quote(std::string_view value) {
#if defined(_WIN32)
    std::string result = "\"";
    for (const char ch : value) {
        if (ch == '"') result += "\\\"";
        else result += ch;
    }
    result += '"';
    return result;
#else
    std::string result = "'";
    for (const char ch : value) {
        if (ch == '\'') result += "'\\''";
        else result += ch;
    }
    result += '\'';
    return result;
#endif
}

inline std::string read_text_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return {};
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

inline std::uint64_t next_temp_id() {
    static std::atomic<std::uint64_t> counter{0};
    return counter.fetch_add(1, std::memory_order_relaxed) + 1;
}

inline ProcessOutput run_process(const std::string& executable,
                                 const std::vector<std::string>& arguments,
                                 const std::string& working_directory = {}) {
    ProcessOutput result;
    if (executable.empty()) return result;
    std::error_code directory_error;
    const auto directory = fs::temp_directory_path(directory_error);
    if (directory_error) return result;
    const auto stamp = std::to_string(next_temp_id()) + "-" +
        std::to_string(static_cast<std::uint64_t>(
            std::chrono::steady_clock::now().time_since_epoch().count()));
    const auto stdout_path = directory / ("keel-tool-" + stamp + ".out");
    const auto stderr_path = directory / ("keel-tool-" + stamp + ".err");

    std::string command;
    if (!working_directory.empty()) command += "cd " + shell_quote(working_directory) + " && ";
    command += shell_quote(executable);
    for (const auto& argument : arguments) command += ' ' + shell_quote(argument);
    command += " > " + shell_quote(stdout_path.string()) + " 2> " + shell_quote(stderr_path.string());

    const int raw = std::system(command.c_str());
#if defined(_WIN32)
    result.status = raw;
#else
    if (raw == -1) result.status = 127;
    else if (WIFEXITED(raw)) result.status = WEXITSTATUS(raw);
    else if (WIFSIGNALED(raw)) result.status = 128 + WTERMSIG(raw);
    else result.status = 1;
#endif
    result.out = read_text_file(stdout_path);
    result.err = read_text_file(stderr_path);
    std::error_code error;
    fs::remove(stdout_path, error);
    error.clear();
    fs::remove(stderr_path, error);
    return result;
}

inline std::string canonical_string(const fs::path& path) {
    std::error_code error;
    auto canonical = fs::weakly_canonical(path, error);
    if (error) canonical = fs::absolute(path, error);
    if (error) canonical = path;
    return canonical.generic_string();
}

inline std::string display_path(const fs::path& path) {
    std::error_code error;
    const auto absolute = fs::weakly_canonical(path, error);
    if (error) return path.generic_string();
    auto relative = fs::relative(absolute, fs::current_path(), error);
    if (error || relative.empty()) return absolute.generic_string();
    const auto text = relative.generic_string();
    if (text == "." || text == ".." || text.starts_with("../")) return absolute.generic_string();
    return text;
}

inline fs::path find_project_root(const fs::path& start) {
    std::error_code error;
    auto path = fs::absolute(start, error);
    if (error) path = start;
    if (fs::is_regular_file(path, error)) path = path.parent_path();
    while (!path.empty()) {
        if (fs::is_regular_file(path / "keel.mod", error)) return path;
        const auto parent = path.parent_path();
        if (parent == path) break;
        path = parent;
    }
    return {};
}

inline std::string json_escape(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 8);
    for (const unsigned char ch : text) {
        switch (ch) {
            case '"': result += "\\\""; break;
            case '\\': result += "\\\\"; break;
            case '\b': result += "\\b"; break;
            case '\f': result += "\\f"; break;
            case '\n': result += "\\n"; break;
            case '\r': result += "\\r"; break;
            case '\t': result += "\\t"; break;
            default:
                if (ch < 0x20) {
                    constexpr char hex[] = "0123456789abcdef";
                    result += "\\u00";
                    result += hex[(ch >> 4) & 0xf];
                    result += hex[ch & 0xf];
                } else {
                    result += static_cast<char>(ch);
                }
        }
    }
    return result;
}

inline std::string json_string(std::string_view text) {
    return "\"" + json_escape(text) + "\"";
}

inline std::string resolve_reported_path(const std::string& entry, std::string_view reported) {
    if (reported.empty()) return canonical_string(entry);
    const fs::path value(reported);
    if (value.is_absolute()) return canonical_string(value);
    return canonical_string(fs::path(entry).parent_path() / value);
}

inline bool is_keel_compiler(const std::string& executable) {
    if (executable.empty()) return false;
    const auto output = run_process(executable, {"--version"});
    return output.status == 0 && output.out.find("keelc") != std::string::npos;
}

inline std::optional<Stage1Snapshot> analyze_snapshot_for(const std::string& entry,
                                                          [[maybe_unused]] const std::string& compiler) {
    const auto path = canonical_string(entry);
    return analyze_with_stage1(path, nullptr, true);
}

inline bool snapshot_has_errors(const Stage1Snapshot& snapshot) {
    return std::ranges::any_of(snapshot.diagnostics, [](const Stage1Diagnostic& diagnostic) {
        return diagnostic.severity == "error";
    });
}

}  // namespace keel::driver::detail
