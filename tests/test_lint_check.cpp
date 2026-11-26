#include "../src/driver/check_tool.hpp"
#include "../src/driver/lint_tool.hpp"

#include "keel/sema/json.hpp"

#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

namespace {

namespace fs = std::filesystem;
using keel::sema::JsonReader;

void require(bool condition, std::string_view message) {
    if (!condition) throw std::runtime_error(std::string(message));
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    require(static_cast<bool>(input), "could not read " + path.string());
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

class FixtureDirectory {
public:
    FixtureDirectory() {
        std::random_device random;
        for (int attempt = 0; attempt < 32; ++attempt) {
            path = fs::temp_directory_path() /
                ("keel-lint-check-" + std::to_string(random()) + "-" + std::to_string(attempt));
            std::error_code error;
            if (fs::create_directory(path, error)) return;
        }
        throw std::runtime_error("could not create lint/check fixture directory");
    }

    ~FixtureDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }

    FixtureDirectory(const FixtureDirectory&) = delete;
    FixtureDirectory& operator=(const FixtureDirectory&) = delete;

    fs::path write(const std::string& relative, std::string_view contents) const {
        const auto file = path / relative;
        fs::create_directories(file.parent_path());
        std::ofstream output(file, std::ios::binary | std::ios::trunc);
        output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
        output.close();
        require(static_cast<bool>(output), "could not write " + file.string());
        return file;
    }

    fs::path path;
};

struct RunResult {
    int code = 0;
    std::string out;
    std::string err;
};

template <typename Invoke>
RunResult capture_output(Invoke&& invoke) {
    std::ostringstream out;
    std::ostringstream err;
    struct Restore {
        std::streambuf* out;
        std::streambuf* err;
        ~Restore() {
            std::cout.rdbuf(out);
            std::cerr.rdbuf(err);
        }
    } restore{std::cout.rdbuf(out.rdbuf()), std::cerr.rdbuf(err.rdbuf())};
    const int code = invoke();
    std::cout.flush();
    std::cerr.flush();
    return {code, out.str(), err.str()};
}

class ScopedDirectory {
public:
    explicit ScopedDirectory(const fs::path& path) : previous_(fs::current_path()) {
        fs::current_path(path);
    }
    ~ScopedDirectory() { fs::current_path(previous_); }
    ScopedDirectory(const ScopedDirectory&) = delete;
    ScopedDirectory& operator=(const ScopedDirectory&) = delete;

private:
    fs::path previous_;
};

RunResult run_lint(const std::string& compiler, std::vector<std::string> arguments) {
    arguments.insert(arguments.begin(), "lint");
    std::vector<char*> argv;
    argv.push_back(const_cast<char*>(compiler.c_str()));
    for (auto& argument : arguments) argv.push_back(argument.data());
    return capture_output([&] {
        return keel::driver::run_lint_cli(static_cast<int>(argv.size()), argv.data());
    });
}

RunResult run_check(const std::string& compiler, std::vector<std::string> arguments) {
    arguments.insert(arguments.begin(), "check");
    std::vector<char*> argv;
    argv.push_back(const_cast<char*>(compiler.c_str()));
    for (auto& argument : arguments) argv.push_back(argument.data());
    return capture_output([&] {
        return keel::driver::run_check_cli(static_cast<int>(argv.size()), argv.data(), compiler);
    });
}

std::string canonical_path(const fs::path& path) {
    std::error_code error;
    auto result = fs::weakly_canonical(path, error);
    if (error) result = fs::absolute(path, error);
    if (error) result = path;
    return result.generic_string();
}

std::set<std::string> warning_rules(std::string_view json) {
    const auto document = JsonReader(json).read();
    std::set<std::string> rules;
    for (const auto& warning : document.at("warnings").items()) rules.insert(warning.at("rule").text());
    return rules;
}

constexpr std::string_view kLintMain = R"(package lintdemo.main

import std.math
import std.io
import helper

@deprecated(since: "0.1", note: "use fresh")
pub fn legacy() -> String { return "old" }

pub fn main() -> i64 {
    let mut counter = 0
    let unused = 7
    let text = "" ++ "hello"
    if counter == 0 {
        return 0
        println("unreachable")
    }
    let shadow_me = 1
    if shadow_me == 1 {
        let shadow_me = 2
        return shadow_me
    }
    let old = legacy()
    println(text ++ old)
    return counter
}
)";

