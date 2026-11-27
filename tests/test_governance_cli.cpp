#include "keel/build/lint_tool.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <source_location>
#include <string>
#include <string_view>
#include <vector>

namespace {

namespace fs = std::filesystem;
namespace driver = keel::driver::detail;

void check(bool condition, std::string_view message = {},
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": "
              << (message.empty() ? "check failed" : message) << '\n';
    std::exit(EXIT_FAILURE);
}

void set_env(const char* name, std::string_view value) {
#if defined(_WIN32)
    check(_putenv_s(name, std::string(value).c_str()) == 0, "set environment");
#else
    check(setenv(name, std::string(value).c_str(), 1) == 0, "set environment");
#endif
}

void unset_env(const char* name) {
#if defined(_WIN32)
    check(_putenv_s(name, "") == 0, "unset environment");
#else
    check(unsetenv(name) == 0, "unset environment");
#endif
}

struct SavedEnv {
    const char* name;
    bool was_set;
    std::string value;
};

SavedEnv save_env(const char* name) {
    const char* value = std::getenv(name);
    SavedEnv saved{name, value != nullptr, value ? value : ""};
    unset_env(name);
    return saved;
}

void restore_env(const SavedEnv& saved) {
    if (saved.was_set) set_env(saved.name, saved.value);
    else unset_env(saved.name);
}

std::string trim_newlines(std::string value) {
    value.erase(value.find_last_not_of("\r\n") + 1);
    return value;
}

void write_file(const fs::path& path, std::string_view contents) {
    std::ofstream output(path, std::ios::binary);
    output << contents;
    output.close();
    check(static_cast<bool>(output), "write governance fixture");
}

}  // namespace

int main(int argc, char** argv) {
    check(argc == 2, "governance CLI test requires the compiler path");
    const fs::path compiler = fs::absolute(argv[1]);
    const auto root = fs::temp_directory_path() / ("keel-governance-cli-" +
        std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
    check(fs::create_directories(root), "create governance test worktree");
    struct Cleanup {
        fs::path path;
        ~Cleanup() {
            std::error_code error;
            fs::remove_all(path, error);
        }
    } cleanup{root};

    const auto git = [&](std::vector<std::string> arguments) {
        return driver::run_process("git", arguments, root.string());
    };
    check(git({"init", "-q"}).status == 0, "initialize governance test repository");
    check(git({"config", "user.email", "ci@example.com"}).status == 0, "configure governance test email");
    check(git({"config", "user.name", "Keel CI"}).status == 0, "configure governance test name");
    check(git({"config", "commit.gpgsign", "false"}).status == 0, "disable commit signing");

    constexpr std::string_view strict = R"({"schema_version":1,"entries":[]})";
    constexpr std::string_view relaxed = R"({"schema_version":1,"entries":[{"id":"w1"}]})";
    write_file(root / "keel.baseline.json", strict);
    check(git({"add", "keel.baseline.json"}).status == 0, "stage the strict baseline");
    check(git({"commit", "-q", "-m", "strict baseline"}).status == 0, "commit the strict baseline");
    const auto base = trim_newlines(git({"rev-parse", "HEAD"}).out);
    const auto branch = trim_newlines(git({"symbolic-ref", "--short", "HEAD"}).out);

    check(git({"checkout", "-q", "-b", "side", base}).status == 0, "create the divergent branch");
    write_file(root / "keel.baseline.json", relaxed);
    check(git({"add", "keel.baseline.json"}).status == 0, "stage the divergent relaxation");
    check(git({"commit", "-q", "-m", "divergent relaxation"}).status == 0, "commit the divergent relaxation");
    const auto side = trim_newlines(git({"rev-parse", "HEAD"}).out);

    check(git({"checkout", "-q", branch}).status == 0, "return to the main branch");
    write_file(root / "keel.baseline.json", relaxed);
    check(git({"add", "keel.baseline.json"}).status == 0, "stage the main relaxation");
    check(git({"commit", "-q", "-m", "relaxed baseline"}).status == 0, "commit the main relaxation");
    check(git({"diff", "--quiet", side, "HEAD"}).status == 0,
          "the divergent base has the same tree, so a direct diff is empty");

    const std::vector<SavedEnv> saved = {
        save_env("KEEL_CI_GOVERNANCE_BASE"),
        save_env("KEEL_CI_GOVERNANCE_EVIDENCE"),
        save_env("KEEL_CI_GOVERNANCE_ACKS"),
        save_env("GITHUB_BASE_SHA"),
        save_env("GITHUB_BASE_REF"),
    };
    struct Restore {
        const std::vector<SavedEnv>& saved;
        ~Restore() {
            for (const auto& item : saved) restore_env(item);
        }
    } restore{saved};

    const auto run = [&](std::vector<std::string> arguments) {
        return driver::run_process(compiler.string(), std::move(arguments), root.string());
    };

    const auto closed = run({"check", "--ci-governance", "--json"});
    check(closed.status == 2, "a clean checkout without a base fails closed");
    check(closed.err.find("governance base is required on a clean checkout") != std::string::npos &&
              closed.err.find("--governance-base") != std::string::npos &&
              closed.err.find("KEEL_CI_GOVERNANCE_BASE") != std::string::npos,
          "the closed failure explains how to provide a base");

    const auto explicit_base = run({"check", "--ci-governance", "--json", "--governance-base=" + side});
    check(explicit_base.status == 1 && explicit_base.out.find("E1901") != std::string::npos,
          "an explicit base diffs merge-base..HEAD even when the base tree matches HEAD");

    set_env("KEEL_CI_GOVERNANCE_BASE", side);
    const auto environment_base = run({"check", "--ci-governance", "--json"});
    check(environment_base.status == 1 && environment_base.out.find("E1901") != std::string::npos,
          "KEEL_CI_GOVERNANCE_BASE resolves the reviewed range");
    unset_env("KEEL_CI_GOVERNANCE_BASE");

    set_env("GITHUB_BASE_SHA", side);
    const auto ci_base = run({"check", "--ci-governance", "--json"});
    check(ci_base.status == 1 && ci_base.out.find("E1901") != std::string::npos,
          "a trusted CI base SHA resolves the reviewed range");
}
