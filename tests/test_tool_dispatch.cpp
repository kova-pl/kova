#include "tool_dispatch.hpp"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <source_location>
#include <string>
#include <string_view>
#include <system_error>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#else
#include <sys/wait.h>
#endif

namespace {

namespace fs = std::filesystem;

fs::path self_executable;

void check(bool condition, std::string_view message = {},
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": "
              << (message.empty() ? "check failed" : message) << '\n';
    std::exit(EXIT_FAILURE);
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return {};
    return std::string(std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>());
}

std::string shell_quote(std::string_view value) {
#if defined(_WIN32)
    std::string result = "\"";
    for (const char ch : value) {
        if (ch == '"') result += "\\\"";
        else result += ch;
    }
    return result + '"';
#else
    std::string result = "'";
    for (const char ch : value) {
        if (ch == '\'') result += "'\\''";
        else result += ch;
    }
    return result + '\'';
#endif
}

int decode_process_status(int status) {
#if defined(_WIN32)
    return status;
#else
    if (status == -1) return -1;
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return status;
#endif
}

struct CommandResult {
    int status = -1;
    std::string out;
    std::string err;
};

CommandResult run_command(const fs::path& executable, const std::vector<std::string>& arguments,
                          const fs::path& working_directory = {}) {
    static std::atomic<std::uint64_t> sequence{0};
    const auto id = sequence.fetch_add(1, std::memory_order_relaxed);
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
    const auto stem = "keel-tool-dispatch-" + std::to_string(stamp) + "-" + std::to_string(id);
    const auto stdout_path = fs::temp_directory_path() / (stem + ".out");
    const auto stderr_path = fs::temp_directory_path() / (stem + ".err");

    std::string command;
    if (!working_directory.empty()) {
#if defined(_WIN32)
        command += "cd /d " + shell_quote(working_directory.string()) + " && ";
#else
        command += "cd " + shell_quote(working_directory.string()) + " && ";
#endif
    }
    command += shell_quote(executable.string());
    for (const auto& argument : arguments) command += " " + shell_quote(argument);
    command += " > " + shell_quote(stdout_path.string()) + " 2> " + shell_quote(stderr_path.string());

    CommandResult result;
    result.status = decode_process_status(std::system(command.c_str()));
    result.out = read_file(stdout_path);
    result.err = read_file(stderr_path);
    std::error_code error;
    fs::remove(stdout_path, error);
    fs::remove(stderr_path, error);
    return result;
}

std::string path_list_separator() {
#if defined(_WIN32)
    return ";";
#else
    return ":";
#endif
}

class ScopedEnvironment {
public:
    explicit ScopedEnvironment(const char* name) : name_(name) {
        const char* value = std::getenv(name);
        was_set_ = value != nullptr;
        if (value) saved_value_ = value;
    }

    ~ScopedEnvironment() {
        if (was_set_) set(saved_value_);
        else unset();
    }

    void set(std::string_view value) const {
#if defined(_WIN32)
        check(_putenv_s(name_, std::string(value).c_str()) == 0, "set environment");
#else
        check(::setenv(name_, std::string(value).c_str(), 1) == 0, "set environment");
#endif
    }

    void unset() const {
#if defined(_WIN32)
        check(_putenv_s(name_, "") == 0, "unset environment");
#else
        check(::unsetenv(name_) == 0, "unset environment");
#endif
    }

    ScopedEnvironment(const ScopedEnvironment&) = delete;
    ScopedEnvironment& operator=(const ScopedEnvironment&) = delete;

private:
    const char* name_;
    bool was_set_ = false;
    std::string saved_value_;
};

class TempDirectory {
public:
    explicit TempDirectory(std::string_view label) {
        static std::atomic<std::uint64_t> sequence{0};
        const auto id = sequence.fetch_add(1, std::memory_order_relaxed);
        const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
        path_ = fs::temp_directory_path() /
            ("keel-tool-dispatch-" + std::string(label) + "-" + std::to_string(stamp) + "-" +
             std::to_string(id));
        std::error_code error;
        check(fs::create_directories(path_, error), "create temporary directory: " + error.message());
    }

