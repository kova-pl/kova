#include "../src/driver/lint_tool.hpp"

#include "keel/common/json.hpp"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"

#include <chrono>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <memory>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#if !defined(_WIN32)
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

#ifdef __APPLE__
#include <malloc/malloc.h>
#elif defined(KEEL_TEST_WRAP_MALLOC)
extern "C" void* __real_malloc(std::size_t size);
#endif

#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_MALLOC)
static thread_local bool fail_next_malloc = false;

#ifdef __APPLE__
extern "C" void* malloc(std::size_t size) {
#else
extern "C" void* __wrap_malloc(std::size_t size) {
#endif
    if (std::exchange(fail_next_malloc, false)) return nullptr;
#ifdef __APPLE__
    return malloc_zone_malloc(malloc_default_zone(), size);
#else
    return __real_malloc(size);
#endif
}
#endif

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

class ScopedEnvironment {
public:
    ScopedEnvironment(const char* name, const std::string& value) : name_(name) {
        const auto* previous = std::getenv(name);
        present_ = previous != nullptr;
        if (previous) previous_ = previous;
#if defined(_WIN32)
        require(_putenv_s(name, value.c_str()) == 0, "could not set test environment");
#else
        require(setenv(name, value.c_str(), 1) == 0, "could not set test environment");
#endif
    }
    ~ScopedEnvironment() {
#if defined(_WIN32)
        _putenv_s(name_, previous_.c_str());
#else
        if (present_) setenv(name_, previous_.c_str(), 1);
        else unsetenv(name_);
#endif
    }
    ScopedEnvironment(const ScopedEnvironment&) = delete;
    ScopedEnvironment& operator=(const ScopedEnvironment&) = delete;

private:
    const char* name_;
    std::string previous_;
    bool present_ = false;
};

RunResult run_lint(const std::string& compiler, std::vector<std::string> arguments) {
    arguments.insert(arguments.begin(), "lint");
    const auto result = keel::driver::detail::run_process(compiler, arguments);
    return {result.status, result.out, result.err};
}

RunResult run_check(const std::string& compiler, std::vector<std::string> arguments) {
    arguments.insert(arguments.begin(), "check");
    const auto result = keel::driver::detail::run_process(compiler, arguments);
    return {result.status, result.out, result.err};
}

RunResult run_ai_context(const std::string& compiler, std::vector<std::string> arguments) {
    arguments.insert(arguments.begin(), "ai-context");
    arguments.insert(arguments.begin(), "inspect");
    const auto result = keel::driver::detail::run_process(compiler, arguments);
    return {result.status, result.out, result.err};
}

std::string canonical_path(const fs::path& path) {
    std::error_code error;
    auto result = fs::weakly_canonical(path, error);
    if (error) result = fs::absolute(path, error);
    if (error) result = path;
    return result.generic_string();
}

fs::path test_source_directory() {
    return fs::path(__FILE__).parent_path();
}

std::set<std::string> warning_rules(std::string_view json) {
    const auto document = JsonReader(json).read();
    std::set<std::string> rules;
    for (const auto& warning : document.at("warnings").items()) rules.insert(warning.at("rule").text());
    return rules;
}

const keel::sema::Json* find_named(const keel::sema::Json& document,
                                   std::string_view key,
                                   std::string_view name) {
    for (const auto& item : document.at(key).items()) {
        if (item.at("name").text() == name) return &item;
    }
    return nullptr;
}

const keel::sema::Json* find_rule(const keel::sema::Json& document,
                                  std::string_view key,
                                  std::string_view rule) {
    for (const auto& item : document.at(key).items()) {
        if (item.at("rule").text() == rule) return &item;
    }
    return nullptr;
}

bool string_array_contains(const keel::sema::Json& value,
                           std::string_view needle) {
    for (const auto& item : value.items()) {
        if (item.text().find(needle) != std::string::npos) return true;
    }
    return false;
}

const keel::sema::Json* find_warning(const keel::sema::Json& document,
                                     std::string_view rule) {
    for (const auto& warning : document.at("warnings").items()) {
        if (warning.at("rule").text() == rule) return &warning;
    }
    return nullptr;
}

std::string warning_field(std::string_view json,
                          std::string_view rule,
                          std::string_view field) {
    const auto document = JsonReader(json).read();
    const auto* warning = find_warning(document, rule);
    require(warning != nullptr, "missing warning rule " + std::string(rule));
    return warning->at(field).text();
}

constexpr std::string_view kAckMain = R"(package ackdemo.main

pub fn build_batch(items: i64) -> String {
    let mut text = ""
    let mut i = 0
    while i < items {
        text = text + "x"
        i = i + 1
    }
    return text
}
)";

void write_ack_project(const FixtureDirectory& fixture) {
    fixture.write("keel.mod", ".{name: \"ackdemo\"}\n");
    fixture.write("src/main.keel", kAckMain);
}

// Retain `++` here: test_lint_fix verifies the redundant_concat autofix,
// whose Stage-1 matcher currently keys on the literal `++` token.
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

void test_split_stdlib_import_usage(const std::string& compiler) {
    FixtureDirectory fixture;
    // Exercise fixture lookup for a compiler installed outside the source tree.
    const auto bin = fixture.path / "bin";
    fs::create_directory(bin);
    const auto relocated_compiler = (bin / fs::path(compiler).filename()).string();
    fs::copy_file(compiler, relocated_compiler);
    const auto main = fixture.write("main.keel",
        "package split_lint\n"
        "\n"
        "import std.collections.{HashMap}\n"
        "\n"
        "pub fn main() {\n"
        "    let mut counts = HashMap[String, i64].create()\n"
        "    let _inserted = counts.insert(\"a\", 1)\n"
        "    println(\"ok\")\n"
        "}\n");
    const auto result = run_lint(relocated_compiler, {main.string(), "--format=json"});
    require(result.code == 0, "split stdlib lint must succeed: " + result.err);
    require(!warning_rules(result.out).contains("unused_imports"),
            "a member re-exported from a split stdlib module must count as a used import: " + result.out);

    const auto fixtures = test_source_directory() / "fixtures";
    for (const std::string_view name : {"std_http_sse_test_demo.keel", "std_sync_col_demo.keel",
                                        "std_ux_core_demo.keel"}) {
        const auto demo = run_lint(relocated_compiler, {(fixtures / name).string(), "--format=json"});
        require(demo.code == 0, "split stdlib demo lint must succeed for " + std::string(name) + ": " + demo.err);
        require(!warning_rules(demo.out).contains("unused_imports"),
                "split stdlib imports in " + std::string(name) + " must not be reported as unused: " + demo.out);
    }

    // This fixture imports `Channel` but never references it. Only that genuine
    // unused member may survive; its package-root path must not poison the rest.
    const auto backend = run_lint(
        relocated_compiler, {(fixtures / "std_ux_backend_demo.keel").string(), "--format=json"});
    require(backend.code == 0, "split stdlib backend demo lint must succeed: " + backend.err);
    const auto backend_document = JsonReader(backend.out).read();
    size_t unused_imports = 0;
    for (const auto& warning : backend_document.at("warnings").items()) {
        if (warning.at("rule").text() == "unused_imports") {
            ++unused_imports;
            require(warning.at("message").text() == "unused import `std.sync`",
                    "backend demo must not report used split imports as unused: " + backend.out);
        }
    }
    require(unused_imports == 1, "backend demo must report one unused import: " + backend.out);
}