void write_lint_project(const FixtureDirectory& fixture) {
    fixture.write("keel.mod", ".{name: \"lintdemo\"}\n");
    fixture.write("src/main.keel", kLintMain);
    fixture.write("src/helper.keel", "package lintdemo.helper\n\npub fn ping() -> i64 { return 1 }\n");
}

void test_lint_detection_and_exit_codes(const std::string& compiler) {
    FixtureDirectory fixture;
    write_lint_project(fixture);
    const auto main = fixture.path / "src/main.keel";

    const auto human = run_lint(compiler, {main.string()});
    require(human.code == 0, "lint must treat warnings as success: " + human.err);
    for (const std::string_view expected : {"unused_imports", "unused_variables", "unused_mut",
                                            "redundant_concat", "unreachable_code",
                                            "shadowed_binding", "deprecated"}) {
        require(human.out.find(expected) != std::string::npos,
                "human lint output is missing rule " + std::string(expected) + ": " + human.out);
    }
    require(human.out.find("warning[W0102]") != std::string::npos,
            "human lint output must include W01xx rule codes");
    require(human.out.find("fixable:") != std::string::npos,
            "human lint output must mark fixable warnings");

    const auto json = run_lint(compiler, {main.string(), "--format=json"});
    require(json.code == 0, "JSON lint must keep warnings non-fatal: " + json.err);
    const auto document = JsonReader(json.out).read();
    require(document.at("error_count").number<int>().value_or(-1) == 0, "unexpected lint errors");
    const auto rules = warning_rules(json.out);
    for (const std::string_view expected : {"unused_imports", "unused_variables", "unused_mut",
                                            "redundant_concat", "unreachable_code",
                                            "shadowed_binding", "deprecated"}) {
        require(rules.contains(std::string(expected)),
                "JSON lint output is missing rule " + std::string(expected));
    }
    for (const auto& warning : document.at("warnings").items()) {
        if (warning.at("rule").text() == "unused_imports")
            require(warning.at("message").text().find("std.io") == std::string::npos,
                    "virtual std.io import must not be reported as unused");
    }

    {
        ScopedDirectory cwd(fixture.path);
        const auto tree = run_lint(compiler, {"./...", "--format=json"});
        require(tree.code == 0, "recursive lint discovery must keep warnings non-fatal: " + tree.err);
        const auto tree_document = JsonReader(tree.out).read();
        require(tree_document.at("checked").number<int>().value_or(0) == 2,
                "recursive lint discovery must find both project sources");
    }

    const auto denied = run_lint(compiler, {main.string(), "--deny-warnings"});
    require(denied.code == 1, "--deny-warnings must fail on warnings");

    const auto broken = fixture.write("src/broken.keel",
        "package lintdemo.broken\n"
        "pub fn broken() -> i64 {\n"
        "    let value: i64 = \"not an integer\"\n"
        "    return value\n"
        "}\n");
    const auto errors = run_lint(compiler, {broken.string(), "--format=json"});
    require(errors.code == 1, "lint must fail on compiler errors");
    require(errors.out.find("\"E0202\"") != std::string::npos,
            "lint JSON must expose Stage-1 compiler diagnostics");

    require(run_lint(compiler, {fixture.path / "missing.keel"}).code == 2,
            "lint must return 2 for a missing target");
    require(run_lint(compiler, {main.string(), "--bogus"}).code == 2,
            "lint must return 2 for invalid arguments");
}

void test_lint_fix(const std::string& compiler) {
    FixtureDirectory fixture;
    write_lint_project(fixture);
    const auto main = fixture.path / "src/main.keel";

    const auto fixed = run_lint(compiler, {main.string(), "--fix", "--format=json"});
    require(fixed.code == 0, "lint --fix must succeed when only warnings remain: " + fixed.err);
    const auto document = JsonReader(fixed.out).read();
    require(document.at("applied_fixes").number<int>().value_or(0) >= 4,
            "lint --fix must report every applied edit");

    const auto rewritten = read_file(main);
    require(rewritten.find("import std.math") == std::string::npos,
            "unused imports must be removed from disk");
    require(rewritten.find("import std.io") != std::string::npos,
            "virtual std.io import must survive lint --fix");
    require(rewritten.find("let mut counter") == std::string::npos,
            "unnecessary mut must be removed from disk");
    require(rewritten.find("\"\" ++") == std::string::npos,
            "redundant concatenation must be removed from disk");
    require(rewritten.find("_unused") != std::string::npos,
            "unused variables must be prefixed with an underscore");

    const auto checked = run_check(compiler, {main.string()});
    require(checked.code == 0, "auto-fixed source must still compile: " + checked.err + checked.out);

    const auto again = run_lint(compiler, {main.string(), "--format=json"});
    require(again.code == 0, "lint after --fix must still succeed: " + again.err);
    const auto rules = warning_rules(again.out);
    for (const std::string_view gone : {"unused_imports", "unused_variables", "unused_mut",
                                        "redundant_concat"}) {
        require(!rules.contains(std::string(gone)),
                "auto-fixed rule must disappear after --fix: " + std::string(gone));
    }
    require(rules.contains("unreachable_code") && rules.contains("shadowed_binding") &&
                rules.contains("deprecated"),
            "non-fixable warnings must remain after --fix");
}