    ~TempDirectory() {
        std::error_code error;
        fs::remove_all(path_, error);
    }

    [[nodiscard]] const fs::path& path() const { return path_; }

private:
    fs::path path_;
};

fs::path copy_executable(const fs::path& source, const fs::path& destination) {
    std::error_code error;
    fs::create_directories(destination.parent_path(), error);
    check(!error, "create executable directory: " + error.message());
    fs::copy_file(source, destination, fs::copy_options::overwrite_existing, error);
    check(!error, "copy executable: " + error.message());
#if !defined(_WIN32)
    fs::permissions(destination,
                    fs::perms::owner_exec | fs::perms::group_exec | fs::perms::others_exec,
                    fs::perm_options::add, error);
    check(!error, "mark executable: " + error.message());
#endif
    return destination;
}

std::string mock_tool_filename(std::string_view tool) {
#if defined(_WIN32)
    return "keel-" + std::string(tool) + ".exe";
#else
    return "keel-" + std::string(tool);
#endif
}

struct MockRecord {
    std::string argv0;
    std::vector<std::string> arguments;
    std::string keelc_bin;
};

MockRecord read_mock_record(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    check(static_cast<bool>(input), "read mock record " + path.string());
    MockRecord record;
    std::getline(input, record.argv0);
    std::string count;
    std::getline(input, count);
    const auto argument_count = std::stoul(count);
    record.arguments.reserve(argument_count);
    for (std::size_t i = 0; i < argument_count; ++i) {
        std::string argument;
        std::getline(input, argument);
        record.arguments.push_back(std::move(argument));
    }
    std::getline(input, record.keelc_bin);
    check(static_cast<bool>(input), "read complete mock record " + path.string());
    return record;
}

void check_same_path(const fs::path& actual, const fs::path& expected, std::string_view message) {
    std::error_code actual_error;
    std::error_code expected_error;
    auto actual_path = fs::weakly_canonical(actual, actual_error);
    auto expected_path = fs::weakly_canonical(expected, expected_error);
    if (actual_error) actual_path = fs::absolute(actual, actual_error);
    if (expected_error) expected_path = fs::absolute(expected, expected_error);
    check(!actual_error && !expected_error && actual_path == expected_path,
          std::string(message) + ": expected " + expected.string() + ", got " + actual.string());
}

struct MockEnvironment {
    MockEnvironment(const fs::path& record_path, int exit_code)
        : active("KEEL_TOOL_DISPATCH_ACTIVE"), record("KEEL_TOOL_DISPATCH_RECORD"),
          exit("KEEL_TOOL_DISPATCH_EXIT") {
        active.set("1");
        record.set(record_path.string());
        exit.set(std::to_string(exit_code));
    }

