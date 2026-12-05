#include <cstdint>

#if KEEL_TEST_LEGACY_STAGE0
#include "keel/driver/driver.hpp"
#include "keel/driver/query_session.hpp"
#include "keel/sema/query_engine.hpp"
#endif
#include "keel/common/json.hpp"

#include <llvm/Support/Program.h>

#include <array>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <initializer_list>
#include <iostream>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <windows.h>
#else
#include <dlfcn.h>
#endif

namespace {

namespace fs = std::filesystem;

#ifndef KEELC_FIXTURE_DIR
#define KEELC_FIXTURE_DIR "tests/fixtures"
#endif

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
        fs::create_directories(file.parent_path());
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

#if defined(_WIN32)
using SharedLibraryHandle = HMODULE;

SharedLibraryHandle open_shared_library(const fs::path& path, std::string& error) {
    const auto handle = LoadLibraryA(path.string().c_str());
    if (!handle) error = "LoadLibrary failed with error " + std::to_string(GetLastError());
    return handle;
}

void close_shared_library(SharedLibraryHandle handle) {
    if (handle) FreeLibrary(handle);
}

void* shared_symbol(SharedLibraryHandle handle, const char* name) {
    return reinterpret_cast<void*>(GetProcAddress(handle, name));
}
#else
using SharedLibraryHandle = void*;

SharedLibraryHandle open_shared_library(const fs::path& path, std::string& error) {
    dlerror();
    const auto handle = dlopen(path.string().c_str(), RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
        const auto* detail = dlerror();
        error = detail ? detail : "dlopen failed";
    }
    return handle;
}

void close_shared_library(SharedLibraryHandle handle) {
    if (handle) dlclose(handle);
}

void* shared_symbol(SharedLibraryHandle handle, const char* name) {
    return dlsym(handle, name);
}
#endif

template <typename Function>
Function shared_function(SharedLibraryHandle handle, const char* name) {
    const auto symbol = shared_symbol(handle, name);
    require(symbol != nullptr, std::string("missing shared symbol `") + name + "`");
    Function function{};
    static_assert(sizeof(function) == sizeof(symbol));
    std::memcpy(&function, &symbol, sizeof(function));
    return function;
}

class ScopedCurrentPath {
public:
    explicit ScopedCurrentPath(const fs::path& path) : previous_(fs::current_path()) {
        fs::current_path(path);
    }
    ~ScopedCurrentPath() {
        std::error_code error;
        fs::current_path(previous_, error);
    }
    ScopedCurrentPath(const ScopedCurrentPath&) = delete;
    ScopedCurrentPath& operator=(const ScopedCurrentPath&) = delete;

private:
    fs::path previous_;
};

#if KEEL_TEST_LEGACY_STAGE0
CommandResult cli(std::vector<std::string> args, const std::string& input = {}) {
    args.insert(args.begin(), "keelc");
    std::vector<char*> argv;
    for (auto& arg : args) argv.push_back(arg.data());
    std::ostringstream out;
    std::ostringstream err;
    std::istringstream in(input);
    struct Restore {
        std::streambuf* in;
        std::streambuf* out;
        std::streambuf* err;
        ~Restore() {
            std::cin.rdbuf(in);
            std::cout.rdbuf(out);
            std::cerr.rdbuf(err);
        }
    } restore{std::cin.rdbuf(in.rdbuf()), std::cout.rdbuf(out.rdbuf()), std::cerr.rdbuf(err.rdbuf())};
    const auto status = keel::driver::run_cli(static_cast<int>(argv.size()), argv.data());
    return {status, out.str(), err.str()};
}
#endif

std::string read(const fs::path& path) {
    std::ifstream input(path);
    require(static_cast<bool>(input), "could not read " + path.string());
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

void test_public_cli(const FixtureDirectory& fixtures, const std::string& compiler) {
    const auto invoke = [&](const std::vector<std::string>& arguments, const std::string& input = {}) {
        const auto stdin_path = (fixtures.path / "stdin").string();
        const auto stdout_path = (fixtures.path / "stdout").string();
        const auto stderr_path = (fixtures.path / "stderr").string();
        std::ofstream(stdin_path, std::ios::binary) << input;
        fs::remove(stdout_path);
        fs::remove(stderr_path);
        std::vector<llvm::StringRef> argv{compiler};
        for (const auto& arg : arguments) argv.emplace_back(arg);
        const std::array<std::optional<llvm::StringRef>, 3> streams{stdin_path, stdout_path, stderr_path};
        std::string error;
        const auto status = llvm::sys::ExecuteAndWait(compiler, argv, std::nullopt, streams, 30, 0, &error);
        require(status >= 0, "could not launch public keelc: " + error);
        return CommandResult{status, read(stdout_path), read(stderr_path)};
    };
    const auto check = [&](const std::vector<std::string>& arguments) {
        auto result = invoke(arguments);
        require(result.status == 0, "public keelc " + arguments.front() + " failed: " + result.err);
        return result.out;
    };

    require(check({"--version"}).find("keelc 0.2.0 (stage1 self-hosted)") != std::string::npos,
            "the public compiler must be Stage-1");

    const auto cli_project = fixtures.path / "cli_project";
    fixtures.write("cli_project/keel.mod", R"({
    name: "cli_project",
    version: "0.2.0",
    keel: "0.2.0",
    paths: ["src", "keel.mod"],
    capabilities: [],
}
)");
    const auto project_main = fixtures.write("cli_project/src/main.keel", R"(//! Probe package.
//!
//! ```keel
//! assert_eq(2 + 1, 3)
//! ```
package cli_project

/// Adds one.
pub fn add_one(value: i64) -> i64 { value + 1 }

fn main() -> i64 {
    let unused = 1
    let mut stable = 2
    stable
}
)");

    require(invoke({"tidy", "--check", cli_project.string()}).status == 0,
            "public keelc tidy --check must accept a tidy project");
    require(invoke({"tidy", cli_project.string()}).status == 0,
            "public keelc tidy must update a project in place");

    // Legacy v0.2 formatter input intentionally keeps the annotation inline;
    // keelc fmt must move it onto its own line.
    const auto v02 = fixtures.write("cli_project/src/fmt_v02.keel",
                                    "@pure pub fn twice(value:i64)->i64{value*2}\n");
    require(invoke({"fmt", "--check", v02.string()}).status == 1,
            "public keelc fmt --check must report v0.2 formatting changes");
    const auto stdin_format = invoke({"fmt", "--stdin"}, "@pure pub fn twice(value:i64)->i64{value*2}\n");
    require(stdin_format.status == 0 &&
                stdin_format.out.find("@pure\npub fn twice(value: i64) -> i64 { value * 2 }") !=
                    std::string::npos,
            "public keelc fmt --stdin must format v0.2 syntax");
    require(invoke({"fmt", "--check", "--stdin"}, "@pure pub fn twice(value:i64)->i64{value*2}\n").status == 1,
            "public keelc fmt --check --stdin must report pending changes");
    require(invoke({"fmt", v02.string()}).status == 0 &&
                invoke({"fmt", "--check", v02.string()}).status == 0,
            "public keelc fmt must write canonical v0.2 source");

    const auto site = fixtures.path / "site";
    require(invoke({"doc", "--html", "-o", site.string(), cli_project.string()}).status == 0,
            "public keelc doc --html must generate a site");
    require(fs::is_regular_file(site / "index.html") && fs::is_regular_file(site / "main.html"),
            "public keelc doc --html must write index and module pages");
    const auto doctest = invoke({"test", "--doc", cli_project.string()});
    require(doctest.status == 0 &&
                doctest.out.find("running 1 doc-tests") != std::string::npos &&
                doctest.out.find("1 passed; 0 failed; 0 ignored") != std::string::npos,
            "public keelc test --doc failed: " + doctest.out + doctest.err);

    const auto lint = invoke({"lint", "--format=json", cli_project.string()});
    require(lint.status == 0 && lint.out.find("\"rule\":\"unused_variables\"") != std::string::npos &&
                lint.out.find("\"rule\":\"unused_mut\"") != std::string::npos,
            "public keelc lint --format=json failed: " + lint.out + lint.err);
    require(invoke({"lint", "--fix", "--format=json", cli_project.string()}).status == 0,
            "public keelc lint --fix must apply safe fixes");
    const auto clean_lint = invoke({"lint", "--format=json", cli_project.string()});
    require(clean_lint.status == 0 &&
                clean_lint.out.find("\"warning_count\":0") != std::string::npos,
            "public keelc lint must be clean after --fix: " + clean_lint.out + clean_lint.err);

    const auto cache_dir = fixtures.path / "global_cache";
    const auto cache_info =
        invoke({"cache", "info", "--format=json", "--global-cache-dir", cache_dir.string()});
    require(cache_info.status == 0, "public keelc cache info failed: " + cache_info.err);
    const auto cache_json = keel::sema::JsonReader(cache_info.out).read();
    const auto reported_cache_root = fs::path(cache_json.at("global_cache").text());
    require(cache_json.at("cache_source").text() == "explicit" &&
                reported_cache_root == cache_dir.lexically_normal(),
            "public keelc cache info must honor --global-cache-dir: " + cache_info.out);
    require(cache_json.at("total_bytes").number<uint64_t>().has_value() &&
                cache_json.at("cas_count").number<uint64_t>().has_value(),
            "public keelc cache info must emit numeric JSON fields: " + cache_info.out);
    const auto cache_verify = invoke({"cache", "verify", "--global-cache-dir", cache_dir.string()});
    require(cache_verify.status == 0 && cache_verify.out.find("corrupted 0") != std::string::npos,
            "public keelc cache verify failed: " + cache_verify.out + cache_verify.err);

    const auto all_targets = invoke({"check", "--all-targets", cli_project.string()});
    require(all_targets.status == 0 && all_targets.out.find("2 passed, 0 failed") != std::string::npos,
            "public keelc check --all-targets failed: " + all_targets.out + all_targets.err);
    {
        const ScopedCurrentPath guard(cli_project);
        const auto recursive = invoke({"check", "./..."});
        require(recursive.status == 0 && recursive.out.find("passed, 0 failed") != std::string::npos,
                "public keelc check ./... failed: " + recursive.out + recursive.err);
    }

    const auto source = fixtures.write("analysis.keel", R"(package analysis
/// A documented C export.
@export(symbol: "double_value")
pub fn twice(value: i64) -> i64 { return value * 2 }
@repr(.c)
pub struct Packet { lanes: [2][3]u64; data: *mut void }
@export
fn read_packet(packet: *Packet) -> *Packet { return packet }
pub enum Sample { Box { words: i64 } }
pub trait Contract { type Item }
)");
    const auto snapshot = check({"check", source.string(), "--emit-sema-json"});
    require(snapshot == check({"check", source.string(), "--emit-sema-json"}),
            "semantic snapshots must be deterministic");
    const auto semantic = keel::sema::JsonReader(snapshot).read();
    require(semantic.at("schema_version").number<int>() == 1 &&
            semantic.at("files").items().at(0).at("package").text() == "analysis" &&
            semantic.at("diagnostics").items().empty(), "invalid Stage-1 semantic snapshot");
    bool function = false;
    bool parameter = false;
    bool payload = false;
    bool associated = false;
    for (const auto& symbol : semantic.at("symbols").items()) {
        if (symbol.at("qualified_name").text() == "analysis.twice") {
            function = symbol.at("kind").text() == "fn" &&
                symbol.at("signature").text() == "fn twice(value: i64) -> i64" &&
                symbol.at("doc").text() == "A documented C export." &&
                symbol.at("line").number<int>() == 4 && symbol.at("length").number<int>() == 5 &&
                symbol.at("is_pub").flag();
        }
        if (symbol.at("qualified_name").text() == "analysis.twice.value") {
            parameter = symbol.at("kind").text() == "param" && symbol.at("type").text() == "i64";
        }
        if (symbol.at("qualified_name").text() == "analysis.Sample.Box.words") {
            payload = symbol.at("kind").text() == "field" && symbol.at("type").text() == "i64";
        }
        if (symbol.at("qualified_name").text() == "analysis.Contract.Item") {
            associated = symbol.at("kind").text() == "type";
        }
    }
    require(function && parameter && payload && associated, "semantic snapshot must contain typed declarations and docs");
    const auto warnings = fixtures.write("warning.keel",
        "@deprecated(since: \"0.1\")\n"
        "fn legacy() -> i64 { 1 }\n"
        "fn use_legacy() -> i64 { legacy() }\n");
    const auto warned = invoke({"check", warnings.string(), "--emit-sema-json"});
    const auto warning = keel::sema::JsonReader(warned.out).read().at("diagnostics").items().at(0);
    require(warned.status == 0 && warning.at("severity").text() == "warning" && warned.err.empty(),
            "the semantic snapshot must retain warnings and keep stdout machine-readable");
    const auto header = fixtures.path / "public.h";
    check({"build", source.string(), "--emit-c-header", header.string()});
    const auto declarations = read(header);
    for (const auto declaration : {"int64_t double_value(int64_t value);", "uint64_t lanes[2][3];",
                                   "void *data;", "const Packet *read_packet(const Packet *packet);"}) {
        require(declarations.find(declaration) != std::string::npos,
                "Stage-1 C header is missing " + std::string(declaration));
    }

    {
        const auto shared_fixture = fs::path(KEELC_FIXTURE_DIR) / "c_abi_shared_lib.keel";
        const auto library = fixtures.path /
#if defined(_WIN32)
            "keel_demo.dll";
#elif defined(__APPLE__)
            "libkeel_demo.dylib";
#else
            "libkeel_demo.so";
#endif
        const auto shared_header = fixtures.path / "keel_demo.h";
        check({"build", "--shared", "--verify-llvm", shared_fixture.string(), "-o", library.string(),
               "--emit-c-header=" + shared_header.string()});
        require(fs::is_regular_file(library) && fs::is_regular_file(shared_header),
                "build --shared must emit both the native library and C header");

        const auto default_output_dir = fixtures.path / "shared_default";
        fs::create_directories(default_output_dir);
        const auto default_library = default_output_dir /
#if defined(_WIN32)
            "c_abi_shared_lib.dll";
#elif defined(__APPLE__)
            "libc_abi_shared_lib.dylib";
#else
            "libc_abi_shared_lib.so";
#endif
        {
            const ScopedCurrentPath guard(default_output_dir);
            check({"build", "--shared", shared_fixture.string()});
        }
        require(fs::is_regular_file(default_library),
                "build --shared must use the platform default library name");

#if KEEL_TEST_LEGACY_STAGE0
        const auto stage0_library = fixtures.path /
#if defined(_WIN32)
            "keel_demo_stage0.dll";
#elif defined(__APPLE__)
            "libkeel_demo_stage0.dylib";
#else
            "libkeel_demo_stage0.so";
#endif
        const auto stage0_header = fixtures.path / "keel_demo_stage0.h";
        const auto stage0 = cli({"build", "--shared", shared_fixture.string(), "-o",
                                 stage0_library.string(), "--emit-c-header", stage0_header.string()});
        require(stage0.status == 0 && fs::is_regular_file(stage0_library) &&
                    fs::is_regular_file(stage0_header),
                "the C++ driver --shared path must emit both outputs: " + stage0.err);
        const auto stage0_declarations = read(stage0_header);
        require(stage0_declarations.find("int64_t keel_fib_runtime(int64_t n);") != std::string::npos,
                "the C++ driver shared header is missing keel_fib_runtime");
#endif

        const auto shared_declarations = read(shared_header);
        for (const auto declaration : {
                 "struct CPoint {",
                 "int64_t keel_mul(int64_t a, int64_t b);",
                 "CPoint keel_point_add(CPoint a, CPoint b);",
                 "int64_t keel_fib_runtime(int64_t n);",
                 "void keel_scale_ptr(CPoint *p, int64_t factor);",
             }) {
            require(shared_declarations.find(declaration) != std::string::npos,
                    "shared C header is missing " + std::string(declaration));
        }

        const auto run_process = [&](const std::string& program,
                                     const std::vector<std::string>& arguments) {
            const auto stdout_path = (fixtures.path / "process.stdout").string();
            const auto stderr_path = (fixtures.path / "process.stderr").string();
            fs::remove(stdout_path);
            fs::remove(stderr_path);
            std::vector<llvm::StringRef> argv{program};
            for (const auto& argument : arguments) argv.emplace_back(argument);
            const std::array<std::optional<llvm::StringRef>, 3> streams{
                std::nullopt, stdout_path, stderr_path};
            std::string error;
            const auto status =
                llvm::sys::ExecuteAndWait(program, argv, std::nullopt, streams, 60, 0, &error);
            return CommandResult{status, read(stdout_path), read(stderr_path)};
        };
        const auto find_program = [&](const std::string& name) {
            const auto path = llvm::sys::findProgramByName(name);
            require(static_cast<bool>(path), "cannot find `" + name + "` on PATH");
            return *path;
        };

#if defined(_WIN32)
        const auto nm = run_process(find_program("dumpbin"), {"/exports", library.string()});
        require(nm.status == 0, "dumpbin could not inspect the shared library: " + nm.err);
        for (const auto* symbol : {"keel_mul", "keel_point_add", "keel_fib_runtime", "keel_scale_ptr"})
            require(nm.out.find(symbol) != std::string::npos,
                    std::string("shared library is missing export ") + symbol);
        require(nm.out.find(" main") == std::string::npos,
                "shared library must not export main");
#elif defined(__APPLE__)
        const auto nm = run_process(find_program("nm"), {"-gU", library.string()});
        require(nm.status == 0, "nm could not inspect the shared library: " + nm.err);
        for (const auto* symbol : {
                 "_keel_mul", "_keel_point_add", "_keel_fib_runtime", "_keel_scale_ptr"}) {
            require(nm.out.find(symbol) != std::string::npos,
                    std::string("shared library is missing export ") + symbol);
        }
        require(nm.out.find("_main") == std::string::npos,
                "shared library must not export main");
#else
        const auto nm = run_process(find_program("nm"), {"-D", "--defined-only", library.string()});
        require(nm.status == 0, "nm could not inspect the shared library: " + nm.err);
        for (const auto* symbol : {
                 "keel_mul", "keel_point_add", "keel_fib_runtime", "keel_scale_ptr"}) {
            require(nm.out.find(symbol) != std::string::npos,
                    std::string("shared library is missing export ") + symbol);
        }
        require(nm.out.find(" main") == std::string::npos,
                "shared library must not export main");
#endif
        require(nm.out.find("keel_fn_") == std::string::npos &&
                    nm.out.find("keel_arena_") == std::string::npos &&
                    nm.out.find("keel_chunk_") == std::string::npos,
                "shared library must not publish Keel implementation symbols");

        const auto main_source = fixtures.write(
            "shared_with_main.keel",
            "@export\n"
            "fn shared_value(value: i64) -> i64 { value + 1 }\n"
            "fn main() -> i64 { return 7 }\n");
        const auto main_library = fixtures.path /
#if defined(_WIN32)
            "shared_with_main.dll";
#elif defined(__APPLE__)
            "libshared_with_main.dylib";
#else
            "libshared_with_main.so";
#endif
        check({"build", "--shared", main_source.string(), "-o", main_library.string()});
#if defined(__APPLE__)
        const auto main_nm = run_process(find_program("nm"), {"-gU", main_library.string()});
        require(main_nm.status == 0 && main_nm.out.find("_shared_value") != std::string::npos &&
                    main_nm.out.find("_main") == std::string::npos,
                "shared libraries must not emit a C main wrapper");
#elif !defined(_WIN32)
        const auto main_nm =
            run_process(find_program("nm"), {"-D", "--defined-only", main_library.string()});
        require(main_nm.status == 0 && main_nm.out.find("shared_value") != std::string::npos &&
                    main_nm.out.find(" main") == std::string::npos,
                "shared libraries must not emit a C main wrapper");
#endif

        struct CPoint {
            int64_t x;
            int64_t y;
        };
        std::string load_error;
        const auto handle = open_shared_library(library, load_error);
        require(handle != nullptr, "dynamic load failed: " + load_error);
        const auto multiply =
            shared_function<int64_t (*)(int64_t, int64_t)>(handle, "keel_mul");
        const auto point_add =
            shared_function<CPoint (*)(CPoint, CPoint)>(handle, "keel_point_add");
        const auto fibonacci =
            shared_function<int64_t (*)(int64_t)>(handle, "keel_fib_runtime");
        const auto scale =
            shared_function<void (*)(CPoint*, int64_t)>(handle, "keel_scale_ptr");
        require(multiply(6, 7) == 42, "shared primitive export returned the wrong value");
        const auto sum = point_add(CPoint{1, 2}, CPoint{3, 4});
        require(sum.x == 4 && sum.y == 6,
                "shared @repr(c) aggregate export returned the wrong value");
        require(fibonacci(10) == 89,
                "shared runtime export failed without a generated main");
        CPoint scaled{5, -3};
        scale(&scaled, 4);
        require(scaled.x == 20 && scaled.y == -12,
                "shared raw-pointer export did not mutate the host aggregate");
        close_shared_library(handle);

#if !defined(_WIN32)
        const auto c_host = fixtures.write("shared_host.c", R"(
#include "keel_demo.h"
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>

typedef int64_t (*mul_fn)(int64_t, int64_t);
typedef CPoint (*point_add_fn)(CPoint, CPoint);
typedef int64_t (*fib_fn)(int64_t);
typedef void (*scale_fn)(CPoint*, int64_t);

int main(int argc, char** argv) {
    if (argc != 2) return 10;
    void* library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!library) {
        fprintf(stderr, "%s\n", dlerror());
        return 11;
    }
    mul_fn multiply = (mul_fn)dlsym(library, "keel_mul");
    point_add_fn point_add = (point_add_fn)dlsym(library, "keel_point_add");
    fib_fn fibonacci = (fib_fn)dlsym(library, "keel_fib_runtime");
    scale_fn scale = (scale_fn)dlsym(library, "keel_scale_ptr");
    if (!multiply || !point_add || !fibonacci || !scale) return 12;
    if (multiply(6, 7) != 42) return 13;
    CPoint sum = point_add((CPoint){1, 2}, (CPoint){3, 4});
    if (sum.x != 4 || sum.y != 6) return 14;
    if (fibonacci(10) != 89) return 15;
    CPoint scaled = {5, -3};
    scale(&scaled, 4);
    if (scaled.x != 20 || scaled.y != -12) return 16;
    return 0;
}
)");
        const auto c_executable = fixtures.path / "shared_host";
        std::vector<std::string> cc_arguments{
            "-std=c11", "-I", fixtures.path.string(), c_host.string(), "-o", c_executable.string()};
#if !defined(_WIN32) && !defined(__APPLE__)
        cc_arguments.push_back("-ldl");
#endif
        const auto compiled_c = run_process(find_program("cc"), cc_arguments);
        require(compiled_c.status == 0,
                "cc could not compile the dlopen host: " + compiled_c.err);
        const auto c_result = run_process(c_executable.string(), {library.string()});
        require(c_result.status == 0,
                "C dlopen host rejected the shared library: " + c_result.err);
#endif

        const auto python = fixtures.write("shared_ctypes.py", R"(
import ctypes
import sys

library = ctypes.CDLL(sys.argv[1])

class CPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int64), ("y", ctypes.c_int64)]

library.keel_mul.argtypes = [ctypes.c_int64, ctypes.c_int64]
library.keel_mul.restype = ctypes.c_int64
assert library.keel_mul(6, 7) == 42

library.keel_point_add.argtypes = [CPoint, CPoint]
library.keel_point_add.restype = CPoint
point = library.keel_point_add(CPoint(1, 2), CPoint(3, 4))
assert (point.x, point.y) == (4, 6)

library.keel_fib_runtime.argtypes = [ctypes.c_int64]
library.keel_fib_runtime.restype = ctypes.c_int64
assert library.keel_fib_runtime(10) == 89

library.keel_scale_ptr.argtypes = [ctypes.POINTER(CPoint), ctypes.c_int64]
library.keel_scale_ptr.restype = None
scaled = CPoint(5, -3)
library.keel_scale_ptr(ctypes.byref(scaled), 4)
assert (scaled.x, scaled.y) == (20, -12)
)");
        const auto python_result =
            run_process(find_program("python3"), {python.string(), library.string()});
        require(python_result.status == 0,
                "Python ctypes rejected the shared library: " + python_result.err);
    }

    const auto invalid_alias = fixtures.write(
        "invalid_export_alias.keel",
        "@export(name: \"a\", symbol: \"b\")\n"
        "fn f() -> i64 { 1 }\n");
    const auto alias_result = invoke({"check", invalid_alias.string()});
    require(alias_result.status == 1 && alias_result.err.find("E0817") != std::string::npos,
            "duplicate export name/symbol aliases must report E0817");
    const auto duplicate_export = fixtures.write(
        "duplicate_export.keel",
        "@export(\"dup\")\n"
        "fn f() -> i64 { 1 }\n"
        "@export(\"dup\")\n"
        "fn g() -> i64 { 2 }\n");
    const auto duplicate_result = invoke({"check", duplicate_export.string()});
    require(duplicate_result.status == 1 &&
                duplicate_result.err.find("E0818") != std::string::npos,
            "duplicate positional exports must report E0818");
    const auto invalid_signature = fixtures.write(
        "invalid_export_signature.keel",
        "@export(name: \"keel_alias\")\n"
        "fn f(value: Option[i64]) -> i64 { 1 }\n");
    const auto signature_result = invoke({"check", invalid_signature.string()});
    require(signature_result.status == 1 &&
                signature_result.err.find("E0817") != std::string::npos,
            "non-C-ABI export parameters must report E0817");

    const auto bindings = fixtures.path / "bindings.keel";
    check({"bindgen", header.string(), "-o", bindings.string()});
    check({"check", bindings.string()});
    require(check({"check", source.string(), "--emit-llvm", "-O3"}).find("@double_value") != std::string::npos,
            "Stage-1 KIR must emit LLVM IR");
    const auto string_index = fixtures.write("string_index.keel", R"(
extern "c" fn keel_str_byte_len(text: String) -> i64
fn sum_bytes(text: String) -> i64 {
    let length = unsafe { keel_str_byte_len(text) }
    let mut sum = 0
    for i in 0..length { sum += text[i] as i64 }
    return sum
}
fn main() -> i64 { return sum_bytes("abc") }
)");
    const auto index_ir = check({"check", string_index.string(), "--emit-llvm", "-O0"});
    require(index_ir.find("@keel_str_byte_at") == std::string::npos &&
                index_ir.find("@keel_str_byte_len") != std::string::npos,
            "String indexing must lower to native slice access, not keel_str_byte_at");
    require(index_ir.find("memory(argmem: read)") != std::string::npos &&
                index_ir.find("nounwind") != std::string::npos &&
                index_ir.find("willreturn") != std::string::npos,
            "keel_str_byte_len must be declared read-only, non-throwing and total");
    const auto graph = check({"check", source.string(), "--emit-mgr-graph=json"});
    (void)keel::sema::JsonReader(graph).read();

    const auto native = fixtures.write("native-pointer.keel", R"(
extern "c" fn strchr(s: String, byte: i32) -> *u8
extern "c" fn malloc(size: usize) -> *mut i64
extern "c" fn free(ptr: *mut void)
fn main() -> i64 {
    unsafe {
        let byte = strchr("foo", 102)
        let memory = malloc(8)
        *memory = 40
        *memory += 2
        let value = *memory
        free(memory as *mut void)
        let missing = Some(strchr("foo", 122))
        let tagged = match missing { .Some(_) => true, .None => false }
        let expected: u8 = 102
        if *byte == expected && value == 42 && tagged { 0 } else { 1 }
    }
}
)");
    check({"run", native.string(), "-O0"});
    check({"run", native.string(), "-O3"});
    const auto unsafe_calls = fixtures.write("unsafe-calls.keel", R"(
extern "c" fn external()
extern "c" fn invalid(slice: []u8)
fn direct() { external() }
fn indirect() { let call = external; call() }
fn load(p: *i64) -> i64 { *p }
fn write(p: *i64) { unsafe { *p = 1 } }
)");
    const auto unsafe_result = invoke({"check", unsafe_calls.string(), "--format=json"});
    require(unsafe_result.status == 1, "Stage-1 must reject unsafe C operations");
    for (const auto code : {"E0223", "E0224", "E0226", "E0203", "function value requires"}) {
        require(unsafe_result.out.find(code) != std::string::npos,
                "Stage-1 FFI diagnostics are missing " + std::string(code) + ": " + unsafe_result.out);
    }
    const auto c_module = fixtures.write("native_module.keel",
        "package native_module\npub extern \"c\" fn imported_native(p: *mut void)\n");
    const auto metadata = check({"check", c_module.string(), "--emit-bmeta"});
    require(metadata.find("\"extern_abi\":\"c\"") != std::string::npos, "metadata must retain the C calling contract");
    fs::remove(c_module);
    fixtures.write("native_module.bmeta", metadata);
    const auto c_consumer = fixtures.write("native_consumer.keel",
        "import native_module\nfn call(p: *mut void) { imported_native(p) }\n");
    const auto imported = invoke({"check", c_consumer.string(), "--format=json"});
    require(imported.status == 1 && imported.out.find("E0224") != std::string::npos,
            "a metadata import must retain the extern C unsafe requirement");
    const auto bundled = fixtures.write("bootstrap-ffi.keel",
        "import std.cache\nimport std.math\nfn main() {}\n");
    check({"check", bundled.string()});

    const auto unresolved = fixtures.write("unresolved.keel",
        "fn main() -> Unknown { return missing().field + 1 }\n");
    require(check({"check", unresolved.string(), "--syntax-only", "--dump-ast"}).find("(fn main") != std::string::npos &&
            invoke({"check", unresolved.string()}).status == 1,
            "syntax-only must parse bodies independently of their semantic errors");
    const auto malformed = fixtures.write("malformed.keel",
        "fn main() -> Unknown { return missing().field + }\n");
    const auto invalid = invoke({"check", malformed.string(), "--syntax-only", "--format=json"});
    const auto diagnostic = keel::sema::JsonReader(invalid.out).read().at("diagnostics").items().at(0);
    require(invalid.status == 1 && diagnostic.at("code").text() == "E0101" &&
            diagnostic.at("offset").number<int>() > 30, "syntax-only must report errors after unresolved names");

    const auto project = fixtures.path / "public project";
    const auto dependency = fixtures.path / "support";
    check({"init", project.string()});
    check({"init", dependency.string(), "--lib"});
    std::ofstream(dependency / "src/lib.keel") << "package support\npub fn answer() -> i64 { return 42 }\n";
    std::ofstream(project / "keel.mod") << R"(.{name: "public_project", deps: .{support: .{path: "../support"}}})";
    std::ofstream(project / "src/main.keel") << R"(package public_project