void test_stdlib_root_resolution(const std::string& compiler) {
    FixtureDirectory fixture;
    const ScopedEnvironment default_std("KEEL_STD_DIR", "");
    // Model a job's TMPDIR below an unrelated std tree, including both layouts.
    // These packages must neither shadow compiler std nor gain layout exemptions.
    for (const std::string package : {"os", "task"}) {
        const auto source = "package std." + package +
            "\npub struct Unrelated { borrowed: ref i64, bytes: []u8 }\n";
        fixture.write("std/" + package + "/" + package + ".keel", source);
        fixture.write("std/" + package + ".keel", source);
    }
    const auto project = fixture.path / "tmp/project";
    fs::create_directories(project);
    const ScopedDirectory working(project);
    const auto verify = [&](const std::string& executable) {
        for (const std::string package : {"os", "task"}) {
            const auto source = fixture.write("tmp/project/" + package + ".keel",
                "package std_root_test\nimport std." + package + "\npub fn main() {}\n");
            for (const auto& command : {"check", "lint"}) {
                const auto result = keel::driver::detail::run_process(
                    executable, {command, source.string(), "--format=json"});
                const auto diagnostics = result.out + result.err;
                require(diagnostics.find("E0901") == std::string::npos &&
                            diagnostics.find("E0906") == std::string::npos,
                        "compiler std." + package + " must retain layout exemptions: " + diagnostics);
                require(result.status == 0, "std." + package + " must resolve: " + diagnostics);
            }
        }
    };
    // No installed std beside this binary: use its compiled-in source root.
    const auto relocated = fixture.path / "install/bin" / fs::path(compiler).filename();
    fs::create_directories(relocated.parent_path());
    fs::copy_file(compiler, relocated);
    verify(relocated.string());

    const auto std_source = test_source_directory().parent_path() / "std";
    const auto configured = fixture.path / "configured-std";
    fs::copy(std_source, configured, fs::copy_options::recursive);
    fixture.write("configured-std/root_probe.keel",
        "package std.root_probe\n"
        "pub struct ConfiguredLayout { bytes: []u8 }\n"
        "pub fn value() -> i64 { return 42 }\n");
    {
        const ScopedEnvironment configured_std("KEEL_STD_DIR", configured.string());
        verify(relocated.string());
        const auto probe = fixture.write("tmp/project/probe.keel",
            "package configured_root_test\nimport std.root_probe\n"
            "pub fn main() -> i64 { return value() }\n");
        const auto result = run_check(relocated.string(), {probe.string()});
        require(result.code == 0, "explicit std root must resolve and retain layout exemptions: " +
                result.out + result.err);
    }
    {
        const auto checkout = fixture.path / "compiler-source";
        fixture.write("compiler-source/CMakeLists.txt", "project(keelc)\n");
        fixture.write("compiler-source/stage1/runtime_abi.keel", "package keelc_stage1\n");
        const auto entry = fixture.write("compiler-source/stage1/keelc_s1.keel",
            "package bootstrap_root_test\nimport std.collections\npub fn main() {}\n");
        fs::copy(configured, checkout / "std", fs::copy_options::recursive);
        const ScopedDirectory compiler_sources(checkout);
        const auto initial = run_check(relocated.string(), {entry.string(), "--format=json"});
        require(initial.code == 0, "compiler checkout std must retain layout exemptions: " +
                initial.out + initial.err);
        fs::remove(checkout / "std/collections/vec.keel");
        const auto deleted = run_check(relocated.string(), {entry.string(), "--format=json"});
        require(deleted.code != 0 && deleted.out.find("cannot resolve imported module `vec`") != std::string::npos,
                "a compiler checkout must not hide deleted std sources behind prebuilt std: " +
                deleted.out + deleted.err);
    }
    {
        const ScopedEnvironment missing_std("KEEL_STD_DIR", (fixture.path / "missing-std").string());
        const auto missing = run_check(relocated.string(), {(project / "os.keel").string(), "--format=json"});
        require(missing.code != 0 && missing.out.find("E0151") != std::string::npos,
                "an invalid explicit std root must not fall back to ancestor or compiler std: " +
                missing.out + missing.err);
    }
#if !defined(_WIN32)
    // Canonicalize the std directory itself, since it may link outside the install.
    fs::create_directory_symlink(std_source, fixture.path / "install/std");
    verify(relocated.string());
    fs::create_directory_symlink(configured, fixture.path / "std-alias");
    const ScopedEnvironment aliased_std("KEEL_STD_DIR", "../../std-alias/../std-alias");
    verify(relocated.string());
#endif

    const auto user = fixture.write("configured-std-extra/escape.keel",
        "package std.escape\npub struct UserLayout { borrowed: ref i64, bytes: []u8 }\n");
    const auto rejected = run_check(relocated.string(), {user.string(), "--format=json"});
    require(rejected.code != 0 && rejected.out.find("E0901") != std::string::npos &&
                rejected.out.find("E0906") != std::string::npos,
            "a std package name outside the selected root must not gain layout exemptions: " +
            rejected.out + rejected.err);
#if !defined(_WIN32)
    fs::create_symlink(user, configured / "escape.keel");
    const auto escape = fixture.write("tmp/project/escape.keel",
        "package escaped_root_test\nimport std.escape\npub fn main() {}\n");
    const auto escaped = run_check(relocated.string(), {escape.string(), "--format=json"});
    require(escaped.code != 0 && escaped.out.find("E0901") != std::string::npos &&
                escaped.out.find("E0906") != std::string::npos,
            "a symlink escaping std must not gain layout exemptions: " + escaped.out + escaped.err);
#endif
}

void test_stage1_cross_package_generic_static(const std::string& compiler) {
    const auto main = test_source_directory() / "stage1_conformance/wfix_stage1_cross_pkg_generic_static/main.keel";
    const auto result = run_check(compiler, {main.string()});
    require(result.code == 0,
            "a cross-package T::combine[U](...) call must trust the trait contract: " + result.err + result.out);
}

void test_stage1_private_static_type_access(const std::string& compiler) {
    const auto main = test_source_directory() / "stage1_conformance/wfix_stage1_private_static_types/main.keel";
    const auto result = run_check(compiler, {main.string()});
    const auto diagnostics = result.err + result.out;
    require(result.code == 1, "private types used through `::` must be rejected");
    require(diagnostics.find("E0211") != std::string::npos,
            "private static type access must report E0211: " + diagnostics);
    require(diagnostics.find("HiddenStruct") != std::string::npos &&
                diagnostics.find("HiddenEnum") != std::string::npos,
            "both a private struct method and a private enum variant must be rejected: " + diagnostics);
}

void test_stage1_generic_type_parameter_escapes(const std::string& compiler) {
    const auto source = test_source_directory() / "stage1_conformance/wfix_stage1_generic_type_parameter_escape.keel";
    const auto result = run_check(compiler, {source.string()});
    const auto diagnostics = result.err + result.out;
    require(result.code == 1, "generic type parameters must not escape through concrete expression syntax");
    std::size_t qualified_calls = 0;
    std::size_t offset = 0;
    const std::string qualified = "`T::method(...)`";
    while ((offset = diagnostics.find(qualified, offset)) != std::string::npos) {
        ++qualified_calls;
        offset += qualified.size();
    }
    require(qualified_calls >= 3,
            "T.inherent(), T.Red and T.secret() must each require a bounded static call: " + diagnostics);
    require(diagnostics.find("cannot be constructed with a struct literal") != std::string::npos,
            "T { ... } must be rejected for a generic type parameter: " + diagnostics);
    require(diagnostics.find("E0101") == std::string::npos &&
            diagnostics.find("E0831") == std::string::npos,
            "type-parameter escapes must not produce secondary parse errors: " + diagnostics);
}

