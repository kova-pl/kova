#include "keel/shim/llvm_lld_shim.h"

#include <llvm/ADT/SmallString.h>
#include <llvm/Object/ObjectFile.h>
#include <llvm/Object/Wasm.h>
#include <llvm/Support/Error.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/Program.h>

#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

constexpr std::string_view neutral_ir = "define i32 @main() { ret i32 37 }\n";

constexpr std::string_view coroutine_ir = R"(
declare token @llvm.coro.id(i32, ptr, ptr, ptr)
declare ptr @llvm.coro.begin(token, ptr)
declare i8 @llvm.coro.suspend(token, i1)
declare void @llvm.coro.end(ptr, i1, token)
declare void @on_resume()

define ptr @seed_coro(ptr %frame) presplitcoroutine {
entry:
  %id = call token @llvm.coro.id(i32 0, ptr null, ptr null, ptr null)
  %handle = call ptr @llvm.coro.begin(token %id, ptr %frame)
  %state = call i8 @llvm.coro.suspend(token none, i1 false)
  switch i8 %state, label %suspended [i8 0, label %resumed
                                     i8 1, label %suspended]
resumed:
  call void @on_resume()
  br label %suspended
suspended:
  call void @llvm.coro.end(ptr %handle, i1 false, token none)
  ret ptr %handle
}
)";

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

class TestDirectory {
public:
    TestDirectory() {
        llvm::SmallString<128> path;
        const auto error = llvm::sys::fs::createUniqueDirectory("keel llvm shim", path);
        require(!error, "create test directory: " + error.message());
        path_ = std::string(path);
    }

    ~TestDirectory() {
        std::error_code error;
        std::filesystem::remove_all(path_, error);
    }

    std::string file(std::string_view name) const { return (path_ / name).generic_string(); }

private:
    std::filesystem::path path_;
};

void compile(std::string_view ir, const KeelLlvmCompileConfig& cfg, const std::string& object) {
    char error[4096] = "stale diagnostic";
    const auto rc = keel_llvm_compile_ll_to_obj(ir.data(), ir.size(), &cfg, object.c_str(), error, sizeof error);
    require(rc == 0, "compile " + object + ": " + error);
    require(error[0] == '\0', "compile left a stale diagnostic");
}

llvm::object::OwningBinary<llvm::object::ObjectFile> read_object(const std::string& path) {
    auto object = llvm::object::ObjectFile::createObjectFile(path);
    if (!object) throw std::runtime_error("read " + path + ": " + llvm::toString(object.takeError()));
    return std::move(*object);
}

void test_compile_errors(const TestDirectory& dir) {
    const auto object = dir.file("invalid.o");
    const KeelLlvmCompileConfig cfg = {KEEL_LLVM_COMPILE_CONFIG_VERSION, nullptr, nullptr, nullptr, 0, 0, 0};
    char error[4096] = {};
    constexpr std::string_view invalid = "define i32 @broken(";
    auto rc = keel_llvm_compile_ll_to_obj(invalid.data(), invalid.size(), &cfg, object.c_str(), error, sizeof error);
    require(rc != 0 && std::string_view(error).contains("seed.ll:"), "missing LLVM parser diagnostic");

    constexpr std::string_view invalid_ssa = R"(
define i32 @broken(i1 %cond) {
entry:
  br i1 %cond, label %left, label %join
left:
  %value = add i32 1, 2
  br label %join
join:
  ret i32 %value
}
)";
    rc = keel_llvm_compile_ll_to_obj(invalid_ssa.data(), invalid_ssa.size(), &cfg, object.c_str(), error, sizeof error);
    require(rc != 0 && std::string_view(error).contains("does not dominate"), "missing LLVM verifier diagnostic");
    require(!std::filesystem::exists(object), "invalid IR produced an object file");

    auto future_cfg = cfg;
    ++future_cfg.version;
    char short_error[5] = {};
    rc = keel_llvm_compile_ll_to_obj(neutral_ir.data(), neutral_ir.size(), &future_cfg, object.c_str(),
                                   short_error, sizeof short_error);
    require(rc != 0 && std::string_view(short_error, 5) == std::string_view("unsu\0", 5),
            "diagnostic was not truncated and terminated");
}