    ScopedEnvironment active;
    ScopedEnvironment record;
    ScopedEnvironment exit;
};

int run_mock(int argc, char** argv) {
    const char* record_path = std::getenv("KEEL_TOOL_DISPATCH_RECORD");
    if (!record_path) return 91;
    std::ofstream output(record_path, std::ios::binary | std::ios::trunc);
    if (!output) return 92;
    output << (argc > 0 ? argv[0] : "") << '\n';
    output << (argc > 0 ? argc - 1 : 0) << '\n';
    for (int i = 1; i < argc; ++i) output << argv[i] << '\n';
    const char* keelc_bin = std::getenv("KEELC_BIN");
    output << (keelc_bin ? keelc_bin : "<unset>") << '\n';
    if (!output) return 93;
    const char* exit_text = std::getenv("KEEL_TOOL_DISPATCH_EXIT");
    return exit_text ? std::atoi(exit_text) : 0;
}

void test_identifier_validation() {
    for (const auto& name : {"a", "demo", "demo2", "demo_tool", "demo-tool", "x-y_z9"})
        check(keel::driver::is_safe_external_tool_name(name), std::string("expected valid: ") + name);
    for (const auto& name : {"", "Demo", "1demo", "_demo", "-demo", ".", "..", "../evil",
                             "foo/bar", "foo\\bar", "foo bar", "foo.bar", "foo@bar"}) {
        check(!keel::driver::is_safe_external_tool_name(name),
              std::string("expected invalid: ") + name);
    }
    check(keel::driver::external_tool_executable_name("demo") == "keel-demo",
          "derive generic executable name");
}

void test_windows_argument_quoting() {
    using keel::driver::tool_dispatch_detail::quote_windows_argument;
    struct Case {
        std::string_view input;
        std::string_view expected;
    };
    const Case cases[] = {
        {"", "\"\""},
        {"plain", "plain"},
        {"two words", "\"two words\""},
        {"tab\targ", "\"tab\targ\""},
        {"quote\"arg", "\"quote\\\"arg\""},
        {"trailing\\", "trailing\\"},
        {"trailing space\\", "\"trailing space\\\\\""},
        {"back\\\"quote", "\"back\\\\\\\"quote\""},
        {"C:\\Program Files\\keel\\", "\"C:\\Program Files\\keel\\\\\""},
    };
    for (const auto& item : cases) {
        const auto quoted = quote_windows_argument(item.input);
        check(quoted == item.expected,
              "quote Windows argument '" + std::string(item.input) + "': got '" + quoted +
                  "', expected '" + std::string(item.expected) + "'");
    }
}

void test_tool_path_discovery(const fs::path& compiler) {
    TempDirectory temp("env");
    const auto tools = temp.path() / "tool dir";
    const auto mock = copy_executable(self_executable, tools / mock_tool_filename("demo"));
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(tools.string());
    MockEnvironment mock_environment(temp.path() / "record.txt", 37);

    const auto result = run_command(compiler, {"demo", "--flag", "two words", "--help"});
    check(result.status == 37, "propagate external tool exit code: " + result.err);
    const auto record = read_mock_record(temp.path() / "record.txt");
    check_same_path(record.argv0, mock, "execute the KEEL_TOOL_PATH tool");
    check(record.arguments == std::vector<std::string>{"--flag", "two words", "--help"},
          "forward arguments verbatim");
    check_same_path(record.keelc_bin, compiler, "inject the resolved KEELC_BIN");
}

void test_tool_path_lists(const fs::path& compiler) {
    TempDirectory temp("lists");
    const auto empty = temp.path() / "empty";
    const auto tools = temp.path() / "tools";
    std::error_code error;
    fs::create_directories(empty, error);
    check(!error, "create empty search directory");
    copy_executable(self_executable, tools / mock_tool_filename("demo"));

    std::vector<std::string> separators{path_list_separator()};
#if !defined(_WIN32)
    separators.emplace_back(";");
#endif
    for (std::size_t i = 0; i < separators.size(); ++i) {
        ScopedEnvironment tool_path("KEEL_TOOL_PATH");
        tool_path.set(empty.string() + separators[i] + tools.string());
        const auto record_path = temp.path() / ("record-" + std::to_string(i) + ".txt");
        MockEnvironment mock_environment(record_path, 0);
        const auto result = run_command(compiler, {"demo", "list-" + std::to_string(i)});
        check(result.status == 0, "execute from a multi-entry KEEL_TOOL_PATH: " + result.err);
        const auto record = read_mock_record(record_path);
        check(record.arguments == std::vector<std::string>{"list-" + std::to_string(i)},
              "preserve arguments from a multi-entry KEEL_TOOL_PATH");
    }
}

void test_sibling_discovery(const fs::path& compiler) {
    TempDirectory temp("sibling");
    const auto bin = temp.path() / "install" / "bin";
    const auto compiler_copy = copy_executable(compiler, bin / compiler.filename());
    const auto sibling_mock =
        copy_executable(self_executable, bin / mock_tool_filename("demo"));
    const auto env_tools = temp.path() / "env-tools";
    copy_executable(self_executable, env_tools / mock_tool_filename("demo"));

    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(env_tools.string());
    MockEnvironment mock_environment(temp.path() / "record.txt", 23);
    const auto result = run_command(compiler_copy, {"demo", "from-sibling"});
    check(result.status == 23, "execute the sibling tool: " + result.err);
    const auto record = read_mock_record(temp.path() / "record.txt");
    check_same_path(record.argv0, sibling_mock, "sibling discovery takes precedence");
    check(record.arguments == std::vector<std::string>{"from-sibling"},
          "forward sibling arguments");
    check_same_path(record.keelc_bin, compiler_copy, "inject the sibling compiler path");
}

void test_path_discovery(const fs::path& compiler) {
    TempDirectory temp("path");
    const auto tools = temp.path() / "tools";
    const auto mock = copy_executable(self_executable, tools / mock_tool_filename("demo"));
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.unset();
    ScopedEnvironment path("PATH");
    const char* existing_path = std::getenv("PATH");
    path.set(tools.string() +
             (existing_path && *existing_path ? path_list_separator() + std::string(existing_path)
                                              : std::string()));
    MockEnvironment mock_environment(temp.path() / "record.txt", 11);

    const auto result = run_command(compiler, {"demo", "from-path"});
    check(result.status == 11, "execute a PATH tool: " + result.err);
    const auto record = read_mock_record(temp.path() / "record.txt");
    check_same_path(record.argv0, mock, "PATH discovery finds the tool");
    check(record.arguments == std::vector<std::string>{"from-path"}, "forward PATH arguments");
}

void test_path_directory_with_semicolon(const fs::path& compiler) {
#if defined(_WIN32)
    (void)compiler;
#else
    TempDirectory temp("path-semicolon");
    const auto tools = temp.path() / "vendor;stable" / "bin";
    const auto mock = copy_executable(self_executable, tools / mock_tool_filename("demo"));
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.unset();
    ScopedEnvironment path("PATH");
    const char* existing_path = std::getenv("PATH");
    path.set(tools.string() + ":" + (existing_path ? existing_path : ""));
    MockEnvironment mock_environment(temp.path() / "record.txt", 29);

    const auto result = run_command(compiler, {"demo", "semicolon"});
    check(result.status == 29, "find a PATH tool in a directory containing ';': " + result.err);
    const auto record = read_mock_record(temp.path() / "record.txt");
    check_same_path(record.argv0, mock, "never split a POSIX PATH entry on ';'");
    check(record.arguments == std::vector<std::string>{"semicolon"},
          "forward arguments from a ';' PATH directory");
#endif
}

void test_symlink_parent_execution(const fs::path& compiler) {
#if defined(_WIN32)
    (void)compiler;
#else
    TempDirectory temp("symlink");
    const auto base = temp.path();
    const auto resolved_dir = base / "real";
    const auto lexical_decoy = base / mock_tool_filename("demo");
    const auto resolved_mock =
        copy_executable(self_executable, resolved_dir / mock_tool_filename("demo"));
    copy_executable(self_executable, lexical_decoy);

    std::error_code error;
    const auto link_target = resolved_dir / "jump";
    fs::create_directories(link_target, error);
    check(!error, "create symlink target: " + error.message());
    const auto link = base / "link";
    fs::create_directory_symlink(link_target, link, error);
    check(!error, "create directory symlink: " + error.message());

    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set((link / "..").string());
    MockEnvironment mock_environment(base / "record.txt", 37);

    const auto result = run_command(compiler, {"demo", "symlink-parent"});
    check(result.status == 37, "execute the checked symlink/.. tool: " + result.err);
    const auto record = read_mock_record(base / "record.txt");
    check_same_path(record.argv0, resolved_mock,
                    "execute the resolved symlink/.. candidate, not the lexical path");
    check(record.arguments == std::vector<std::string>{"symlink-parent"},
          "forward arguments through a symlink/.. search directory");
#endif
}

void test_missing_tool(const fs::path& compiler) {
    TempDirectory temp("missing");
    const auto empty = temp.path() / "empty";
    const auto empty_path = temp.path() / "empty-path";
    std::error_code error;
    fs::create_directories(empty, error);
    check(!error, "create empty tool directory");
    fs::create_directories(empty_path, error);
    check(!error, "create empty PATH directory");
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(empty.string());
    ScopedEnvironment path("PATH");
    path.set(empty_path.string());

    const auto result = run_command(compiler, {"nonexistent"});
    check(result.status == 127, "missing external tools exit non-zero");
    check(result.err.find("unknown subcommand 'nonexistent'") != std::string::npos,
          "missing tool identifies the subcommand: " + result.err);
    check(result.err.find("external tool 'keel-nonexistent'") != std::string::npos,
          "missing tool names the external executable: " + result.err);
    check(result.err.find("not found") != std::string::npos,
          "missing tool explains it was not found: " + result.err);
    check(result.err.find("install 'keel-nonexistent'") != std::string::npos,
          "missing tool suggests installation: " + result.err);
    check(result.err.find("'keelc nonexistent'") != std::string::npos,
          "missing tool shows the enabling command: " + result.err);
}

void test_unsafe_names_are_rejected(const fs::path& compiler) {
    TempDirectory temp("unsafe");
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(temp.path().string());
    MockEnvironment mock_environment(temp.path() / "record.txt", 37);

    copy_executable(self_executable, temp.path() / "keel-foo" / "bar");

    for (const auto& name : {"foo/bar", "../evil", "foo\\bar"}) {
        std::error_code error;
        fs::remove(temp.path() / "record.txt", error);
        const auto result = run_command(compiler, {name});
        check(result.status == 2, std::string("reject unsafe tool name '") + name + "': " + result.err);
        check(result.err.find("unknown command") != std::string::npos,
              std::string("report unsafe tool name '") + name + "' as unknown: " + result.err);
        check(!fs::exists(temp.path() / "record.txt"),
              std::string("never execute unsafe tool name '") + name + "'");
    }
}

void test_unknown_flag_compatibility(const fs::path& compiler) {
    TempDirectory temp("flag");
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(temp.path().string());
    MockEnvironment mock_environment(temp.path() / "record.txt", 37);
    const auto result = run_command(compiler, {"--unknown"});
    check(result.status == 2, "unknown flags keep the legacy exit code");
    check(result.err.find("unknown command: --unknown") != std::string::npos,
          "unknown flags keep the legacy diagnostic: " + result.err);
    check(!fs::exists(temp.path() / "record.txt"), "unknown flags never launch external tools");
}

void test_bare_help(const fs::path& compiler) {
    TempDirectory temp("help");
    const auto tools = temp.path() / "tools";
    copy_executable(self_executable, tools / mock_tool_filename("help"));
    ScopedEnvironment tool_path("KEEL_TOOL_PATH");
    tool_path.set(tools.string());
    ScopedEnvironment path("PATH");
    path.set(tools.string());
    MockEnvironment mock_environment(temp.path() / "record.txt", 41);

    const auto result = run_command(compiler, {"help"});
    check(result.status == 0, "bare help is a builtin command: " + result.err);
    check(result.out.find("Usage") != std::string::npos,
          "bare help prints usage: " + result.out);
    check(!fs::exists(temp.path() / "record.txt"), "bare help never launches keel-help");
}

}  // namespace

int main(int argc, char** argv) {
    if (std::getenv("KEEL_TOOL_DISPATCH_ACTIVE")) return run_mock(argc, argv);
    check(argc == 2 || argc == 3,
          "tool dispatch test requires the compiler path and optional Stage-0 path");
    self_executable = fs::absolute(argv[0]);
    const auto compiler = fs::absolute(argv[1]);
    const fs::path stage0_compiler = argc == 3 ? fs::absolute(argv[2]) : fs::path();

    test_identifier_validation();
    test_windows_argument_quoting();
    test_tool_path_discovery(compiler);
    test_tool_path_lists(compiler);
    test_sibling_discovery(compiler);
    test_path_discovery(compiler);
    test_path_directory_with_semicolon(compiler);
    test_symlink_parent_execution(compiler);
    test_missing_tool(compiler);
    test_unsafe_names_are_rejected(compiler);
    test_unknown_flag_compatibility(compiler);
    test_bare_help(compiler);
    if (!stage0_compiler.empty()) test_bare_help(stage0_compiler);
    std::cout << "tool dispatch tests passed\n";
}