void test_stage1_with_err_suspend_transitive(const std::string& compiler) {
    const auto tests = test_source_directory();

    const auto transitive = run_check(
        compiler, {(tests / "stage1_conformance/wfix_stage1_with_err_suspend_helpers.keel").string()});
    const auto diagnostics = transitive.err + transitive.out;
    require(transitive.code == 1,
            "suspension reachable through helpers or methods must be rejected inside with (err: ...)");
    for (const std::string_view callee : {"helper_yield", "helper_channel", "helper_reactor",
                                          "helper_select", "send", "sleep_ns"}) {
        require(diagnostics.find("suspendable function `" + std::string(callee) + "`") != std::string::npos,
                std::string(callee) + " must be reported as reachable suspension: " + diagnostics);
    }

    const auto direct_select = run_check(
        compiler, {(tests / "stage1_conformance/wfix_stage1_with_err_direct_select.keel").string()});
    const auto select_diagnostics = direct_select.err + direct_select.out;
    require(direct_select.code == 1 && select_diagnostics.find("cannot use `select`") != std::string::npos,
            "a direct select inside with (err: ...) must report E0220: " + select_diagnostics);

    const auto pure = run_check(
        compiler, {(tests / "stage1_conformance/wfix_stage1_with_err_pure_helpers.keel").string()});
    require(pure.code == 0,
            "pure helpers and println must remain valid inside with (err: ...): " + pure.err + pure.out);

    const auto managers = run_check(compiler, {(tests / "fixtures/custom_managers_demo.keel").string()});
    require(managers.code == 0,
            "manager calls used by custom_managers_demo must not be treated as coroutine suspension: " +
                managers.err + managers.out);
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

void test_finding_ids_and_inline_allow(const std::string& compiler) {
    FixtureDirectory fixture;
    write_ack_project(fixture);
    const auto main = fixture.path / "src/main.keel";

    const auto initial = run_lint(compiler, {main.string(), "--format=json"});
    require(initial.code == 0, "tail-latency lint must be a non-fatal warning: " + initial.err);
    const auto initial_document = JsonReader(initial.out).read();
    const auto* tail = find_warning(initial_document, "W_TAIL_ALLOC_IN_LOOP");
    require(tail != nullptr, "expected W_TAIL_ALLOC_IN_LOOP: " + initial.out);
    const auto finding_id = tail->at("finding_id").text();
    require(finding_id.size() == 12, "finding ids must be 12 hex characters");
    require(tail->at("symbol").text() == "build_batch", "finding must be anchored to its function");
    require(tail->at("category").text() == "tail_latency", "tail finding category is wrong");
    require(tail->at("ack_status").text() == "unacked", "new tail finding must be unacked");
    require(tail->at("ack_command").text().find(finding_id) != std::string::npos,
            "ack_command must contain the stable finding id");
    require(tail->at("ai_hint").text().find("with (mem: arena)") != std::string::npos,
            "tail finding must carry the arena hint");

    fixture.write("src/main.keel",
        "package ackdemo.main\n"
        "\n"
        "// inserted comment that must not invalidate a confirmation\n"
        "\n"
        "pub fn build_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"x\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n");
    const auto shifted = run_lint(compiler, {main.string(), "--format=json"});
    require(shifted.code == 0, "shifted lint must still run: " + shifted.err);
    const auto shifted_document = JsonReader(shifted.out).read();
    const auto* shifted_tail = find_warning(shifted_document, "W_TAIL_ALLOC_IN_LOOP");
    require(shifted_tail != nullptr, "shifted source must still report the tail finding");
    require(shifted_tail->at("finding_id").text() == finding_id,
            "finding id must survive inserting blank/comment lines above the function");
    require(shifted_tail->at("line").number<int>().value_or(0) >
                tail->at("line").number<int>().value_or(0),
            "the shifted finding must report its new line number");

    fixture.write("src/main.keel",
        "package ackdemo.main\n"
        "\n"
        "@allow(W_TAIL_ALLOC_IN_LOOP, reason: \"cold path bounded to eight items\")\n"
        "pub fn build_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"x\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n");
    const auto allowed = run_lint(compiler, {main.string(), "--format=json"});
    require(allowed.code == 0, "reasoned @allow must suppress the warning cleanly: " + allowed.err);
    const auto allowed_document = JsonReader(allowed.out).read();
    require(allowed_document.at("warning_count").number<int>().value_or(-1) == 0,
            "reasoned @allow must leave no visible warnings: " + allowed.out);
    require(allowed_document.at("acked_count").number<int>().value_or(0) == 1,
            "reasoned @allow must count as an inline acknowledgement");
    require(!warning_rules(allowed.out).contains("W_TAIL_ALLOC_IN_LOOP"),
            "reasoned @allow must keep the tail warning out of the default warning list");
    const auto allowed_denied = run_lint(compiler, {main.string(), "--deny-warnings"});
    require(allowed_denied.code == 0, "inline-acked warnings must not fail --deny-warnings");

    fixture.write("src/main.keel",
        "package ackdemo.main\n"
        "\n"
        "@allow(W_TAIL_ALLOC_IN_LOOP)\n"
        "pub fn build_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"x\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n");
    const auto bare = run_lint(compiler, {main.string(), "--format=json"});
    require(bare.code == 0, "bare @allow must remain a warning, not a hard error: " + bare.err);
    const auto bare_rules = warning_rules(bare.out);
    require(bare_rules.contains("W_ALLOW_MISSING_REASON"),
            "bare @allow must emit W_ALLOW_MISSING_REASON: " + bare.out);
    require(bare_rules.contains("W_TAIL_ALLOC_IN_LOOP"),
            "bare @allow must not suppress the underlying warning: " + bare.out);
    const auto bare_denied = run_lint(compiler, {main.string(), "--deny-warnings"});
    require(bare_denied.code == 1, "bare @allow findings must still fail --deny-warnings");
}

void test_baseline_ack_workflow(const std::string& compiler) {
    FixtureDirectory fixture;
    write_ack_project(fixture);
    const auto main = fixture.path / "src/main.keel";
    const auto baseline_path = fixture.path / "keel.baseline.json";

    const auto initial = run_lint(compiler, {main.string(), "--format=json"});
    const auto id = warning_field(initial.out, "W_TAIL_ALLOC_IN_LOOP", "finding_id");
    require(!id.empty(), "initial tail finding must have an id");

    const auto acked = run_lint(compiler, {main.string(), "--ack", id,
                                           "--reason", "reviewed safe", "--format=json"});
    require(acked.code == 0, "keelc lint --ack must succeed: " + acked.err);
    const auto acked_document = JsonReader(acked.out).read();
    require(acked_document.at("acked_count").number<int>().value_or(0) == 1,
            "ack must report one acknowledged finding: " + acked.out);
    require(acked_document.at("warning_count").number<int>().value_or(-1) == 0,
            "acked findings must leave the default warning list: " + acked.out);
    require(fs::is_regular_file(baseline_path), "ack must create keel.baseline.json");
    const auto baseline_text = read_file(baseline_path);
    const auto ledger = JsonReader(baseline_text).read();
    require(ledger.at("schema_version").number<int>().value_or(0) == 1,
            "baseline schema_version must be 1");
    const auto& entries = ledger.at("entries").items();
    require(entries.size() == 1, "baseline must contain exactly one entry");
    require(entries.front().at("id").text() == id, "baseline entry must keep the finding id");
    require(entries.front().at("rule").text() == "W_TAIL_ALLOC_IN_LOOP",
            "baseline entry must record the rule");
    require(entries.front().at("file").text() == "src/main.keel",
            "baseline entry must record the project-relative file");
    require(entries.front().at("symbol").text() == "build_batch",
            "baseline entry must record the enclosing symbol");
    require(entries.front().at("status").text() == "confirmed_ok",
            "baseline entry status must be confirmed_ok");
    require(entries.front().at("reason").text() == "reviewed safe",
            "baseline entry must keep the confirmation reason");
    require(entries.front().at("confirmed_at").text().size() == 10,
            "baseline entry must record a YYYY-MM-DD date");

    const auto denied = run_lint(compiler, {main.string(), "--deny-warnings", "--format=json"});
    require(denied.code == 0, "baseline-acked findings must not fail --deny-warnings: " + denied.err);
    const auto denied_document = JsonReader(denied.out).read();
    require(denied_document.at("warning_count").number<int>().value_or(-1) == 0,
            "deny-warnings must not display acked findings by default");
    require(denied_document.at("acked_count").number<int>().value_or(0) == 1,
            "deny-warnings must still count the baseline acknowledgement");

    const auto shown = run_lint(compiler, {main.string(), "--show-acked", "--format=json"});
    require(shown.code == 0, "--show-acked must succeed: " + shown.err);
    const auto shown_document = JsonReader(shown.out).read();
    const auto* shown_warning = find_warning(shown_document, "W_TAIL_ALLOC_IN_LOOP");
    require(shown_warning != nullptr, "--show-acked must include acked warnings");
    require(shown_warning->at("ack_status").text() == "acked_baseline",
            "--show-acked must report acked_baseline");
    require(shown_warning->at("ack_reason").text() == "reviewed safe",
            "--show-acked must report the baseline reason");

    fixture.write("src/main.keel",
        "package ackdemo.main\n"
        "\n"
        "pub fn build_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"x\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n"
        "\n"
        "pub fn second_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"y\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n");
    const auto regressed = run_lint(compiler, {main.string(), "--deny-warnings", "--format=json"});
    require(regressed.code == 1, "a new unacked warning must fail --deny-warnings");
    const auto regressed_document = JsonReader(regressed.out).read();
    require(regressed_document.at("acked_count").number<int>().value_or(0) == 1,
            "adding a new warning must not disturb the existing baseline entry");
    require(regressed_document.at("warning_count").number<int>().value_or(0) == 1,
            "only the new unacked warning should be visible");
    const auto* new_tail = find_warning(regressed_document, "W_TAIL_ALLOC_IN_LOOP");
    require(new_tail != nullptr && new_tail->at("finding_id").text() != id,
            "the new warning must have its own finding id");
}

void test_baseline_stale_prune(const std::string& compiler) {
    FixtureDirectory fixture;
    write_ack_project(fixture);
    const auto main = fixture.path / "src/main.keel";
    const auto baseline_path = fixture.path / "keel.baseline.json";

    const auto initial = run_lint(compiler, {main.string(), "--format=json"});
    const auto id = warning_field(initial.out, "W_TAIL_ALLOC_IN_LOOP", "finding_id");
    require(run_lint(compiler, {main.string(), "--ack", id, "--reason", "reviewed safe"}).code == 0,
            "initial acknowledgement must succeed");

    fixture.write("src/main.keel",
        "package ackdemo.main\n"
        "\n"
        "pub fn build_batch(items: i64) -> i64 {\n"
        "    return items\n"
        "}\n");
    const auto stale = run_lint(compiler, {main.string(), "--show-acked", "--format=json"});
    require(stale.code == 0, "stale baseline detection must be non-fatal: " + stale.err);
    const auto stale_document = JsonReader(stale.out).read();
    require(stale_document.at("stale_baseline_count").number<int>().value_or(0) == 1,
            "removing the underlying code must make the baseline entry stale");
    require(warning_rules(stale.out).contains("W_STALE_BASELINE_ENTRY"),
            "stale baseline entries must be reported with W_STALE_BASELINE_ENTRY");

    const auto pruned = run_lint(compiler, {main.string(), "--update-baseline", "--format=json"});
    require(pruned.code == 0, "--update-baseline must prune cleanly: " + pruned.err);
    const auto pruned_document = JsonReader(pruned.out).read();
    require(pruned_document.at("stale_baseline_count").number<int>().value_or(-1) == 0,
            "pruning must clear the stale baseline count");
    const auto baseline_text = read_file(baseline_path);
    const auto ledger = JsonReader(baseline_text).read();
    require(ledger.at("entries").items().empty(), "pruned baseline must contain no stale entries");
}

constexpr std::string_view kScopedTail = R"(package scoped.%s

pub fn build_batch(items: i64) -> String {
    let mut text = ""
    let mut i = 0
    while i < items {
        text = text + "x"
        i = i + 1
    }
    return text
}
)";

std::string scoped_source(std::string_view name) {
    auto text = std::string(kScopedTail);
    const auto marker = text.find("%s");
    if (marker != std::string::npos) text.replace(marker, 2, name);
    return text;
}

void test_baseline_update_is_scoped(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"scoped\"}\n");
    const auto first = fixture.write("src/a.keel", scoped_source("a"));
    const auto second = fixture.write("src/b.keel", scoped_source("b"));
    const auto baseline_path = fixture.path / "keel.baseline.json";

    const auto first_lint = run_lint(compiler, {first.string(), "--format=json"});
    const auto second_lint = run_lint(compiler, {second.string(), "--format=json"});
    const auto first_id = warning_field(first_lint.out, "W_TAIL_ALLOC_IN_LOOP", "finding_id");
    const auto second_id = warning_field(second_lint.out, "W_TAIL_ALLOC_IN_LOOP", "finding_id");
    require(!first_id.empty() && !second_id.empty() && first_id != second_id,
            "scoped baseline fixtures need distinct findings");
    require(run_lint(compiler, {first.string(), "--ack", first_id,
                                "--reason", "first reviewed"}).code == 0,
            "acknowledging a.keel must succeed");
    require(run_lint(compiler, {second.string(), "--ack", second_id,
                                "--reason", "second reviewed"}).code == 0,
            "acknowledging b.keel must succeed");

    const auto updated = run_lint(compiler, {first.string(), "--update-baseline", "--format=json"});
    require(updated.code == 0, "--update-baseline must succeed: " + updated.err);
    const auto updated_document = JsonReader(updated.out).read();
    require(updated_document.at("stale_baseline_count").number<int>().value_or(-1) == 0,
            "linting a.keel must not report b.keel's baseline as stale");
    require(!warning_rules(updated.out).contains("W_STALE_BASELINE_ENTRY"),
            "scoped update must not emit W_STALE_BASELINE_ENTRY for b.keel");

    const auto ledger = JsonReader(read_file(baseline_path)).read();
    bool kept_first = false;
    bool kept_second = false;
    for (const auto& entry : ledger.at("entries").items()) {
        if (entry.at("id").text() == first_id) {
            kept_first = true;
            require(entry.at("file").text() == "src/a.keel",
                    "a.keel entry must stay scoped to src/a.keel");
        }
        if (entry.at("id").text() == second_id) {
            kept_second = true;
            require(entry.at("file").text() == "src/b.keel",
                    "b.keel entry must stay scoped to src/b.keel");
        }
    }
    require(kept_first && kept_second,
            "linting a.keel --update-baseline must preserve b.keel entries");
}

void test_lint_does_not_mutate_source(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"readonly\"}\n");
    const auto main = fixture.write("src/main.keel",
        "package readonly.main\n"
        "\n"
        "@allow(W_TAIL_ALLOC_IN_LOOP, reason: \"bounded cold path\")\n"
        "pub fn build_batch(items: i64) -> String {\n"
        "    let mut text = \"\"\n"
        "    let mut i = 0\n"
        "    while i < items {\n"
        "        text = text + \"x\"\n"
        "        i = i + 1\n"
        "    }\n"
        "    return text\n"
        "}\n");
    const auto before_content = read_file(main);
    const auto before_time = fs::last_write_time(main);
#if !defined(_WIN32)
    struct stat before_stat {};
    require(::stat(main.c_str(), &before_stat) == 0, "could not stat lint fixture");
#endif

    const auto linted = run_lint(compiler, {main.string(), "--format=json"});
    require(linted.code == 0, "read-only lint must succeed: " + linted.err);
    require(read_file(main) == before_content, "lint must not rewrite user source");
    require(fs::last_write_time(main) == before_time, "lint must not touch source mtime");
#if !defined(_WIN32)
    struct stat after_stat {};
    require(::stat(main.c_str(), &after_stat) == 0, "could not restat lint fixture");
    require(before_stat.st_ino == after_stat.st_ino,
            "lint must not replace the user source inode");
#endif
}

void test_bare_anyerror_erasure(const std::string& compiler) {
    const auto source = test_source_directory() / "issues/071_err_tree/boundary.keel";
    const auto linted = run_lint(compiler, {source.string(), "--ai-hints", "--format=json"});
    require(linted.code == 0, "bare erasure must be a nonfatal AI hint: " + linted.err + linted.out);
    const auto document = JsonReader(linted.out).read();
    int count = 0;
    for (const auto& warning : document.at("warnings").items()) {
        if (warning.at("rule").text() != "bare_anyerror_erasure") continue;
        ++count;
        require(warning.at("code").text() == "W0111" && warning.at("symbol").text().ends_with("bare"),
                "the finding must identify only the public package boundary: " + linted.out);
        require(warning.at("ai_hint").text().find(".context_coded(") != std::string::npos,
                "the finding must describe how to attach context");
    }
    require(count == 1, "one boundary should erase a foreign error without context: " + linted.out);

    const auto ordinary = run_lint(compiler, {source.string(), "--format=json"});
    require(ordinary.code == 0 && !warning_rules(ordinary.out).contains("bare_anyerror_erasure"),
            "bare erasure should stay silent without --ai-hints: " + ordinary.err + ordinary.out);
}

void test_ai_hints_and_hard_error_immunity(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"aidemo\"}\n");
    const auto leaf = fixture.write("src/leaf.keel",
        "package aidemo.leaf\n"
        "\n"
        "pub fn add(left: i64, right: i64) -> i64 {\n"
        "    return left + right\n"
        "}\n");
    const auto hinted = run_lint(compiler, {leaf.string(), "--ai-hints", "--format=json"});
    require(hinted.code == 0, "--ai-hints must keep hints non-fatal: " + hinted.err);
    const auto hinted_document = JsonReader(hinted.out).read();
    const auto* pure = find_warning(hinted_document, "W_MISSING_PURE_CANDIDATE");
    const auto* no_alloc = find_warning(hinted_document, "W_MISSING_NO_ALLOC_CANDIDATE");
    require(pure != nullptr, "--ai-hints must report W_MISSING_PURE_CANDIDATE");
    require(no_alloc != nullptr, "--ai-hints must report W_MISSING_NO_ALLOC_CANDIDATE");
    for (const auto* warning : {pure, no_alloc}) {
        require(warning->at("category").text() == "ai_optimization",
                "AI candidate category must be ai_optimization");
        require(!warning->at("ai_hint").text().empty(),
                "AI candidate must carry a rich ai_hint");
        require(!warning->at("suggested_annotation").text().empty(),
                "AI candidate must carry a suggested_annotation");
        require(warning->at("ack_command").text().find(warning->at("finding_id").text()) !=
                    std::string::npos,
                "AI candidate ack_command must contain its finding id");
    }
    require(pure->at("suggested_annotation").text() == "@pure",
            "pure candidate must suggest @pure");
    require(no_alloc->at("suggested_annotation").text() == "@no_alloc",
            "no_alloc candidate must suggest @no_alloc");
    require(warning_rules(hinted.out).contains("W_MISSING_PURE_CANDIDATE"),
            "AI hints must be visible when requested");

    const auto silent = run_lint(compiler, {leaf.string(), "--format=json"});
    require(!warning_rules(silent.out).contains("W_MISSING_PURE_CANDIDATE") &&
                !warning_rules(silent.out).contains("W_MISSING_NO_ALLOC_CANDIDATE"),
            "optimization candidates must stay silent without --ai-hints");

    const auto broken = fixture.write("src/broken.keel",
        "package aidemo.broken\n"
        "\n"
        "@allow(W_TAIL_ALLOC_IN_LOOP, reason: \"attempt to hide a hard error\")\n"
        "pub fn broken() -> i64 {\n"
        "    let value: i64 = \"not an integer\"\n"
        "    return value\n"
        "}\n");
    const auto errors = run_lint(compiler, {broken.string(), "--format=json"});
    require(errors.code == 1, "hard errors must fail even when wrapped in @allow");
    const auto error_document = JsonReader(errors.out).read();
    require(error_document.at("error_count").number<int>().value_or(0) >= 1,
            "hard errors must remain in the error list");
    require(errors.out.find("\"E0202\"") != std::string::npos,
            "@allow must never suppress a hard E* diagnostic");

    fixture.write("keel.baseline.json",
        "{\n"
        "  \"schema_version\": 1,\n"
        "  \"entries\": [\n"
        "    {\n"
        "      \"id\": \"000000000001\",\n"
        "      \"rule\": \"E0202\",\n"
        "      \"file\": \"src/broken.keel\",\n"
        "      \"symbol\": \"broken\",\n"
        "      \"status\": \"confirmed_ok\",\n"
        "      \"reason\": \"attempt to hide a hard error\",\n"
        "      \"confirmed_at\": \"2026-11-26\"\n"
        "    }\n"
        "  ]\n"
        "}\n");
    const auto baseline_errors = run_lint(compiler, {broken.string(), "--format=json"});
    require(baseline_errors.code == 1,
            "a baseline entry must never suppress a hard error");
    require(baseline_errors.out.find("\"E0202\"") != std::string::npos,
            "hard E* diagnostics must survive baseline matching");
}

constexpr std::string_view kAiContextMain = R"(package demo.ai

import std.math
import std.mem

const REQUEST: Key[i64] = Key[i64] {}

struct Small {
    x: i64,
}

struct BigPayload {
    a: i64,
    b: i64,
    c: i64,
    d: i64,
    e: i64,
    f: i64,
    g: i64,
    h: i64,
    i: i64,
}

pub fn compute(input: BigPayload) -> i64 {
    let slot = context.get(REQUEST) ?? 0
    let arena = ArenaMgr.create(4096)
    defer arena.destroy()
    with (mem: arena) {
        let item = new Small { x: slot }
        assert_eq(item.x, slot)
    }
    return helper(input)
}

@pure
fn helper(payload: BigPayload) -> i64 {
    return payload.a
}

pub fn main() -> i64 {
    return 0
}
)";