void test_fatal_codegen_error(const TestDirectory& dir) {
    const auto object = dir.file("fatal-codegen.o");
    constexpr std::string_view ir = R"(
declare i64 @llvm.read_register.i64(metadata)
define i64 @read_rbp() {
  %reg = call i64 @llvm.read_register.i64(metadata !0)
  ret i64 %reg
}
!0 = !{!"rbp"}
)";
    const KeelLlvmCompileConfig cfg = {
        KEEL_LLVM_COMPILE_CONFIG_VERSION, "x86_64-unknown-linux-gnu", nullptr, nullptr, 0, 0, 0,
    };
    char error[4096] = {};
    const auto rc = keel_llvm_compile_ll_to_obj(ir.data(), ir.size(), &cfg, object.c_str(), error, sizeof error);
    require(rc != 0 && std::string_view(error).contains("rbp is allocatable"),
            std::string("missing LLVM fatal codegen diagnostic: ") + error);
    require(!std::filesystem::exists(object), "fatal LLVM codegen produced an object file");
    compile(neutral_ir, cfg, object);
    require(read_object(object).getBinary()->isELF(), "compile failed to recover after fatal LLVM codegen");
}

void test_target_description() {
    const std::string host = keel_llvm_describe_target(nullptr);
    require(host.contains(" 64 e") && host == keel_llvm_describe_target(""),
            "missing little-endian native target description");
    const std::string_view wasm = keel_llvm_describe_target("wasm32-unknown-unknown");
    require(wasm.starts_with("wasm32-unknown-unknown 32 e"), "incorrect wasm32 data layout");
    require(std::string_view(keel_llvm_describe_target("wasm32-wasip2")).starts_with("wasm32-unknown-wasip2 32 e"),
            "WASI Preview 2 alias selected the wrong target");
    require(keel_llvm_is_host_target("") == 1 && keel_llvm_is_host_target("wasm32-wasip2") == 0,
            "incorrect host target compatibility");
    require(std::string_view(keel_llvm_describe_target("invalid-unknown-unknown")).empty(),
            "unsupported target returned a description");
    require(host == keel_llvm_describe_target(nullptr), "target query failed to recover");
}

void test_object_formats(const TestDirectory& dir) {
    using llvm::object::ObjectFile;
    const struct {
        const char* triple;
        bool (ObjectFile::*matches_format)() const;
    } targets[] = {
        {"x86_64-unknown-linux-gnu", &ObjectFile::isELF},
        {"x86_64-apple-macosx14.0", &ObjectFile::isMachO},
        {"x86_64-pc-windows-msvc", &ObjectFile::isCOFF},
        {"wasm32-unknown-unknown", &ObjectFile::isWasm},
    };

    // The byte after the borrowed range is present and starts invalid IR.
    const std::string padded = std::string(neutral_ir) + "invalid trailing input";
    for (const auto& [triple, matches_format] : targets) {
        KeelLlvmCompileConfig cfg = {KEEL_LLVM_COMPILE_CONFIG_VERSION, triple, nullptr, nullptr, 1, 0, 0};
        const auto path = dir.file(std::string(triple) + ".o");
        compile(std::string_view(padded.data(), neutral_ir.size()), cfg, path);
        const auto object = read_object(path);
        require((object.getBinary()->*matches_format)() && object.getBinary()->isRelocatableObject(),
                "wrong object format for " + std::string(triple));

        cfg.portable_seed_override = 1;
        for (int level : {0, 2}) {
            cfg.opt_level = level;
            const auto coro_path = dir.file(std::string(triple) + "-coro-O" + std::to_string(level) + ".o");
            compile(coroutine_ir, cfg, coro_path);
            const auto coro_object = read_object(coro_path);
            bool found_resume = false;
            for (const auto& symbol : coro_object.getBinary()->symbols()) {
                auto name = symbol.getName();
                if (!name) throw std::runtime_error(llvm::toString(name.takeError()));
                found_resume |= name->ends_with("seed_coro.resume");
            }
            require(found_resume, "CoroSplit did not emit a resume function in " + coro_path);
        }
    }
}