import support
extern "c" fn keel_argv(index: i64) -> String
fn main() -> i64 {
    assert_eq(answer(), 42)
    println(unsafe { keel_argv(1) })
    return 0
}
)";
    check({"fetch", project.string()});
    require(fs::is_regular_file(project / "keel.lock"), "fetch must publish the offline dependency lock");
    check({"fetch", project.string(), "--offline"});
    check({"check", project.string()});
    check({"build", project.string(), "--release"});
#if defined(_WIN32)
    const auto app = "public_project.exe";
#else
    const auto app = "public_project";
#endif
    require(fs::is_regular_file(project / "keel-out/bin" / app), "missing project binary");
    require(check({"run", project.string(), "-O0", "--", "literal space & apostrophe '"}) ==
            "literal space & apostrophe '\n", "Stage-1 run must pass literal arguments to the child");
    require(check({"test", project.string(), "-O3"}).find("[PASS] arithmetic") != std::string::npos,
            "Stage-1 test must discover project tests");

    std::string lsp;
    for (const std::string_view body : {
             R"({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})",
             R"({"jsonrpc":"2.0","id":2,"method":"shutdown"})",
             R"({"jsonrpc":"2.0","method":"exit"})"}) {
        lsp += "Content-Length: " + std::to_string(body.size()) + "\r\n\r\n" + std::string(body);
    }
    const auto server = invoke({"lsp"}, lsp);
    require(server.status == 0 && server.out.starts_with("Content-Length: ") &&
            server.out.find("\"hoverProvider\":true") != std::string::npos &&
            server.out.find("\"id\":2,\"result\":null") != std::string::npos,
            "public keelc must dispatch an LSP stdio session");
}