void test_inspect_ai_context_json(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"demo\"}\n");
    const auto main = fixture.write("src/main.keel", kAiContextMain);

    const auto result = run_ai_context(compiler, {main.string(), "--format=json"});
    require(result.code == 0, "inspect ai-context must succeed: " + result.err + result.out);
    const auto document = JsonReader(result.out).read();
    require(document.at("schema_version").number<int>().value_or(0) == 1,
            "ai-context schema_version must be 1");
    require(document.at("command").text() == "inspect.ai-context",
            "ai-context command name is wrong");
    require(document.at("file").text().find("main.keel") != std::string::npos,
            "ai-context must report the inspected file");
    require(document.at("package").text() == "demo.ai",
            "ai-context must report the Stage-1 package");
    require(string_array_contains(document.at("imports"), "std.math"),
            "ai-context must report Stage-1 imports");

    const auto& symbols = document.at("symbols");
    require(symbols.items().size() >= 4, "ai-context must list file symbols");
    const auto* big = find_named(document, "symbols", "BigPayload");
    const auto* compute = find_named(document, "symbols", "compute");
    const auto* helper = find_named(document, "symbols", "helper");
    require(big != nullptr && compute != nullptr && helper != nullptr,
            "ai-context must list BigPayload, compute, and helper");
    require(big->at("kind").text() == "struct", "BigPayload must stay a struct symbol");
    require(big->at("estimated_bytes").number<int>().value_or(0) == 72,
            "ai-context must estimate BigPayload at 72 bytes");
    require(string_array_contains(helper->at("annotations"), "@pure"),
            "ai-context must expose function annotations");
    require(string_array_contains(compute->at("context_slots_touched"), "context.REQUEST"),
            "ai-context must detect context slots");
    require(string_array_contains(compute->at("context_slots_touched"), "with(mem: arena)"),
            "ai-context must detect with(...) slots");
    require(string_array_contains(compute->at("calls"), "helper"),
            "ai-context must expose direct callees");
    bool saw_managed_allocation = false;
    for (const auto& site : compute->at("allocation_sites").items()) {
        if (site.at("kind").text() == "new") saw_managed_allocation = true;
    }
    require(saw_managed_allocation, "ai-context must report managed allocation sites");
    require(!document.at("call_graph").items().empty() &&
                !document.at("context_uses").items().empty() &&
                !document.at("mgr_graph").at("nodes").items().empty(),
            "ai-context must forward Stage-1 call, context and manager records");
    require(string_array_contains(big->at("callers"), "compute") &&
                string_array_contains(big->at("callers"), "helper"),
            "ai-context must expose in-file callers");

    const auto* large = find_rule(document, "findings", "W_LARGE_VALUE_COPY");
    require(large != nullptr, "ai-context findings must include W_LARGE_VALUE_COPY");
    require(large->at("category").text() == "tail_latency",
            "large value findings must be tail_latency");
    require(large->at("finding_id").text().size() == 12,
            "ai-context findings need stable finding ids");
    require(large->at("ai_hint").text().find("72") != std::string::npos,
            "large value ai_hint must include the estimated byte size");
    require(large->at("ack_command").text().find(large->at("finding_id").text()) !=
                std::string::npos,
            "ai-context findings need an ack command");
    require(large->at("suggested_annotation").text() == "ref",
            "large value findings should suggest a reference parameter");
    require(document.at("acked_findings_count").number<int>().value_or(-1) == 0,
            "fresh ai-context must report zero acked findings");
    require(!document.at("summary").at("module_boundaries").items().empty(),
            "ai-context summary must describe module boundaries");
    require(!document.at("summary").at("tail_latency_risks").items().empty(),
            "ai-context summary must list tail-latency risks");

    const auto filtered = run_ai_context(
        compiler, {main.string(), "--symbol", "compute", "--format=json"});
    require(filtered.code == 0, "ai-context --symbol must succeed: " + filtered.err);
    const auto filtered_document = JsonReader(filtered.out).read();
    require(filtered_document.at("symbols").items().size() == 1,
            "ai-context --symbol must filter to one symbol");
    require(filtered_document.at("symbols").items().front().at("name").text() == "compute",
            "ai-context --symbol must keep the requested symbol");

    const auto human = run_ai_context(compiler, {main.string()});
    require(human.code == 0, "ai-context human output must succeed: " + human.err);
    require(human.out.find("package: demo.ai") != std::string::npos &&
                human.out.find("compute") != std::string::npos &&
                human.out.find("findings:") != std::string::npos,
            "ai-context human output must stay concise and informative: " + human.out);

    const auto finding_id = large->at("finding_id").text();
    (void)run_lint(compiler, {main.string(), "--ack", finding_id,
                              "--reason", "cold admin path"});
    require(fs::is_regular_file(fixture.path / "keel.baseline.json"),
            "acking an ai-context finding must create keel.baseline.json");
    const auto after_ack = run_ai_context(compiler, {main.string(), "--format=json"});
    require(after_ack.code == 0, "ai-context after ack must succeed: " + after_ack.err);
    const auto after_document = JsonReader(after_ack.out).read();
    require(after_document.at("acked_findings_count").number<int>().value_or(0) >= 1,
            "ai-context must count findings acknowledged through keel.baseline.json");
}