void test_portable_layout(const TestDirectory& dir) {
    constexpr std::string_view ir = R"(
target triple = "x86_64-unknown-linux-gnu"
target datalayout = "e-p:64:64"
@pointer_stride = constant i32 ptrtoint (ptr getelementptr (ptr, ptr null, i32 1) to i32)
)";
    const KeelLlvmCompileConfig cfg = {
        KEEL_LLVM_COMPILE_CONFIG_VERSION, "wasm32-unknown-unknown", nullptr, nullptr, 3, 0, 1,
    };
    const auto path = dir.file("portable-layout.o");
    compile(ir, cfg, path);
    const auto object = read_object(path);
    const auto* wasm = llvm::dyn_cast<llvm::object::WasmObjectFile>(object.getBinary());
    require(wasm && wasm->dataSegments().size() == 1, "missing portable Wasm data");
    const uint8_t wasm32_stride[] = {4, 0, 0, 0};
    require(wasm->dataSegments().front().Data.Content == llvm::ArrayRef(wasm32_stride),
            "portable seed retained the input's 64-bit pointer layout");
}

void link(int32_t flavor, const std::vector<std::string>& args) {
    std::vector<const char*> argv{"shim test"};
    for (const auto& arg : args) argv.push_back(arg.c_str());
    char error[4096] = "stale diagnostic";
    const auto rc = keel_lld_link(flavor, static_cast<int32_t>(argv.size()), argv.data(), error, sizeof error);
    require(rc == 0, std::string("LLD link failed: ") + error);
    require(error[0] == '\0', "link left a stale diagnostic");
}

void test_wasm_link(const TestDirectory& dir) {
    const auto object = dir.file("wasm32-unknown-unknown.o");
    const auto output = dir.file("linked.wasm");
    link(4, {"--no-entry", "--export=main", "-o", output, object});
    const auto module = read_object(output);
    const auto* wasm = llvm::dyn_cast<llvm::object::WasmObjectFile>(module.getBinary());
    require(wasm && !wasm->isRelocatableObject(), "LLD did not create a WebAssembly module");
    for (const auto& entry : wasm->exports()) {
        if (entry.Name == "main") return;
    }
    require(false, "linked Wasm module lacks the main export");
}

constexpr std::string_view native_ir =
#if defined(__linux__) && defined(__x86_64__)
    R"(define void @_start() noreturn {
      call void asm sideeffect "syscall", "{rax},{rdi},~{rcx},~{r11},~{memory}"(i64 60, i64 37)
      unreachable
    })";
#elif defined(__linux__) && defined(__aarch64__)
    R"(define void @_start() noreturn {
      call void asm sideeffect "svc #0", "{x8},{x0},~{memory}"(i64 93, i64 37)
      unreachable
    })";
#else
    neutral_ir;
#endif

std::vector<std::string> native_link_options([[maybe_unused]] const char* sdk) {
#if defined(__APPLE__)
#if defined(__aarch64__)
    constexpr auto arch = "arm64";
#else
    constexpr auto arch = "x86_64";
#endif
    return {"-arch", arch, "-platform_version", "macos", "14.0", "14.0", "-syslibroot", sdk, "-lSystem"};
#elif defined(_WIN32)
    return {"/entry:main", "/subsystem:console", "/nodefaultlib"};
#else
    return {"-e", "_start"};
#endif
}

void run(const std::string& program, llvm::ArrayRef<llvm::StringRef> args, int expected) {
    std::string error;
    const int rc = llvm::sys::ExecuteAndWait(program, args, std::nullopt, {}, 10, 0, &error);
    require(rc == expected, program + " exited with " + std::to_string(rc) + ": " + error);
}

