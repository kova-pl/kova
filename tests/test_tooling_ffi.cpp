#include "keel/driver/driver.hpp"
#include "keel/sema/query_engine.hpp"

#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

namespace fs = std::filesystem;

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

class FixtureDirectory {
public:
    FixtureDirectory() {
        const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
        path = fs::absolute("tooling-ffi-" + std::to_string(stamp));
        require(fs::create_directory(path), "could not create fixture directory");
    }

    ~FixtureDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }

    fs::path write(const std::string& name, const std::string& contents) const {
        auto file = path / name;
        std::ofstream output(file);
        output << contents;
        require(static_cast<bool>(output), "could not write " + file.string());
        return file;
    }

    fs::path path;
};

struct CommandResult {
    int status;
    std::string out;
    std::string err;
};

CommandResult cli(std::vector<std::string> args) {
    args.insert(args.begin(), "keelc");
    std::vector<char*> argv;
    for (auto& arg : args) argv.push_back(arg.data());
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
    const auto status = keel::driver::run_cli(static_cast<int>(argv.size()), argv.data());
    return {status, out.str(), err.str()};
}

std::string read(const fs::path& path) {
    std::ifstream input(path);
    require(static_cast<bool>(input), "could not read " + path.string());
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

void test_ffi_safety(const FixtureDirectory& fixtures) {
    const auto valid = fixtures.write("ffi.keel", R"(
@repr(.c) pub struct Outer { inner: Inner; items: [2][3]u8; ptr: *mut void; name: String }
@repr(.c) pub struct Inner { count: u64 }
pub extern "c" fn strchr(s: String, c: i32) -> *u8
fn main() -> i64 {
    unsafe {
        let p = strchr("foo", 102)
        let expected: u8 = 102
        if *p == expected { 0 } else { 1 }
    }
}
)");
    const auto run = cli({"run", valid.string()});
    require(run.status == 0, "C call and raw pointer load should run: " + run.err);

    const auto invalid = fixtures.write("ffi-errors.keel", R"(
trait T { fn get(self) -> i64 }
enum E { A }
@repr(.c) struct Bad {
    tags: [2]E
    callback: fn() -> void
    object: dyn T
    owned: ref i64
}
extern "c" fn external() -> void
extern "c" fn bad_signature(p: []u8) -> void
fn direct() { external(); }
fn indirect() { let call = external; call(); }
fn load(p: *i64) -> i64 { *p }
fn write(p: *i64) { unsafe { *p = 1; } }
)");
    const auto check = cli({"check", invalid.string(), "--format=json"});
    require(check.status == 1, "FFI check should reject invalid layout and unsafe access");
    for (const auto* code : {"E0223", "E0224", "E0225", "E0226", "E0203"}) {
        require(check.out.find(code) != std::string::npos, "missing diagnostic " + std::string(code) + ": " + check.out);
    }
    require(check.out.find("\"line\": 5, \"col\": 5") != std::string::npos, "ABI field diagnostic needs its own span");
    require(check.out.find("function value requires") != std::string::npos, "indirect C call bypasses unsafe check");

    const auto library = fixtures.write("native.keel", R"(package native
pub extern "c" fn imported_native(p: *mut void) -> void
)");
    const auto summary = cli({"check", library.string(), "--emit-bmeta"});
    require(summary.status == 0 && summary.out.find("\"extern_abi\":\"c\"") != std::string::npos,
            "ABI marker missing from metadata: " + summary.err + summary.out);
    fs::remove(library);
    fixtures.write("native.bmeta", summary.out);
    const auto consumer = fixtures.write("consumer.keel", R"(import native
fn call(p: *mut void) { imported_native(p); }
)");
    const auto imported = cli({"check", consumer.string(), "--format=json"});
    require(imported.status == 1 && imported.out.find("E0224") != std::string::npos,
            "imported C ABI contract lost its unsafe requirement: " + imported.out);

    const auto bundled = fixtures.write("bundled.keel", "import std.cache\nimport std.math\nfn main() {}\n");
    const auto compatibility = cli({"check", bundled.string()});
    require(compatibility.status == 0, "bundled bootstrap FFI contracts should still type-check: " + compatibility.err);
}

void test_c_interop(const FixtureDirectory& fixtures) {
    const auto source = fixtures.write("abi.keel", R"(
package abi
@repr(.c) pub struct Outer {
    inner: Inner
    lanes: [2][3]u64
    title: String
    ptr: *mut void
}
@repr(.c) @align(16) pub struct Inner { value: f64; enabled: bool }
@export(abi: .c, symbol: "read_item")
fn read_item_impl(value: i64, weight: f32, name: String) -> i64 { value }
@export
fn reset(ptr: *mut Outer) -> void {}
pub fn keel_only() -> void {}
)");
    const auto header = fixtures.path / "abi.h";
    const auto emitted = cli({"build", "--emit-c-header", header.string(), source.string()});
    require(emitted.status == 0, "emit C header: " + emitted.err);
    const auto bytes = read(header);
    for (const auto* fragment : {"#pragma once", "_Alignas(16) double value", "bool enabled",
                                  "uint64_t lanes[2][3]", "const char *title", "void *ptr",
                                  "int64_t read_item(int64_t value, float weight, const char *name);",
                                  "void reset(Outer *ptr);"}) {
        require(bytes.find(fragment) != std::string::npos, "missing C header text: " + std::string(fragment));
    }
    require(bytes.find("keel_only") == std::string::npos, "only C exports should appear");
    require(bytes.find("struct Inner {") < bytes.find("struct Outer {"), "C structs must be complete before use");

    const auto duplicate = fixtures.path / "duplicate.h";
    const auto alias = cli({"emit-header", source.string(), "-o", duplicate.string()});
    require(alias.status == 0 && read(duplicate) == bytes, "header emission should be deterministic: " + alias.err);
    const auto binding = fixtures.path / "generated.keel";
    const auto bind = cli({"bindgen", header.string(), "-o", binding.string()});
    require(bind.status == 0, "bindgen should accept its own C header: " + bind.err);
    const auto checked = cli({"check", binding.string()});
    require(checked.status == 0, "round-trip binding must pass Keel checking: " + checked.err);
    require(cli({"bindgen", header.string()}).out == read(binding), "bindgen should be deterministic");

    const auto external = fixtures.write("external.h", R"(
#include <stdint.h>
#include <stdbool.h>
/* declarations only */
typedef struct { int64_t count; uint32_t flags; bool ready; double value; } Foo;
int64_t foo(int32_t a, const char* s);
void bar(void* ptr);
float next(const Foo *foo);
)");
    const auto generated = cli({"bindgen", external.string()});
    require(generated.status == 0, "bindgen should read anonymous C typedefs: " + generated.err);
    require(generated.out.find("pub extern \"c\" fn foo(a: i32, s: String) -> i64") != std::string::npos &&
            generated.out.find("fn bar(ptr: *mut void) -> void") != std::string::npos &&
            generated.out.find("fn next(foo: *Foo) -> f32") != std::string::npos, "incorrect native signatures");
    require(cli({"check", fixtures.write("external.keel", generated.out).string()}).status == 0,
            "generated external bindings should be valid Keel");

    const auto bad = fixtures.write("bad.h", "union Value { int n; };\n");
    const auto failed = cli({"bindgen", bad.string(), "-o", binding.string()});
    require(failed.status != 0 && failed.err.find("bad.h:1:") != std::string::npos && read(binding) == cli({"bindgen", header.string()}).out,
            "invalid C input should report a span and preserve the previous binding");
}

size_t occurrences(std::string_view text, std::string_view marker) {
    size_t count = 0;
    for (auto at = text.find(marker); at != std::string_view::npos; at = text.find(marker, at + marker.size()))
        ++count;
    return count;
}

void test_semantic_tooling(const FixtureDirectory& fixtures) {
    const auto source = fixtures.write("tooling.keel", R"keel(//! Public API for "tooling".
//! Second paragraph.
package tooling
/// Request identifier.
pub const REQUEST: Key[i64] = Key[i64] {}
/// Payload.
pub struct Item { pub count: i64; hidden: bool }
/// Task state.
pub enum Status { Ready, Running(i64) }
/// An interface.
pub trait Read { @no_suspend fn read(self) -> i64 }
/// Legacy entry point.
@pure @no_alloc @no_suspend
@must_use("keep the count")
@deprecated(since: "1.2", note: "Use \"new\" API", replace_with: "fresh")
pub fn legacy(value: i64) -> i64 { value }
fn private_check() -> i64 {
    let unused = 1
    let mut unchanged = 2
    let mut changed = 3
    changed = 4
    @allow(unused_variables, reason: "demo only") let ignored = 9
    @allow(deprecated, reason: "compatibility") @allow(must_use, reason: "demo only") legacy(0);
    legacy(7);
    unchanged + changed
}
)keel");
    const auto docs = cli({"doc", source.string()});
    require(docs.status == 0 && docs.out.starts_with("# tooling\n\nPublic API for \"tooling\"."),
            "Markdown documentation missing package comments: " + docs.err + docs.out);
    for (const auto* marker : {"## Item", "## Status", "## Read", "## legacy", "Legacy entry point.",
                               "@pure", "@no_alloc", "@no_suspend", "Deprecated since 1.2"}) {
        require(docs.out.find(marker) != std::string::npos, "missing Markdown documentation for " + std::string(marker));
    }
    require(docs.out.find("private_check") == std::string::npos && docs.out.find("hidden") == std::string::npos,
            "public docs include private items");
    const auto json = cli({"doc", source.string(), "--json"});
    require(json.status == 0 && json.out.find("\"kind\":\"bdoc\"") != std::string::npos &&
            json.out.find("\"effect_mask\":7") != std::string::npos &&
            json.out.find("\"note\":\"Use \\\"new\\\" API\"") != std::string::npos,
            "invalid JSON docs metadata: " + json.out);
    const auto bdoc = fixtures.path / "tooling.bdoc";
    require(cli({"doc", source.string(), "--json", "-o", bdoc.string()}).status == 0 && read(bdoc) == json.out,
            "file and stdout .bdoc should match");

    const auto lint = cli({"lint", source.string(), "--format=json"});
    require(lint.status == 0, "default lint severity should be a warning: " + lint.out + lint.err);
    for (const auto* rule : {"unused_variables", "unused_mut", "deprecated", "must_use"}) {
        require(occurrences(lint.out, "\"code\": \"" + std::string(rule) + "\"") == 1,
                "expected one unsuppressed " + std::string(rule) + " diagnostic: " + lint.out);
    }
    const auto strict = fixtures.write("strict.keel", R"(
@forbid(unused_mut)
@deny(unused_variables)
package strict
fn check() -> i64 {
    @allow(unnecessary_mut, reason: "attempted override")
    let mut unchanged = 1
    let unused = 2
    @allow(unused_variables) let another = 3
    unchanged
}
)");
    const auto denied = cli({"lint", strict.string(), "--format=json"});
    require(denied.status == 1 && occurrences(denied.out, "\"code\": \"E0809\"") == 2 &&
            denied.out.find("E0806") != std::string::npos && denied.out.find("E0805") != std::string::npos,
            "lint policy did not preserve deny, forbid, and nonblank reasons: " + denied.out);

    const auto inspect = cli({"inspect", source.string()});
    require(inspect.status == 0 && inspect.out.find("\"kind\":\"inspect\"") != std::string::npos &&
            inspect.out.find("\"package\":\"tooling\"") != std::string::npos &&
            inspect.out.find("\"name\":\"private_check\"") != std::string::npos &&
            inspect.out.find("\"type\":\"fn(i64) -> i64\"") != std::string::npos &&
            inspect.out.find("\"context_keys\":[{\"name\":\"tooling.REQUEST\"") != std::string::npos,
            "inspect did not expose compiler symbols, signatures, and context: " + inspect.out);
    require(cli({"inspect", source.string()}).out == inspect.out, "inspect output should repeat byte for byte");

    const auto dependency = fixtures.write("dependency.keel", "package dependency\n\nfn failed() -> i64 { missing }\n");
    const auto consumer = fixtures.write("dependent.keel", "package dependent\nimport dependency\nfn entry() {}\n");
    const auto errors = cli({"inspect", consumer.string()});
    require(errors.status == 1 && errors.out.find("\"code\": \"E0201\"") != std::string::npos &&
            errors.out.find("\"file\": \"" + dependency.string() + "\", \"line\": 3, \"col\": 22") != std::string::npos,
            "inspect must locate diagnostics in the imported file: " + errors.out);
}

void test_query_engine() {
    using Engine = keel::sema::QueryEngine<std::string>;
    using keel::sema::content_hash;
    Engine engine;
    const auto first = engine.capture(engine.reserve_revision(), {
        {"lib", content_hash("old ABI")}, {"unrelated", content_hash("first")},
    });
    const auto unrelated = engine.capture(engine.reserve_revision(), {
        {"lib", content_hash("old ABI")}, {"unrelated", content_hash("changed")},
    });
    const auto changed = engine.capture(engine.reserve_revision(), {
        {"lib", content_hash("new ABI")}, {"unrelated", content_hash("changed")},
        {"optional", content_hash("present")},
    });
    const std::array<std::string, 2> dependencies{"lib", "optional"};
    const auto evaluate = [](const keel::sema::QuerySnapshot& snapshot) {
        return std::make_shared<const std::string>(snapshot.inputs.at("lib"));
    };
    const auto original = engine.query(first, "dependent", dependencies, evaluate);
    require(original && engine.query(unrelated, "dependent", dependencies, evaluate) == original,
            "unrelated snapshot changes should reuse the query");
    const auto updated = engine.query(changed, "dependent", dependencies, evaluate);
    require(updated && updated != original && *original == content_hash("old ABI") && *updated == content_hash("new ABI"),
            "changed dependencies must recompute while old results stay immutable");
    const std::array<std::string, 1> absent_dependency{"optional"};
    const auto optional = [](const keel::sema::QuerySnapshot& snapshot) {
        return std::make_shared<const std::string>(snapshot.inputs.contains("optional") ? "present" : "missing");
    };
    require(*engine.query(first, "negative", absent_dependency, optional) == "missing" &&
            *engine.query(changed, "negative", absent_dependency, optional) == "present", "negative dependency was ignored");
    require(first->id != changed->id && engine.publish(changed, updated) && !engine.publish(first, original) &&
            engine.latest()->snapshot == changed && engine.latest()->value == updated,
            "late publication should leave the newer snapshot visible");
    const auto stats = engine.stats();
    require(stats.cache_hits == 1 && stats.recomputes == 4, "unexpected dependency-cache counters");

    std::promise<void> entered;
    auto started = entered.get_future();
    std::promise<void> release;
    const auto released = release.get_future().share();
    std::stop_source cancelled;
    const auto shared = [&](const keel::sema::QuerySnapshot&) {
        entered.set_value();
        released.wait();
        return std::make_shared<const std::string>("finished");
    };
    auto subscriber = std::async(std::launch::async, [&] {
        return engine.query(changed, "concurrent", dependencies, shared, cancelled.get_token());
    });
    const bool started_work = started.wait_for(std::chrono::seconds(5)) == std::future_status::ready;
    auto follower = std::async(std::launch::async, [&] {
        return engine.query(changed, "concurrent", dependencies, shared);
    });
    cancelled.request_stop();
    const bool cancelled_before_completion = subscriber.wait_for(std::chrono::seconds(5)) == std::future_status::ready;
    release.set_value();
    require(started_work && cancelled_before_completion && !subscriber.get(), "cancelled subscriber must return independently");
    const auto result = follower.get();
    require(result && *result == "finished" && engine.query(changed, "concurrent", dependencies, shared) == result,
            "another subscriber should retain and reuse the shared result");
    require(engine.stats().recomputes == 5 && engine.stats().cache_hits == 3,
            "overlapping subscribers must share one computation");
}

}  // namespace

int main() {
    try {
        const FixtureDirectory fixtures;
        test_ffi_safety(fixtures);
        test_c_interop(fixtures);
        test_semantic_tooling(fixtures);
        test_query_engine();
        std::cout << "tooling and FFI tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