void test_ai_context_ack_argv_quotes_paths(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"spacedemo\"}\n");
    const auto main = fixture.write("dir with spaces/main.keel", R"(package spacedemo.main

struct WidePayload {
    a: i64,
    b: i64,
    c: i64,
    d: i64,
    e: i64,
    f: i64,
    g: i64,
    h: i64,
    i: i64,
}

pub fn consume(payload: WidePayload) -> i64 {
    return payload.a
}

pub fn main() -> i64 {
    return 0
}
)");
    const auto result = run_ai_context(compiler, {main.string(), "--format=json"});
    require(result.code == 0, "ai-context with a spaced path must succeed: " + result.err + result.out);
    const auto document = JsonReader(result.out).read();
    const auto* finding = find_rule(document, "findings", "W_LARGE_VALUE_COPY");
    require(finding != nullptr, "spaced fixture must report a large value finding");
    const auto& argv = finding->at("ack_argv");
    require(argv.items().size() >= 7, "ai-context findings must expose a structured ack argv");
    require(argv.items()[0].text() == "keelc" && argv.items()[1].text() == "lint",
            "ack argv must start with `keelc lint`");
    const auto file_argument = argv.items()[2].text();
    require(file_argument.find("dir with spaces") != std::string::npos,
            "ack argv must keep the spaced path as one argument");
    require(argv.items()[3].text() == "--ack" &&
                argv.items()[4].text() == finding->at("finding_id").text(),
            "ack argv must carry the finding id");
    require(finding->at("ack_command").text().find("'" + file_argument + "'") !=
                std::string::npos,
            "ack command text must shell-quote paths containing spaces");

    const auto human = run_ai_context(compiler, {main.string()});
    require(human.code == 0, "human ai-context must succeed: " + human.err);
    require(human.out.find("ack: ") != std::string::npos &&
                human.out.find("'" + file_argument + "'") != std::string::npos,
            "human ai-context ack command must quote the spaced path: " + human.out);
}

constexpr std::string_view kLargeValueMain = R"(package demo.large

struct Huge {
    a: i64,
    b: i64,
    c: i64,
    d: i64,
    e: i64,
    f: i64,
    g: i64,
    h: i64,
    i: i64,
}

pub fn consume(payload: Huge) -> i64 {
    return payload.a
}

pub fn main() -> i64 {
    return 0
}
)";

void test_large_value_copy_lint(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"large\"}\n");
    const auto main = fixture.write("src/main.keel", kLargeValueMain);

    const auto initial = run_lint(compiler, {main.string(), "--format=json"});
    require(initial.code == 0, "large value copy must be a non-fatal warning: " + initial.err);
    const auto document = JsonReader(initial.out).read();
    const auto* large = find_warning(document, "W_LARGE_VALUE_COPY");
    require(large != nullptr, "expected W_LARGE_VALUE_COPY: " + initial.out);
    require(large->at("message").text().find("72") != std::string::npos,
            "W_LARGE_VALUE_COPY message must include the exact byte size");
    require(large->at("ai_hint").text().find("72") != std::string::npos,
            "W_LARGE_VALUE_COPY ai_hint must include the exact byte size");
    require(large->at("category").text() == "tail_latency",
            "W_LARGE_VALUE_COPY must be a tail-latency finding");

    fixture.write("src/main.keel",
        "package demo.large\n"
        "\n"
        "struct Huge {\n"
        "    a: i64,\n"
        "    b: i64,\n"
        "    c: i64,\n"
        "    d: i64,\n"
        "    e: i64,\n"
        "    f: i64,\n"
        "    g: i64,\n"
        "    h: i64,\n"
        "    i: i64,\n"
        "}\n"
        "\n"
        "@allow(W_LARGE_VALUE_COPY, reason: \"cold admin path\")\n"
        "pub fn consume(payload: Huge) -> i64 {\n"
        "    return payload.a\n"
        "}\n"
        "\n"
        "pub fn main() -> i64 {\n"
        "    return 0\n"
        "}\n");
    const auto allowed = run_lint(compiler, {main.string(), "--format=json"});
    require(allowed.code == 0, "reasoned @allow must silence large value copies: " + allowed.err);
    const auto allowed_document = JsonReader(allowed.out).read();
    require(!warning_rules(allowed.out).contains("W_LARGE_VALUE_COPY"),
            "reasoned @allow must remove W_LARGE_VALUE_COPY from visible warnings");
    require(allowed_document.at("warning_count").number<int>().value_or(-1) == 0,
            "reasoned @allow must leave no visible large-value warning");
    require(allowed_document.at("acked_count").number<int>().value_or(0) == 1,
            "reasoned @allow must count as an inline acknowledgement");
}

void test_annotation_driven_lints(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"annotated\"}\n");
    const auto alloc = fixture.write("src/alloc.keel",
        "package demo.alloc\n"
        "\n"
        "import std.collections\n"
        "\n"
        "@no_alloc\n"
        "pub fn fast() -> i64 {\n"
        "    let values = Vec[i64].new()\n"
        "    return 0\n"
        "}\n");
    const auto alloc_result = run_lint(compiler, {alloc.string(), "--format=json"});
    const auto alloc_document = JsonReader(alloc_result.out).read();
    const auto* alloc_warning = find_warning(alloc_document, "W_ALLOC_IN_NO_ALLOC");
    require(alloc_warning != nullptr,
            "expected W_ALLOC_IN_NO_ALLOC inside an @no_alloc function: " + alloc_result.out);
    require(alloc_warning->at("category").text() == "tail_latency",
            "allocation in @no_alloc must be a tail_latency finding");
    require(alloc_warning->at("suggested_annotation").text() == "@no_alloc",
            "allocation finding must suggest keeping @no_alloc");

    const auto suspend = fixture.write("src/suspend.keel",
        "package demo.suspend\n"
        "\n"
        "import std.sync\n"
        "\n"
        "@no_suspend\n"
        "pub fn wait(channel: Channel) -> i64 {\n"
        "    let value = channel.recv()\n"
        "    return value\n"
        "}\n");
    const auto suspend_result = run_lint(compiler, {suspend.string(), "--format=json"});
    const auto suspend_document = JsonReader(suspend_result.out).read();
    const auto* suspend_warning = find_warning(suspend_document, "W_SUSPEND_IN_NO_SUSPEND");
    require(suspend_warning != nullptr,
            "expected W_SUSPEND_IN_NO_SUSPEND inside @no_suspend: " + suspend_result.out);
    require(suspend_warning->at("category").text() == "tail_latency",
            "suspend in @no_suspend must be a tail_latency finding");
    require(suspend_warning->at("suggested_annotation").text() == "@no_suspend",
            "suspend finding must suggest keeping @no_suspend");

    const auto quiet = fixture.write("src/query.keel",
        "package demo.query\n"
        "\n"
        "@no_suspend\n"
        "pub fn query(value: i64) -> i64 {\n"
        "    return value * 2\n"
        "}\n"
        "\n"
        "@no_suspend\n"
        "pub fn caller(value: i64) -> i64 {\n"
        "    return query(value)\n"
        "}\n");
    const auto quiet_result = run_lint(compiler, {quiet.string(), "--format=json"});
    const auto quiet_document = JsonReader(quiet_result.out).read();
    require(find_warning(quiet_document, "W_SUSPEND_IN_NO_SUSPEND") == nullptr,
            "a @no_suspend callee named like a suspendable operation must not be flagged: " +
                quiet_result.out);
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