void test_native_link(const TestDirectory& dir, const char* launcher, const char* sdk) {
    const auto object = dir.file("host.o");
    const auto executable = dir.file("native.exe");
    const KeelLlvmCompileConfig cfg = {KEEL_LLVM_COMPILE_CONFIG_VERSION, "", nullptr, nullptr, 3, 1, 1};
    compile(native_ir, cfg, object);

    const auto options = native_link_options(sdk);
    auto args = options;
#ifdef _WIN32
    args.push_back("/out:" + executable);
#else
    args.insert(args.end(), {"-o", executable});
#endif
    args.push_back(object);
    link(0, args);
    run(executable, {executable}, 37);

    const auto seed = dir.file("portable seed.ll");
    const auto response = dir.file("host args.rsp");
    const auto booted = dir.file("booted.exe");
    require(static_cast<bool>(std::ofstream(seed) << native_ir), "write launcher seed");
    std::ofstream rsp(response);
    for (const auto& option : options) rsp << std::quoted(option) << '\n';
    rsp.close();
    require(static_cast<bool>(rsp), "write launcher response file");
    const auto response_arg = "@" + response;
    run(launcher, {launcher, seed, booted, response_arg}, 0);
    run(booted, {booted}, 37);
}

void test_launcher_output_precedence(const TestDirectory& dir, const char* launcher, const char* sdk) {
    const auto seed = dir.file("output precedence.ll");
    require(static_cast<bool>(std::ofstream(seed) << native_ir), "write output precedence seed");

    const auto option_override = dir.file("option override.exe");
    const auto option_booted = dir.file("option booted.exe");
    auto option_args = native_link_options(sdk);
#ifdef _WIN32
    option_args.push_back("/out:" + option_override);
#else
    option_args.insert(option_args.end(), {"-o", option_override});
#endif
    std::vector<llvm::StringRef> option_launcher{launcher, seed, option_booted, "--link-args"};
    for (const auto& option : option_args) option_launcher.push_back(option);
    run(launcher, option_launcher, 0);
    require(std::filesystem::exists(option_booted), "--link-args overrode the requested output");
    require(!std::filesystem::exists(option_override), "--link-args wrote the overridden output");
    run(option_booted, {option_booted}, 37);

    const auto response_override = dir.file("response override.exe");
    const auto response_booted = dir.file("response booted.exe");
    const auto response = dir.file("output precedence.rsp");
    auto response_args = native_link_options(sdk);
#ifdef _WIN32
    response_args.push_back("/out:" + response_override);
#else
    response_args.insert(response_args.end(), {"-o", response_override});
#endif
    std::ofstream rsp(response);
    for (const auto& option : response_args) rsp << std::quoted(option) << '\n';
    rsp.close();
    require(static_cast<bool>(rsp), "write output precedence response file");
    const auto response_arg = "@" + response;
    run(launcher, {launcher, seed, response_booted, response_arg}, 0);
    require(std::filesystem::exists(response_booted), "response file overrode the requested output");
    require(!std::filesystem::exists(response_override), "response file wrote the overridden output");
    run(response_booted, {response_booted}, 37);
}

void test_link_errors() {
    const char* args[] = {"shim test", "--keel-invalid-test-option", "@keel-missing-test-args.rsp"};
    for (int32_t flavor : {0, 1, 2, 3, 4}) {
        char error[4096] = {};
        const auto rc = keel_lld_link(flavor, 3, args, error, sizeof error);
        require(rc != 0 && std::string_view(error).contains("keel-"),
                "missing LLD diagnostic for flavor " + std::to_string(flavor) + ": " + error);
    }
}

} // namespace

int main(int argc, char** argv) {
    try {
        require(argc == 3, "expected the LLVM seed launcher and macOS SDK path");
        const TestDirectory dir;
        test_compile_errors(dir);
        test_fatal_codegen_error(dir);
        test_target_description();
        test_object_formats(dir);
        test_portable_layout(dir);
        test_link_errors();
        test_wasm_link(dir);
        test_native_link(dir, argv[1], argv[2]);
        test_launcher_output_precedence(dir, argv[1], argv[2]);
        test_link_errors();
        test_wasm_link(dir);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