#if KEEL_TEST_LEGACY_STAGE0
void test_project_cli(const FixtureDirectory& fixtures) {
    const auto project = fixtures.path / "my-project";
    const auto initialized = cli({"init", project.string()});
    require(initialized.status == 0, "project init failed: " + initialized.err);
    const auto main = read(project / "src/main.keel");
    require(main.find("package my_project") != std::string::npos, "expected a valid package name");
    require(cli({"init", project.string()}).status != 0 && read(project / "src/main.keel") == main,
            "init must preserve existing sources");
    const auto occupied = fixtures.path / "occupied";
    fs::create_directories(occupied / "tests");
    std::ofstream(occupied / "tests/main_test.keel") << "existing";
    require(cli({"init", occupied.string()}).status != 0 && !fs::exists(occupied / "keel.mod") &&
            read(occupied / "tests/main_test.keel") == "existing", "init must preflight the test file");

    const auto built = cli({"build", project.string()});
#if defined(_WIN32)
    const auto binary = "my_project.exe";
#else
    const auto binary = "my_project";
#endif
    require(built.status == 0 && fs::is_regular_file(project / "keel-out/bin" / binary),
            "project build failed: " + built.err);
    std::ofstream(project / "src/helper.keel") << "package helper\npub fn answer() -> i64 { 42 }\n";
    std::ofstream(project / "tests/extra_test.keel") <<
        "import helper\ntest \"extra\" { assert_eq(answer(), 42) }\n";
    std::ofstream(project / ".keelc_stage0.o") << "keep object";
    std::ofstream(project / ".keelc_run_bin") << "keep binary";
    require(cli({"test", project.string()}).status == 0, "explicit project test failed");
    struct RestoreDirectory {
        fs::path path = fs::current_path();
        ~RestoreDirectory() { fs::current_path(path); }
    } restore;
    fs::current_path(project / "src");
    require(cli({"run"}).status == 0, "run should find the ancestor manifest");
    require(cli({"test"}).status == 0, "test should find the ancestor manifest");
    require(read(project / ".keelc_stage0.o") == "keep object" &&
            read(project / ".keelc_run_bin") == "keep binary", "project commands must isolate temporary artifacts");
    std::ofstream(project / "tests/extra_test.keel") << "test \"extra\" { missing() }\n";
    const auto failed = cli({"test"});
    require(failed.status != 0 && failed.err.find("extra_test.keel") != std::string::npos,
            "project test must discover additional test files");
}

