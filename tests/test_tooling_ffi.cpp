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

}  // namespace

int main() {
    try {
        const FixtureDirectory fixtures;
        test_ffi_safety(fixtures);
        std::cout << "tooling and FFI tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
