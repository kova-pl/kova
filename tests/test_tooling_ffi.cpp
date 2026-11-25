#include "keel/driver/driver.hpp"

#include <chrono>
#include <filesystem>
#include <fstream>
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

}  // namespace

int main() {
    try {
        const FixtureDirectory fixtures;
        test_ffi_safety(fixtures);
        test_c_interop(fixtures);
        std::cout << "tooling and FFI tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