void test_check_recursive_targets(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"checkdemo\"}\n");
    fixture.write("src/main.keel",
        "package checkdemo.main\n"
        "pub fn main() -> i64 { return 0 }\n");
    fixture.write("src/nested/bad.keel",
        "package checkdemo.nested.bad\n"
        "pub fn broken() -> i64 {\n"
        "    let value: i64 = \"text\"\n"
        "    return value\n"
        "}\n");

    ScopedDirectory cwd(fixture.path);
    const auto human = run_check(compiler, {"./..."});
    require(human.code == 1, "./... must fail when a nested target is broken");
    require(human.out.find("checked 2 target(s): 1 passed, 1 failed") != std::string::npos,
            "recursive check summary must count nested targets: " + human.out);

    const auto json = run_check(compiler, {"./...", "--format=json"});
    require(json.code == 1, "recursive JSON check must propagate failures");
    const auto document = JsonReader(json.out).read();
    require(document.at("checked").number<int>().value_or(0) == 2 &&
                document.at("passed").number<int>().value_or(0) == 1 &&
                document.at("failed").number<int>().value_or(0) == 1,
            "recursive JSON summary is inconsistent");

    const auto routed = keel::driver::detail::run_process(compiler, {"check", "src/..."});
    require(routed.status == 1 && routed.out.find("checked 2 target(s): 1 passed, 1 failed") !=
                std::string::npos,
            "keelc check src/... must route through the multi-target check tool: " + routed.out + routed.err);
    const auto after_separator = keel::driver::detail::run_process(
        compiler, {"check", "--", "src/main.keel", "src/nested/bad.keel"});
    require(after_separator.status == 1 &&
                after_separator.out.find("checked 2 target(s): 1 passed, 1 failed") != std::string::npos,
            "check must keep routing multiple positionals after --: " +
                after_separator.out + after_separator.err);
}

void test_check_all_targets(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"demo\"}\n");
    fixture.write("src/main.keel",
        "package demo.main\n"
        "pub fn main() -> i64 { return 0 }\n");
    fixture.write("src/lib.keel",
        "package demo\n"
        "pub fn answer() -> i64 { return 42 }\n");
    const auto extra = fixture.write("src/extra.keel",
        "package demo.extra\n"
        "pub fn broken() -> i64 {\n"
        "    let value: i64 = \"nope\"\n"
        "    return value\n"
        "}\n");
    fixture.write("tests/logic_test.keel",
        "package demo.logic_test\n"
        "pub fn check_logic() -> i64 { return 0 }\n");
    fixture.write("examples/sample.keel",
        "package demo.sample\n"
        "pub fn sample() -> i64 { return 1 }\n");

    const auto normal = keel::driver::detail::run_process(compiler, {"check", fixture.path.string()});
    require(normal.status == 0, "plain keelc check must only inspect the entry source");

    const auto all = run_check(compiler, {fixture.path.string(), "--all-targets"});
    require(all.code == 1, "--all-targets must catch the unreferenced src/extra.keel error");
    require(all.out.find("checked 5 target(s): 4 passed, 1 failed") != std::string::npos,
            "--all-targets must discover bin, lib, tests, examples, and extra src files: " + all.out);
    for (const auto& expected : {fixture.path / "src/main.keel", fixture.path / "src/lib.keel",
                                 fixture.path / "src/extra.keel", fixture.path / "tests/logic_test.keel",
                                 fixture.path / "examples/sample.keel"}) {
        require(all.out.find(canonical_path(expected)) != std::string::npos,
                "--all-targets output is missing " + expected.string());
    }
    require(all.out.find(canonical_path(extra)) != std::string::npos,
            "the unreferenced failing target must be reported");

    const auto json = run_check(compiler, {fixture.path.string(), "--all-targets", "--format=json"});
    require(json.code == 1, "--all-targets JSON must propagate the failure");
    const auto document = JsonReader(json.out).read();
    require(document.at("checked").number<int>().value_or(0) == 5 &&
                document.at("failed").number<int>().value_or(0) == 1,
            "--all-targets JSON summary is inconsistent");
}