void test_check_explicit_targets(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"checkdemo\"}\n");
    const auto first = fixture.write("sub/a.keel",
        "package checkdemo.a\n"
        "pub fn a() -> i64 { let unused: i64 = 42; return 0 }\n");
    const auto second = fixture.write("sub/b.keel",
        "package checkdemo.b\n"
        "pub fn b() -> i64 { return 1 }\n");
    fixture.write("other/bad.keel",
        "package checkdemo.bad\n"
        "pub fn broken() -> i64 { return \"text\" }\n");

    ScopedDirectory cwd(fixture.path);
    for (const auto& inputs : {std::vector<std::string>{"sub"}, {"sub/a.keel", "sub/b.keel"}}) {
        const auto human = run_check(compiler, inputs);
        require(human.code == 0 &&
                    human.out.find("checked 2 target(s): 2 passed, 0 failed") != std::string::npos &&
                    human.out.find("checking sub/a.keel\n") != std::string::npos &&
                    human.out.find("checking sub/b.keel\n") != std::string::npos,
                "check must run only the requested targets: " + human.out + human.err);
    }

    const auto json = run_check(compiler, {"sub", "--format=json"});
    require(json.code == 0, "JSON check must ignore the broken sibling: " + json.out + json.err);
    const auto document = JsonReader(json.out).read();
    require(document.at("schema_version").number<int>() == 1 &&
                document.at("command").text() == "check" &&
                document.at("checked").number<int>() == 2 &&
                document.at("passed").number<int>() == 2 &&
                document.at("failed").number<int>() == 0,
            "JSON check must report its schema, command, and target counts: " + json.out);
    const auto& targets = document.at("targets").items();
    require(targets.size() == 2 && targets[0].at("path").text() == canonical_path(first) &&
                targets[1].at("path").text() == canonical_path(second),
            "JSON check must report both requested targets: " + json.out);
    for (const auto& target : targets) {
        require(target.at("status").text() == "pass" &&
                    std::holds_alternative<keel::sema::Json::Array>(target.at("diagnostics").value) &&
                    std::holds_alternative<keel::sema::Json::Array>(target.at("lints").value),
                "JSON check must report diagnostic and lint arrays for each target: " + json.out);
    }
    require(std::ranges::any_of(targets[0].at("lints").items(), [](const auto& lint) {
                return lint.at("rule").text() == "unused_variables";
            }), "JSON check must keep target lints: " + json.out);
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

void test_stage1_comptime_companion(const std::string& compiler) {
    FixtureDirectory fixture;
    const auto producer = fixture.write("lib/api.keel", R"(package api
comptime fn helper(n: i64) -> i64 { return n + 1 }
pub comptime fn answer(n: i64) -> i64 { return helper(n) }
)");
    const auto consumer = fixture.write("lib/main.keel", R"(package consumer
import api
fn main() -> i64 {
    assert_eq(comptime answer(40), 42)
    return 0
}
)");
    const auto header_path = producer.parent_path() / "api.bmeta";
    const auto companion_path = producer.parent_path() / "api.comptime";
    using keel::driver::detail::shell_quote;
    const auto export_header = [&] {
        const auto command = shell_quote(compiler) + " check " + shell_quote(producer.string()) +
            " --emit-bmeta > " + shell_quote(header_path.string());
        require(std::system(command.c_str()) == 0, "Stage-1 could not export comptime metadata");
    };
    export_header();
    const auto header = read_file(header_path);
    const auto companion = read_file(companion_path);
    require(header.find("comptime_body") == std::string::npos,
            "the executable comptime body must be stored outside .bmeta");

    fixture.write("lib/api.keel", R"(package api
comptime fn helper(n: i64) -> i64 { return n + 2 }
pub comptime fn answer(n: i64) -> i64 { return helper(n) }
)");
    export_header();
    require(read_file(header_path) == header && read_file(companion_path) != companion,
            "changing a private comptime function must refresh its executable asset and preserve the header");
    fs::rename(producer, fixture.path / "producer.keel");
    const auto result = keel::driver::detail::run_process(compiler, {"run", consumer.string()});
    require(result.status == 0, result.out + result.err);
}

void test_memory_sanitizer_cli(const std::string& compiler) {
    FixtureDirectory fixture;
    const auto main = fixture.write("main.keel", R"(package sanitize_demo

import std.os

fn main() -> i64 {
    assert_eq(env_get("KEEL_SANITIZE_MEM") ?? "", "1")
    let arguments = args()
    assert_eq(arguments.len(), 2)
    assert_eq(arguments[1], "--sanitize=mem")
    return 0
}

@test("memory sanitizer flag reaches tests")
fn memory_sanitizer_flag_reaches_tests() -> void {
    assert_eq(env_get("KEEL_SANITIZE_MEM") ?? "", "1")
}
)");
    const auto run = keel::driver::detail::run_process(
        compiler, {"run", main.string(), "--sanitize=mem", "--", "--sanitize=mem"});
    require(run.status == 0, run.out + run.err);
    const auto test = keel::driver::detail::run_process(
        compiler, {"test", main.string(), "--sanitize=mem"});
    require(test.status == 0, test.out + test.err);
}

void test_stage1_body_snapshot(const std::string& compiler) {
    const auto fixture = test_source_directory() / "stage1_conformance/v1_p1_bmeta_snapshot.keel";
    const auto result = keel::driver::detail::run_process(
        compiler, {"check", fixture.string(), "--emit-sema-json"});
    require(result.status == 0, result.out + result.err);
    const auto snapshot = keel::driver::parse_stage1_snapshot(result.out);
    require(snapshot && snapshot->has_body_facts, "Stage-1 must emit typed body facts");
    const auto dispatch = "conformance.bmeta_snapshot.dispatch";
    const auto process = "conformance.bmeta_snapshot.process";
    for (const auto* kind : {"direct", "method", "indirect", "dyn"}) {
        require(std::ranges::any_of(snapshot->call_graph, [&](const auto& call) {
            return call.caller == dispatch && call.kind == kind;
        }), "missing call kind " + std::string(kind));
    }
    for (const auto& [slot, operation] : {std::pair{"mem", "bind"}, std::pair{"REQUEST", "bind"},
                                          std::pair{"REQUEST", "read"}}) {
        require(std::ranges::any_of(snapshot->context_uses, [&](const auto& use) {
            return use.function == process && use.slot == slot && use.operation == operation;
        }), "missing context operation " + std::string(slot) + "/" + operation);
    }
    require(std::ranges::any_of(snapshot->inferred_effects, [&](const auto& fact) {
        return fact.function == process && fact.may_allocate && fact.has_side_effects;
    }), "managed allocation and context reads must change inferred effects");
    const auto document = JsonReader(result.out).read();
    const auto& graph = document.at("mgr_graph");
    const auto node_id = [&](std::string_view name) {
        for (const auto& node : graph.at("nodes").items()) {
            if (node.at("name").text() == name && node.at("function").text() == process)
                return node.at("id").text();
        }
        return std::string{};
    };
    const auto mem = node_id("mem");
    const auto request = node_id("REQUEST");
    require(!mem.empty() && !request.empty() &&
            std::ranges::any_of(graph.at("edges").items(), [&](const auto& edge) {
                return edge.at("from").text() == mem && edge.at("to").text() == request;
            }), "mgr_graph must preserve nested scope hierarchy");

    FixtureDirectory updated;
    auto source = read_file(fixture);
    const auto first = source.find("pub fn process()");
    const auto end = source.find("fn main()", first);
    require(first != std::string::npos && end != std::string::npos, "missing body-cutoff fixture function");
    source.replace(first, end - first,
        "fn additional_helper() -> i64 { return 43 }\n"
        "pub fn process() -> i64 { return additional_helper() }\n\n");
    const auto modified = updated.write("snapshot.keel", source);
    const auto invoke = [&](const fs::path& path, std::string_view flag) {
        const auto output = keel::driver::detail::run_process(
            compiler, {"check", path.string(), std::string(flag)});
        require(output.status == 0, output.out + output.err);
        return output.out;
    };
    require(invoke(fixture, "--emit-bmeta") == invoke(modified, "--emit-bmeta"),
            "removing the nested manager scope and adding a private helper must preserve .bmeta");
    const auto updated_json = invoke(modified, "--emit-sema-json");
    const auto changed = keel::driver::parse_stage1_snapshot(updated_json);
    require(changed && changed->has_body_facts &&
            std::ranges::any_of(changed->call_graph, [&](const auto& call) {
                return call.caller == process && call.callee.ends_with(".additional_helper");
            }) &&
            std::ranges::none_of(changed->mgr_graph.nodes, [&](const auto& node) {
                return node.function == process && node.kind == "scope";
            }), "a private implementation change must refresh the sidecar call and manager graphs");
    const auto lint = keel::driver::detail::run_process(
        compiler, {"lint", modified.string(), "--ai-hints", "--format=json"});
    require(lint.status == 0, lint.out + lint.err);
    const auto lint_json = JsonReader(lint.out).read();
    require(std::ranges::any_of(lint_json.at("warnings").items(), [&](const auto& warning) {
        return warning.at("rule").text() == "W_MISSING_PURE_CANDIDATE" &&
            warning.at("symbol").text() == "additional_helper";
    }), "lint must use Stage-1 inferred effects for a newly introduced pure leaf");
}