void test_lsp(const FixtureDirectory& fixtures) {
    const auto path = fixtures.path / "unsaved file.keel";
    auto uri = path.generic_string();
#if defined(_WIN32)
    uri.insert(0, "/");
#endif
    for (std::size_t space = 0; (space = uri.find(' ', space)) != std::string::npos; space += 3)
        uri.replace(space, 1, "%20");
    uri = "\"file://" + uri + "\"";
    std::string session;
    const auto frame = [&](const std::string& content) {
        session += "Content-Length: " + std::to_string(content.size()) + "\r\n\r\n" + content;
    };
    frame(R"({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})");
    frame(R"({"jsonrpc":"2.0","method":"initialized","params":{}})");
    frame(R"({"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{"uri":)" + uri +
          R"(,"version":1,"languageId":"keel","text":"fn main() -> i64 { missing }\n"}}})");
    frame(R"({"jsonrpc":"2.0","method":"textDocument/didChange","params":{"textDocument":{"uri":)" + uri +
          R"(,"version":2},"contentChanges":[{"text":"/// Returns the answer.\nfn answer()->i64{42}\nfn main()->i64{answer()}\n"}]}})");
    frame(R"({"jsonrpc":"2.0","id":"hover","method":"textDocument/hover","params":{"textDocument":{"uri":)" + uri +
          R"(},"position":{"line":2,"character":16}}})");
    frame(R"({"jsonrpc":"2.0","id":3,"method":"textDocument/formatting","params":{"textDocument":{"uri":)" + uri +
          R"(},"options":{"tabSize":4,"insertSpaces":true}}})");
    frame(R"({"jsonrpc":"2.0","id":4,"method":"shutdown"})");
    frame(R"({"jsonrpc":"2.0","method":"exit"})");
    const auto server = cli({"lsp"}, session);
    require(server.status == 0 && server.err.empty() && !fs::exists(path), "LSP session or overlay failed");

    std::istringstream output(server.out);
    const auto response = [&] {
        std::string length, boundary;
        require(static_cast<bool>(std::getline(output, length)) && length.starts_with("Content-Length: "),
                "LSP output must be framed");
        require(static_cast<bool>(std::getline(output, boundary)) && boundary == "\r", "LSP frame separator");
        std::string body(std::stoul(length.substr(16)), '\0');
        require(static_cast<bool>(output.read(body.data(), static_cast<std::streamsize>(body.size()))),
                "LSP frame length mismatch");
        return body;
    };
    const auto init = response();
    const auto capabilities = keel::sema::JsonReader(init).read().at("result").at("capabilities");
    require(capabilities.at("textDocumentSync").number<int>() == 1 &&
            capabilities.at("hoverProvider").flag() && capabilities.at("documentFormattingProvider").flag(),
            "LSP must advertise implemented capabilities");
    const auto open = response();
    const auto opened = keel::sema::JsonReader(open).read();
    const auto& errors = opened.at("params").at("diagnostics").items();
    require(opened.at("method").text() == "textDocument/publishDiagnostics" && errors.size() == 1 &&
            errors[0].at("code").text() == "E0201" && errors[0].at("message").text().find("missing") != std::string::npos &&
            errors[0].at("range").at("start").at("line").number<int>() == 0 &&
            errors[0].at("range").at("start").at("character").number<int>() == 19,
            "LSP error should contain its source range, code and message: " + open);
    const auto change = response();
    const auto cleared = keel::sema::JsonReader(change).read().at("params");
    require(cleared.at("version").number<int>() == 2 &&
            std::holds_alternative<keel::sema::Json::Array>(cleared.at("diagnostics").value) &&
            cleared.at("diagnostics").items().empty(), "LSP must clear the previous diagnostics");
    const auto hovered = response();
    const auto hover = keel::sema::JsonReader(hovered).read();
    const auto markup = hover.at("result").at("contents").at("value").text();
    require(hover.at("id").text() == "hover" && markup.find("fn answer() -> i64") != std::string::npos &&
            markup.find("Returns the answer.") != std::string::npos, "hover should include signature and docs: " + hovered);
    const auto formatted = response();
    const auto edits = keel::sema::JsonReader(formatted).read().at("result").items();
    const auto on_disk = fixtures.write("canonical.keel",
        "/// Returns the answer.\nfn answer()->i64{42}\nfn main()->i64{answer()}\n");
    require(cli({"fmt", on_disk.string()}).status == 0 && edits.size() == 1 &&
            edits[0].at("newText").text() == read(on_disk), "formatting edit should match keelc fmt");
    const auto stopped = response();
    const auto shutdown = keel::sema::JsonReader(stopped).read();
    require(shutdown.at("id").number<int>() == 4 && shutdown.at("result").source == "null" &&
            output.peek() == std::char_traits<char>::eof(), "LSP shutdown should finish with a null result");
}

void test_cli_optimization(const FixtureDirectory& fixtures) {
    const auto source = fixtures.write("optimization.keel", R"(
fn square(n: i64) -> i64 { return n * n }
fn main() -> i64 { return square(6) + 6 }
)");
    const auto binary = fixtures.path / "optimization.exe";
    const auto build = [&](std::initializer_list<std::string> flags) {
        std::vector<std::string> args{"build", source.string(), "--emit-llvm", "-o", binary.string()};
        args.insert(args.end(), flags.begin(), flags.end());
        const auto result = cli(std::move(args));
        require(result.status == 0 && fs::is_regular_file(binary), "optimized build failed: " + result.err);
        return result.out;
    };
    const auto debug = build({"-O0"});
    require(debug.find("call i64 @keel_fn_square") != std::string::npos &&
            build({"-O0", "--release"}) == debug, "explicit O0 must override the release track");
    require(build({"-O2"}).find("ret i64 42") != std::string::npos, "O2 must optimize the program");
    const auto release = build({"-O3"});
    require(release.find("ret i64 42") != std::string::npos &&
            build({"--opt=3"}) == release && build({"--release"}) == release,
            "O3, --opt=3 and --release must select the same optimization track");
}

void test_ffi_safety(const FixtureDirectory& fixtures) {
    const auto valid = fixtures.write("ffi.keel", R"(
@repr(.c)
pub struct Outer { inner: Inner; items: [2][3]u8; ptr: *mut void; name: String }
@repr(.c)
pub struct Inner { count: u64 }
pub extern "c" fn strchr(s: String, c: i32) -> *u8
extern "c" fn malloc(size: usize) -> *mut i64
extern "c" fn free(ptr: *mut void) -> void
fn main() -> i64 {
    unsafe {
        let p = strchr("foo", 102)
        let expected: u8 = 102
        let memory = malloc(8)
        *memory = 6 * 7
        let value = *memory
        free(memory as *mut void)
        let nullable = Some(strchr("foo", 122))
        let wrapped = match nullable { .Some(_) => true, .None => false }
        if *p == expected && value == 42 && wrapped { 0 } else { 1 }
    }
}
)");
    const auto run = cli({"run", valid.string()});
    require(run.status == 0, "C call and raw pointer load should run: " + run.err);

    const auto invalid = fixtures.write("ffi-errors.keel", R"(trait T { fn get(self) -> i64 }
enum E { A }
@repr(.c)
struct Bad {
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

    const auto bundled = fixtures.write("stage0-bundled-ffi.keel", "import std.cache\nfn main() {}\n");
    const auto bundled_checked = cli({"check", bundled.string()});
    require(bundled_checked.status == 0,
            "Stage-0 bundled FFI module must resolve: " + bundled_checked.err);

}

void test_c_interop(const FixtureDirectory& fixtures) {
    const auto source = fixtures.write("abi.keel", R"(
package abi
@repr(.c)
pub struct Outer {
    inner: Inner
    lanes: [2][3]u64
    title: String
    ptr: *mut void
}
@repr(.c)
@align(16)
pub struct Inner { value: f64; enabled: bool }
@repr(.c)
@align(2)
pub struct Natural { value: f64 }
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
    require(bytes.find("_Alignas(2)") == std::string::npos, "C11 cannot reduce a field's natural alignment");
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

    fixtures.write("c_dependency.keel", "@repr(.c)\npub struct DependencyOnly { value: u64 }\n");
    const auto unqualified = fixtures.write("unqualified.keel",
                                            "import c_dependency\n@repr(.c)\npub struct Local { n: u64 }\n");
    require(cli({"emit-header", unqualified.string(), "-o", duplicate.string()}).status == 0 &&
            read(duplicate).find("DependencyOnly") == std::string::npos,
            "an imported record should only appear if a local C declaration needs it");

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
pub trait Read {
    @no_suspend
    fn read(self) -> i64
}
/// Legacy entry point.
@pure
@no_alloc
@no_suspend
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
        require(occurrences(lint.out, "\"rule\":\"" + std::string(rule) + "\"") == 1,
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
    require(denied.status == 1 && occurrences(denied.out, "\"code\":\"E0809\"") == 2 &&
            denied.out.find("E0806") != std::string::npos && denied.out.find("E0805") != std::string::npos,
            "lint policy did not preserve deny, forbid, and nonblank reasons: " + denied.out);

    const auto inspect = cli({"inspect", source.string()});
    require(inspect.status == 0 && inspect.out.find("\"kind\":\"inspect\"") != std::string::npos &&
            inspect.out.find("\"snapshot_id\":\"") != std::string::npos &&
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

void test_semantic_query_session(const FixtureDirectory& fixtures) {
    keel::driver::SemanticQuerySession session;
    const auto producer = fixtures.write("meta_producer.keel", "package cache_dep\npub fn version() -> i64 { 1 }\n");
    const auto compiled = session.analyze(producer.string());
    require(compiled.value && compiled.value->bmeta(), "cannot emit dependency metadata");
    fixtures.write("cache_dep.bmeta", compiled.value->bmeta()->canonical_json);

    const auto user = fixtures.write("meta_user.keel", "import cache_dep\npub fn get() -> i64 { version() }\n");
    const auto other = fixtures.write("independent.keel", "pub fn independent() -> bool { true }\n");
    const auto first = session.analyze(user.string());
    const auto independent = session.analyze(other.string());
    require(first.value && first.value->bmeta() && independent.value && independent.value->bmeta(),
            "expected checked artifacts with metadata");
    const auto first_summary = first.value->bmeta();
    const auto unchanged = session.analyze(user.string());
    require(unchanged.snapshot->revision > first.snapshot->revision && unchanged.snapshot->id == first.snapshot->id &&
            unchanged.value == first.value && unchanged.value->bmeta() == first_summary,
            "unchanged sources must reuse the semantic artifact and its metadata");
    const auto before = session.stats();

    fixtures.write("meta_producer.keel", "package cache_dep\npub fn version() -> bool { true }\n");
    const auto recompiled = session.analyze(producer.string());
    require(recompiled.value && recompiled.value->bmeta(), "cannot emit revised dependency metadata");
    fixtures.write("cache_dep.bmeta", recompiled.value->bmeta()->canonical_json);
    const auto invalidated = session.analyze(user.string());
    require(invalidated.snapshot->id != first.snapshot->id && invalidated.value != first.value &&
            invalidated.value->diagnostics.has_errors() && !invalidated.value->bmeta() &&
            first.value->bmeta() == first_summary && !first.value->diagnostics.has_errors(),
            "changed .bmeta must invalidate only the new dependent view");
    require(session.analyze(other.string()).value == independent.value &&
            session.stats().cache_hits == before.cache_hits + 1 &&
            session.stats().recomputes == before.recomputes + 2,
            "unrelated entry should reuse its cached artifact");

    const auto late_user = fixtures.write("late_user.keel", "import late_lib\nfn main() {}\n");
    const auto missing = session.analyze(late_user.string());
    require(missing.value->diagnostics.has_errors(), "missing import should produce a diagnostic");
    fixtures.write("late_lib.keel", "package late_lib\npub fn found() -> bool { true }\n");
    const auto resolved = session.analyze(late_user.string());
    require(resolved.value != missing.value && !resolved.value->diagnostics.has_errors() &&
            session.latest()->snapshot == resolved.snapshot && session.latest()->value == resolved.value,
            "newly resolvable dependencies must replace a negative result atomically");

    keel::driver::SemanticQueryOptions target;
    target.target_triple = "aarch64-unknown-linux-gnu";
    const auto reconfigured = session.analyze(other.string(), target);
    require(reconfigured.snapshot->id != independent.snapshot->id && reconfigured.value != independent.value,
            "semantic configuration must participate in the cache key");

    std::stop_source stopped;
    stopped.request_stop();
    const auto cancelled = session.analyze(user.string(), {}, stopped.get_token());
    require(!cancelled.snapshot && !cancelled.value && session.latest()->snapshot == reconfigured.snapshot,
            "cancelled loads must not publish a snapshot");
}
#endif

}  // namespace

int main(int argc, char** argv) {
    try {
        const FixtureDirectory fixtures;
        require(argc == 2, "expected the public keelc path from CTest");
        test_public_cli(fixtures, argv[1]);
#if KEEL_TEST_LEGACY_STAGE0
        test_query_engine();
        test_project_cli(fixtures);
        test_lsp(fixtures);
        test_cli_optimization(fixtures);
        test_ffi_safety(fixtures);
        test_c_interop(fixtures);
        test_semantic_tooling(fixtures);
        test_semantic_query_session(fixtures);
#endif
        std::cout << "tooling and FFI tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