void test_check_raw_modes(const std::string& compiler) {
    FixtureDirectory fixture;
    const auto source = fixture.write("raw.keel",
        "package raw\n"
        "pub fn main() -> i64 { return 0 }\n");

    const auto semantic = run_check(compiler, {source.string(), "--emit-sema-json"});
    require(semantic.code == 0, "--emit-sema-json must succeed");
    require(semantic.out.find("\"schema_version\"") != std::string::npos,
            "--emit-sema-json must emit the Stage-1 snapshot");

    const auto syntax = run_check(compiler, {source.string(), "--syntax-only"});
    require(syntax.code == 0, "--syntax-only must succeed for valid source");
}

void test_check_watch(const std::string& compiler) {
    FixtureDirectory fixture;
    const auto source = fixture.path / "main.keel";
    const auto added = fixture.path / "added.keel";
    fixture.write("main.keel",
        "package watch.main\n"
        "pub fn main() -> i64 {\n"
        "    let value: i64 = \"broken\"\n"
        "    return value\n"
        "}\n");

    std::thread writer([source, added] {
        std::this_thread::sleep_for(std::chrono::milliseconds(700));
        std::ofstream added_file(added, std::ios::binary | std::ios::trunc);
        added_file << "package watch.added\n"
                      "pub fn added() -> i64 { return 1 }\n";
        added_file.close();
        std::this_thread::sleep_for(std::chrono::milliseconds(1300));
        std::ofstream output(source, std::ios::binary | std::ios::trunc);
        output << "package watch.main\n"
                  "pub fn main() -> i64 {\n"
                  "    let value: i64 = 42\n"
                  "    return value\n"
                  "}\n";
    });
    const auto watched = run_check(compiler,
        {source.string(), "--watch", "--watch-cycles=3"});
    writer.join();

    require(watched.code == 0, "watch must exit 0 after the edited target becomes clean: " +
            watched.err + watched.out);
    require(watched.out.find("[watch]") != std::string::npos &&
                watched.out.find("changed:") != std::string::npos,
            "watch must delimit changed-file re-checks with a timestamp");
    require(watched.out.find("0 passed, 1 failed") != std::string::npos,
            "watch must report the initial failing check: " + watched.out);
    require(watched.out.find(canonical_path(added)) != std::string::npos,
            "watch must discover a newly created .keel file: " + watched.out);
    require(watched.out.find("checked 2 target(s): 1 passed, 1 failed") != std::string::npos &&
                watched.out.find("1 passed, 0 failed") != std::string::npos,
            "watch must re-check the discovered target and its repaired sibling: " + watched.out);
}

void test_lint_symlink_dispatch(const std::string& compiler) {
#if !defined(_WIN32)
    FixtureDirectory fixture;
    write_lint_project(fixture);
    const auto alias = fixture.path / "keel";
    std::error_code error;
    fs::create_symlink(compiler, alias, error);
    if (error) return;
    const auto result = keel::driver::detail::run_process(
        alias.string(), {"lint", (fixture.path / "src/main.keel").string()});
    require(result.status == 0, "symlinked keel binary must still dispatch lint: " +
            result.out + result.err);
#endif
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 2) {
        std::cerr << "usage: test_lint_check <path-to-keelc>\n";
        return 2;
    }
    const std::string compiler = canonical_path(argv[1]);
    try {
        test_lint_detection_and_exit_codes(compiler);
        test_lint_fix(compiler);
        test_check_recursive_targets(compiler);
        test_check_all_targets(compiler);
        test_check_raw_modes(compiler);
        test_check_watch(compiler);
        test_lint_symlink_dispatch(compiler);
    } catch (const std::exception& error) {
        std::cerr << "FAIL: " << error.what() << '\n';
        return 1;
    }
    std::cout << "PASS: lint and check end-to-end\n";
    return 0;
}