void test_bmeta_body_cutoff(const std::string& compiler, const std::string& seed) {
    FixtureDirectory fixture;
    const auto run = [&](const std::string& executable) {
        const auto file = (fixture.path / "api.keel").string();
        const auto result = keel::driver::detail::run_process(executable, {"check", file, "--emit-bmeta"});
        require(result.status == 0, result.out + result.err);
        return result.out;
    };
    const std::string contracts =
        "package api\n"
        "pub const LIMIT: i64 = 4 + 5\n"
        "pub struct Entry { pub count: i64 = LIMIT }\n"
        "pub enum Choice { Empty, Count(i64) }\n"
        "pub trait Read { type Item; fn read(self) -> Self.Item; }\n"
        "pub fn fixed[const N: i64](values: [N]i64) -> i64 { return N }\n"
        "pub fn refs(a: ref Entry, b: ref mut Entry, c: ref frozen Entry) -> i64 { return a.count }\n";
    fixture.write("api.keel", contracts +
        "fn helper(n: i64) -> i64 { return n + 1 }\n"
        "pub fn process(n: i64) -> i64 { return helper(n) }\n");
    const auto header = run(compiler);
    if (!seed.empty()) require(header == run(seed), "Stage-0 and Stage-1 must agree on header bytes");
    fixture.write("api.keel", contracts +
        "fn extra(n: i64) -> i64 { return n + 2 }\n"
        "fn dynamic(input: dyn Read[Item = i64]) -> i64 { return input.read() }\n"
        "fn helper(n: i64) -> i64 { return extra(n) }\n"
        "pub fn process(n: i64) -> i64 { print_i64(n); return n }\n");
    require(run(compiler) == header && (seed.empty() || run(seed) == header),
            "private helpers, dyn instantiations, and body effects must leave metadata byte-identical");
    // Retain the inline annotation: this fixture verifies serializing legacy
    // annotation placement, not migration of an ordinary fixture.
    fixture.write("api.keel", contracts +
        "pub fn read_dynamic(input: dyn Read[Item = i64]) -> i64 { return input.read() }\n"
        "@no_suspend @inline(.always) pub fn process(n: i64) -> i64 { return n }\n");
    const auto changed = run(compiler);
    if (!seed.empty()) require(changed == run(seed), "Stage-0 and Stage-1 must agree on explicit effects");
    require(changed.find("\"annotations\":[{\"name\":\"inline\",\"args\":[\".\",\"always\"]}]") != std::string::npos,
            "explicit header annotations and their arguments must be serialized");
    require(JsonReader(changed).read().at("semantic_fingerprint").text() !=
                JsonReader(header).read().at("semantic_fingerprint").text(),
            "an explicit effect annotation must invalidate the package fingerprint");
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

    fixture.write("app/keel.mod", R"({name: "app", paths: ["src"],
        deps: .{mounted: .{package: "library", path: "../lib"}}})");
    fixture.write("lib/keel.mod", R"({name: "library", paths: ["src"]})");
    fixture.write("lib/src/lib.keel", "package library\npub fn answer() -> i64 { return 42 }\n");
    const auto first = fixture.write("app/src/first.keel",
        "package app.first\nimport mounted.{answer}\nfn main() -> i64 { return answer() }\n");
    const auto second = fixture.write("app/src/second.keel",
        "package app.second\nimport mounted.{answer}\nfn main() -> i64 { return answer() }\n");
    {
        const ScopedDirectory cwd(fixture.path / "app");
        const auto fetch = keel::driver::detail::run_process(compiler, {"fetch"});
        require(fetch.status == 0, "could not fetch the fixture's local manifest dependency: " + fetch.out + fetch.err);
    }
    const auto first_snapshot = run_check(compiler, {first.string(), "--emit-sema-json"});
    const auto second_snapshot = run_check(compiler, {second.string(), "--emit-sema-json"});
    require(first_snapshot.code == 0 && second_snapshot.code == 0,
            "single-target semantic snapshots must resolve the manifest alias: " +
                first_snapshot.out + second_snapshot.out + first_snapshot.err + second_snapshot.err);
    const auto combined = run_check(compiler, {first.string(), second.string(), "--emit-sema-json"});
    require(combined.code == 0 && combined.out == first_snapshot.out + second_snapshot.out,
            "multi-target semantic snapshots must match single-target checks: " + combined.out + combined.err);
}

void test_check_stage1_result() {
    keel_host_register_stage1_analyzer([](const char* entry, int64_t overlay, int64_t flags) -> const char* {
        if (flags == 2 && overlay == 0) return R"({
            "schema_version":2,
            "symbols":[{"doc":"string with \" and [} inside"}],
            "references":[{"target_name":"value"}],
            "files":[{"path":"main.keel","import_decls":[{"resolved_path":"lib\u002ekeel"},{"resolved_path":""}]}],
            "diagnostics":[{"severity":"error","message":"broken"}],
            "lints":[{"rule":"unused_variables"}],
            "body_facts":{"unused":[{"name":"function"}]}
        })";
        if (flags == 3 && keel_host_overlay_has(overlay, entry)) return R"({
            "schema_version":2,"check_only":true,
            "files":[{"path":"main.keel"}],"symbols":[],"references":[],
            "diagnostics":[],"lints":[{"rule":"unused_variables"}]
        })";
        return nullptr;
    });
    const keel::driver::SourceOverlay overlay{{"main.keel", "package demo"}};
    const auto legacy = keel::driver::check_with_stage1("main.keel", nullptr, false, true);
    const auto lite = keel::driver::check_with_stage1("main.keel", &overlay, true);
    keel_host_register_stage1_analyzer(nullptr);

    require(legacy && legacy->diagnostics.size() == 1 && legacy->diagnostics[0].message == "broken",
            "check must read diagnostics from a legacy semantic snapshot");
    require(legacy->lints.empty() &&
                legacy->dependency_files == std::vector<std::string>{"main.keel", "lib.keel"},
            "check must extract file and import paths and skip unrequested legacy lints");
    require(lite && lite->diagnostics.empty() && lite->dependency_files.empty() &&
                lite->lints.size() == 1 && lite->lints[0].rule == "unused_variables",
            "check must support the lightweight snapshot and collect only requested fields");
}

void test_check_stage1_result_validation() {
    keel_host_register_stage1_analyzer([](const char* entry, int64_t, int64_t) -> const char* {
        if (!entry) return nullptr;
        const std::string_view path(entry);
        if (path == "missing_diagnostics.keel") return "{}";
        if (path == "invalid_diagnostics.keel") return R"({"diagnostics":{}})";
        if (path == "invalid_lints.keel") return R"({"diagnostics":[],"lints":{}})";
        if (path == "invalid_files.keel") return R"({"diagnostics":[],"files":{}})";
        if (path == "valid.keel") return R"({"check_only":true,"diagnostics":[]})";
        return nullptr;
    });
    const auto missing_diagnostics = keel::driver::check_with_stage1("missing_diagnostics.keel");
    const auto invalid_diagnostics = keel::driver::check_with_stage1("invalid_diagnostics.keel");
    const auto invalid_lints = keel::driver::check_with_stage1("invalid_lints.keel");
    const auto invalid_files = keel::driver::check_with_stage1("invalid_files.keel");
    const auto valid = keel::driver::check_with_stage1("valid.keel");
    keel_host_register_stage1_analyzer(nullptr);

    require(!missing_diagnostics,
            "check must reject a lightweight snapshot without a diagnostics array");
    require(!invalid_diagnostics,
            "check must reject a lightweight snapshot whose diagnostics field is not an array");
    require(!invalid_lints,
            "check must reject a lightweight snapshot whose lints field is not an array");
    require(!invalid_files,
            "check must reject a lightweight snapshot whose files field is not an array");
    require(valid && valid->diagnostics.empty() && valid->lints.empty() &&
                valid->dependency_files.empty(),
            "check must accept a check_only snapshot with an empty diagnostics array");
}

void test_stage1_analyzer_arena_cleanup() {
    static keel_managed_ref_t request_ref;
    static constexpr char json[] = R"({"diagnostics":[]})";
    static int destroyed = 0;
    static bool destroyed_in_request_arena = false;
    struct TrapResource {
        void* arena;
        ~TrapResource() {
            ++destroyed;
            destroyed_in_request_arena = keel_mem_current() == arena;
        }
    };
    keel_host_register_stage1_analyzer([](const char* entry, int64_t, int64_t) -> const char* {
        request_ref = keel_chunk_mgr_alloc(static_cast<keel_chunk_mgr_t*>(keel_mem_current()),
                                          sizeof(json));
        require(request_ref.ptr, "could not allocate analyzer response");
        const std::string_view path(entry);
        if (path == "trap.keel") {
            const auto resource = std::make_unique<TrapResource>(keel_mem_current());
            keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "analyzer test trap");
        }
        if (path == "throw.keel") throw std::runtime_error("analyzer test exception");
        return static_cast<const char*>(std::memcpy(request_ref.ptr, json, sizeof(json)));
    });

    auto* caller_arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    require(caller_arena, "could not allocate the caller's arena");
    keel_mem_push(caller_arena);
    const auto* caller_cleanup = keel_cleanup_top();
    const auto scope_restored = [&] {
        return keel_mem_current() == caller_arena && keel_cleanup_top() == caller_cleanup;
    };

    const auto trapped = keel::driver::check_with_stage1("trap.keel");
    require(!trapped && std::string_view(keel_rt_last_trap_message()) == "analyzer test trap",
            "the analyzer trap must fail the check");
    require(destroyed == 1 && destroyed_in_request_arena,
            "trap recovery must destroy the analyzer's unique_ptr resource in the request arena");
    require(scope_restored() && request_ref.ptr && !keel_chunk_validate(request_ref),
            "trap recovery must restore the caller scope and retire the request allocation");

    bool threw = false;
    try {
        (void)keel::driver::check_with_stage1("throw.keel");
    } catch (const std::runtime_error& error) {
        threw = std::string_view(error.what()) == "analyzer test exception";
    }
    require(threw && scope_restored() && request_ref.ptr && !keel_chunk_validate(request_ref),
            "analyzer exceptions must propagate after restoring the caller and retiring the request");

    const std::string_view result(keel_host_analyze_with_stage1_json("ok.keel", 0, 0));
    require(result == json && scope_restored() && request_ref.ptr && !keel_chunk_validate(request_ref),
            "the copied analyzer JSON must survive disposal of its request arena");
    keel_mem_pop();
    keel_chunk_mgr_dispose(caller_arena);
    keel_host_register_stage1_analyzer(nullptr);
}

