#pragma once

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <io.h>
#include <process.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace keel::driver {

namespace tool_dispatch_detail {

inline bool is_executable_file(const std::filesystem::path& path) {
    std::error_code error;
    if (!std::filesystem::is_regular_file(path, error) || error) return false;
#if defined(_WIN32)
    return ::_access(path.string().c_str(), 0) == 0;
#else
    return ::access(path.c_str(), X_OK) == 0;
#endif
}

inline void append_search_directory(std::vector<std::filesystem::path>& directories,
                                    std::filesystem::path directory) {
    if (directory.empty()) directory = ".";
    if (std::find(directories.begin(), directories.end(), directory) == directories.end())
        directories.push_back(std::move(directory));
}

enum class search_path_source { system, tool };

inline std::vector<std::filesystem::path> split_search_path(
    std::string_view value, [[maybe_unused]] search_path_source source) {
    std::vector<std::filesystem::path> directories;
    if (value.empty()) return directories;
    std::size_t start = 0;
    for (std::size_t i = 0; i <= value.size(); ++i) {
        const bool at_end = i == value.size();
        const bool separator = !at_end &&
#if defined(_WIN32)
            value[i] == ';';
#else
            (value[i] == ':' || (source == search_path_source::tool && value[i] == ';'));
#endif
        if (!at_end && !separator) continue;
        append_search_directory(directories, std::filesystem::path(value.substr(start, i - start)));
        start = i + 1;
    }
    return directories;
}

inline std::vector<std::filesystem::path> external_tool_file_names(std::string_view tool) {
    std::vector<std::filesystem::path> names;
    const auto base = "keel-" + std::string(tool);
#if defined(_WIN32)
    names.emplace_back(base + ".exe");
    names.emplace_back(base);
#else
    names.emplace_back(base);
#endif
    return names;
}

inline bool windows_argument_needs_quotes(std::string_view argument) {
    if (argument.empty()) return true;
    for (const char ch : argument) {
        if (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\v' || ch == '"') return true;
    }
    return false;
}

// Quote one argument so that the Windows CRT / CommandLineToArgvW parser
// reconstructs it exactly. _spawnv concatenates argv elements verbatim with
// spaces, so callers must pre-quote every element, including argv[0].
inline std::string quote_windows_argument(std::string_view argument) {
    if (!windows_argument_needs_quotes(argument)) return std::string(argument);
    std::string quoted;
    quoted.reserve(argument.size() + 2);
    quoted.push_back('"');
    std::size_t backslashes = 0;
    for (const char ch : argument) {
        if (ch == '\\') {
            ++backslashes;
            continue;
        }
        if (ch == '"') {
            quoted.append(backslashes * 2 + 1, '\\');
        } else {
            quoted.append(backslashes, '\\');
        }
        quoted.push_back(ch);
        backslashes = 0;
    }
    quoted.append(backslashes * 2, '\\');
    quoted.push_back('"');
    return quoted;
}

inline std::optional<std::filesystem::path> canonical_candidate(
    const std::filesystem::path& candidate) {
    std::error_code error;
    auto resolved = std::filesystem::canonical(candidate, error);
    if (!error) return resolved;
    error.clear();
    auto absolute = std::filesystem::absolute(candidate, error);
    if (error) return candidate;
    return absolute;
}

}  // namespace tool_dispatch_detail

inline bool is_safe_external_tool_name(std::string_view tool) {
    if (tool.empty() || tool.front() < 'a' || tool.front() > 'z') return false;
    for (const char ch : tool) {
        const bool lower = ch >= 'a' && ch <= 'z';
        const bool digit = ch >= '0' && ch <= '9';
        if (!lower && !digit && ch != '_' && ch != '-') return false;
    }
    return true;
}

inline std::string external_tool_executable_name(std::string_view tool) {
    return "keel-" + std::string(tool);
}

inline std::optional<std::filesystem::path> find_external_tool(
    std::string_view tool, const std::filesystem::path& keelc_path,
    const char* tool_path_env, const char* system_path_env) {
    using namespace tool_dispatch_detail;
    if (!is_safe_external_tool_name(tool)) return std::nullopt;

    std::vector<std::filesystem::path> directories;
    if (!keelc_path.empty()) append_search_directory(directories, keelc_path.parent_path());
    if (tool_path_env) {
        for (const auto& directory : split_search_path(tool_path_env, search_path_source::tool))
            append_search_directory(directories, directory);
    }
    if (system_path_env) {
        for (const auto& directory : split_search_path(system_path_env, search_path_source::system))
            append_search_directory(directories, directory);
    }

    const auto names = external_tool_file_names(tool);
    for (const auto& directory : directories) {
        for (const auto& name : names) {
            const auto candidate = directory / name;
            if (is_executable_file(candidate)) return canonical_candidate(candidate);
        }
    }
    return std::nullopt;
}

inline std::optional<std::filesystem::path> find_external_tool(
    std::string_view tool, const std::filesystem::path& keelc_path) {
    return find_external_tool(tool, keelc_path, std::getenv("KEEL_TOOL_PATH"),
                              std::getenv("PATH"));
}

inline int execute_external_tool(const std::filesystem::path& executable,
                                 const std::filesystem::path& keelc_path, int argc, char** argv) {
    const std::string executable_string = executable.string();
    const std::string keelc_string = keelc_path.string();

#if defined(_WIN32)
    std::vector<std::string> quoted_arguments;
    quoted_arguments.reserve(static_cast<std::size_t>(argc));
    quoted_arguments.push_back(tool_dispatch_detail::quote_windows_argument(executable_string));
    for (int i = 2; i < argc; ++i)
        quoted_arguments.push_back(
            tool_dispatch_detail::quote_windows_argument(argv[i] ? argv[i] : ""));

    std::vector<const char*> child_argv;
    child_argv.reserve(quoted_arguments.size() + 1);
    for (const auto& argument : quoted_arguments) child_argv.push_back(argument.c_str());
    child_argv.push_back(nullptr);

    const char* previous = std::getenv("KEELC_BIN");
    const bool had_previous = previous != nullptr;
    const std::string saved_previous = previous ? previous : "";
    if (_putenv_s("KEELC_BIN", keelc_string.c_str()) != 0) {
        std::cerr << "keelc: cannot set KEELC_BIN for external tool\n";
        return 126;
    }
    const auto status = ::_spawnv(_P_WAIT, executable_string.c_str(), child_argv.data());
    if (had_previous) (void)_putenv_s("KEELC_BIN", saved_previous.c_str());
    else (void)_putenv_s("KEELC_BIN", "");
    if (status == -1) {
        std::cerr << "keelc: failed to execute '" << executable_string
                  << "': " << std::strerror(errno) << '\n';
        return 126;
    }
    return static_cast<int>(status);
#else
    std::vector<char*> child_argv;
    child_argv.reserve(static_cast<std::size_t>(argc) + 1);
    child_argv.push_back(const_cast<char*>(executable_string.c_str()));
    for (int i = 2; i < argc; ++i) child_argv.push_back(argv[i]);
    child_argv.push_back(nullptr);

    std::cout.flush();
    std::cerr.flush();
    const auto child = ::fork();
    if (child == -1) {
        std::cerr << "keelc: cannot start external tool '" << executable_string
                  << "': " << std::strerror(errno) << '\n';
        return 126;
    }
    if (child == 0) {
        if (::setenv("KEELC_BIN", keelc_string.c_str(), 1) != 0) {
            std::fprintf(stderr, "keelc: cannot set KEELC_BIN: %s\n", std::strerror(errno));
            ::_exit(126);
        }
        ::execv(executable_string.c_str(), child_argv.data());
        std::fprintf(stderr, "keelc: failed to execute '%s': %s\n", executable_string.c_str(),
                     std::strerror(errno));
        ::_exit(126);
    }

    int status = 0;
    while (::waitpid(child, &status, 0) == -1) {
        if (errno == EINTR) continue;
        std::cerr << "keelc: cannot wait for external tool '" << executable_string
                  << "': " << std::strerror(errno) << '\n';
        return 126;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 1;
#endif
}

inline std::optional<int> dispatch_external_tool(std::string_view tool,
                                                 const std::filesystem::path& keelc_path,
                                                 int argc, char** argv) {
    if (!is_safe_external_tool_name(tool)) return std::nullopt;
    const auto executable = find_external_tool(tool, keelc_path);
    if (!executable) {
        const auto name = external_tool_executable_name(tool);
        std::cerr << "keelc: unknown subcommand '" << tool << "' "
                  << "(external tool '" << name
                  << "' not found beside keelc or in PATH; install '" << name
                  << "' to enable 'keelc " << tool << "')\n";
        return 127;
    }
    return execute_external_tool(*executable, keelc_path, argc, argv);
}

}  // namespace keel::driver