void test_stage1_analyzer_trap_cleanup_guard() {
    // Two nodes per guard fill the inline table and multiple overflow blocks.
    constexpr int guard_count = 72;
    static int cleanup_calls = 0;
    static int released_nodes = 0;
    static auto cleanup_reason = KEEL_CLEANUP_NORMAL;
    struct CleanupGuard {
        keel_cleanup_node_t node;
        uintptr_t heap_address = reinterpret_cast<uintptr_t>(new keel_cleanup_node_t);
        bool heap_released = false;
        std::string_view invalid_pop;

        CleanupGuard() {
            keel_cleanup_push(&node, KEEL_CLEANUP_KIND_DEFER,
                              [](void*, keel_cleanup_reason_t reason) {
                                  ++cleanup_calls;
                                  cleanup_reason = reason;
                              }, nullptr);
            keel_cleanup_push(reinterpret_cast<keel_cleanup_node_t*>(heap_address),
                              KEEL_CLEANUP_KIND_DEFER,
                              [](void* ctx, keel_cleanup_reason_t) {
                                  auto& guard = *static_cast<CleanupGuard*>(ctx);
                                  delete reinterpret_cast<keel_cleanup_node_t*>(guard.heap_address);
                                  guard.heap_released = true;
                                  ++released_nodes;
                              }, this);
        }

        ~CleanupGuard() {
            auto* heap_node = reinterpret_cast<keel_cleanup_node_t*>(heap_address);
            keel_cleanup_pop(heap_node);
            if (!heap_released) delete heap_node;
            keel_cleanup_pop(&node);
            if (invalid_pop == "repeat-pop.keel") keel_cleanup_pop(heap_node);
            if (invalid_pop == "unrelated-pop.keel") {
                static keel_cleanup_node_t unrelated;
                keel_cleanup_pop(&unrelated);
            }
        }
    };
    keel_host_register_stage1_analyzer([](const char* entry, int64_t, int64_t) -> const char* {
        CleanupGuard guards[guard_count];
        const std::string_view path(entry);
        if (path != "ok.keel") {
            // The oldest guard's nodes were recorded after the inline table filled.
            guards[0].invalid_pop = path;
            keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "analyzer cleanup guard trap");
        }
        return R"({"diagnostics":[]})";
    });

    const auto* caller_cleanup = keel_cleanup_top();
    const auto trapped = keel::driver::check_with_stage1("trap.keel");
    require(!trapped && std::string_view(keel_rt_last_trap_message()) == "analyzer cleanup guard trap",
            "the analyzer trap must return through the cleanup guard");
    require(keel_cleanup_top() == caller_cleanup && cleanup_calls == guard_count &&
                released_nodes == guard_count && cleanup_reason == KEEL_CLEANUP_TRAP,
            "trap recovery must clean stack and heap nodes once and restore the caller's chain");

    const auto ok = keel::driver::check_with_stage1("ok.keel");
    require(ok && keel_cleanup_top() == caller_cleanup && cleanup_calls == guard_count &&
                released_nodes == guard_count,
            "a subsequent normal pop must restore the caller's chain without running the callback");

#if !defined(_WIN32)
    for (const char* entry : {"repeat-pop.keel", "unrelated-pop.keel"}) {
        const pid_t child = fork();
        require(child >= 0, "could not fork detached cleanup test");
        if (child == 0) {
            (void)keel::driver::check_with_stage1(entry);
            _exit(0);
        }
        int status = 0;
        require(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 101,
                std::string("overflowed detached cleanup must reject ") + entry);
    }
#endif
    keel_host_register_stage1_analyzer(nullptr);
}

#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_MALLOC)
void report_rollback(void* ctx, keel_cleanup_reason_t reason) {
    const auto* message = static_cast<const char*>(ctx);
    const auto size = std::strlen(message);
    if (reason != KEEL_CLEANUP_TRAP ||
        write(STDERR_FILENO, message, size) != static_cast<ssize_t>(size)) _exit(2);
}

void test_tracking_oom_runs_outer_rollbacks() {
    int output_pipe[2];
    require(pipe(output_pipe) == 0, "could not open detached cleanup OOM output pipe");
    const pid_t child = fork();
    require(child >= 0, "could not fork detached cleanup OOM test");
    if (child == 0) {
        close(output_pipe[0]);
        if (dup2(output_pipe[1], STDERR_FILENO) < 0) _exit(2);
        close(output_pipe[1]);

        char outermost_message[] = "outermost rollback\n";
        char outer_message[] = "outer rollback\n";
        keel_cleanup_node_t outermost, outer;
        keel_cleanup_push(&outermost, KEEL_CLEANUP_KIND_ERRDEFER, report_rollback, outermost_message);
        keel_cleanup_push(&outer, KEEL_CLEANUP_KIND_ERRDEFER, report_rollback, outer_message);
        keel_rt_isolate_call_unwind([](void*) -> int64_t {
            char inner_message[] = "inner rollback\n";
            keel_cleanup_node_t inner, nodes[64];
            keel_cleanup_push(&inner, KEEL_CLEANUP_KIND_ERRDEFER, report_rollback, inner_message);
            // Fill the inline tracking table before the inner rollback is drained.
            for (auto& node : nodes) {
                keel_cleanup_push(&node, KEEL_CLEANUP_KIND_DEFER, nullptr, nullptr);
            }
            fail_next_malloc = true;
            keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "detached cleanup OOM test trap");
            return 0;
        }, nullptr, [] { _exit(3); });
        _exit(4);
    }
    close(output_pipe[1]);
    std::string output;
    char buffer[256];
    ssize_t size;
    while ((size = read(output_pipe[0], buffer, sizeof(buffer))) > 0) {
        output.append(buffer, static_cast<std::size_t>(size));
    }
    close(output_pipe[0]);
    int status = 0;
    require(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 101,
            "detached cleanup tracking OOM must exit with status 101: " + output);
    require(size == 0 && output.starts_with("inner rollback\nouter rollback\noutermost rollback\n"
                                            "keel runtime trap: out of memory tracking detached cleanup nodes\n"),
            "detached cleanup tracking OOM must run inner and outer rollbacks in order: " + output);
}
#endif

void test_check_watch(const std::string& compiler) {
    FixtureDirectory fixture;
    fixture.write("keel.mod", ".{name: \"watch\"}\n");
    const auto untargeted = fixture.write("sub/untargeted.keel",
        "package watch.untargeted\n"
        "pub fn broken() -> i64 { return \"text\" }\n");
    const auto added = fixture.path / "sub/added.keel";
    const auto ignored = fixture.path / "other/ignored.keel";
    fs::create_directories(ignored.parent_path());
    const auto source = fixture.write("sub/main.keel",
        "package watch.main\n"
        "pub fn main() -> i64 {\n"
        "    let value: i64 = \"broken\"\n"
        "    return value\n"
        "}\n");

    std::thread writer([source, added, ignored] {
        std::this_thread::sleep_for(std::chrono::milliseconds(700));
        std::ofstream ignored_file(ignored, std::ios::binary | std::ios::trunc);
        ignored_file << "package watch.ignored\n"
                        "pub fn broken() -> i64 { return \"text\" }\n";
        ignored_file.close();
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
    require(watched.out.find(canonical_path(untargeted)) == std::string::npos &&
                watched.out.find(canonical_path(ignored)) == std::string::npos,
            "watch must skip existing neighbors and files created in sibling directories: " + watched.out);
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
    if (argc < 2 || argc > 3) {
        std::cerr << "usage: test_lint_check <path-to-keelc> [path-to-keelc-bootstrap]\n";
        return 2;
    }
    const std::string compiler = canonical_path(argv[1]);
    try {
        if (argc == 3) {
            test_bmeta_body_cutoff(compiler, canonical_path(argv[2]));
            return 0;
        }
        test_check_stage1_result();
        test_check_stage1_result_validation();
        test_stage1_analyzer_arena_cleanup();
        test_stage1_analyzer_trap_cleanup_guard();
#if defined(__APPLE__) || defined(KEEL_TEST_WRAP_MALLOC)
        test_tracking_oom_runs_outer_rollbacks();
#endif
        test_lint_detection_and_exit_codes(compiler);
        test_split_stdlib_import_usage(compiler);
        test_stdlib_root_resolution(compiler);
        test_stage1_cross_package_generic_static(compiler);
        test_stage1_private_static_type_access(compiler);
        test_stage1_generic_type_parameter_escapes(compiler);
        test_stage1_with_err_suspend_transitive(compiler);
        test_lint_fix(compiler);
        test_finding_ids_and_inline_allow(compiler);
        test_baseline_ack_workflow(compiler);
        test_baseline_stale_prune(compiler);
        test_baseline_update_is_scoped(compiler);
        test_lint_does_not_mutate_source(compiler);
        test_ai_hints_and_hard_error_immunity(compiler);
        test_bare_anyerror_erasure(compiler);
        test_inspect_ai_context_json(compiler);
        test_ai_context_ack_argv_quotes_paths(compiler);
        test_large_value_copy_lint(compiler);
        test_annotation_driven_lints(compiler);
        test_check_recursive_targets(compiler);
        test_check_explicit_targets(compiler);
        test_check_all_targets(compiler);
        test_bmeta_body_cutoff(compiler, {});
        test_stage1_body_snapshot(compiler);
        test_stage1_comptime_companion(compiler);
        test_memory_sanitizer_cli(compiler);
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
