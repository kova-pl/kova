#include "keel/build/bmeta_bin.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/registry.hpp"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/kir/ir.hpp"
#include "keel/kir/type.hpp"

#include <llvm/ADT/SmallString.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/Program.h>

#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

namespace fs = std::filesystem;
using keel::codegen::CodegenOptions;
using keel::codegen::LinkageMode;
using keel::codegen::LlvmBackend;

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

void write(const fs::path& path, std::string_view text) {
    fs::create_directories(path.parent_path());
    std::ofstream file(path, std::ios::binary);
    file << text;
    require(static_cast<bool>(file), "cannot write " + path.string());
}

std::string read(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    return {std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>()};
}

void set_environment(const char* name, const char* value) {
#if defined(_WIN32)
    _putenv_s(name, value ? value : "");
#else
    if (value) setenv(name, value, 1);
    else unsetenv(name);
#endif
}

class Scratch {
public:
    explicit Scratch(const fs::path& parent) {
        llvm::SmallString<256> temporary;
        const auto error = llvm::sys::fs::createUniqueDirectory((parent / "debug-fast-link").string(), temporary);
        require(!error, "cannot create fixture directory: " + error.message());
        path = temporary.str().str();
    }

    ~Scratch() {
        std::error_code ignored;
        fs::remove_all(path, ignored);
    }

    fs::path path;
};

std::string run(const fs::path& work, const std::vector<std::string>& command, int expected_status = 0) {
    const auto stdout_file = (work / "stdout").string();
    const auto stderr_file = (work / "stderr").string();
    fs::remove(stdout_file);
    fs::remove(stderr_file);
    const std::vector<llvm::StringRef> args(command.begin(), command.end());
    const std::optional<llvm::StringRef> streams[] = {std::nullopt, stdout_file, stderr_file};
    std::string error;
    const auto status = llvm::sys::ExecuteAndWait(args.front(), args, std::nullopt, streams, 60, 0, &error);
    auto out = read(stdout_file);
#if defined(_WIN32)
    std::erase(out, '\r');
#endif
    require(status == expected_status, command.front() + " exited " + std::to_string(status) +
                ", expected " + std::to_string(expected_status) + "\n" + error + "\n" + out + read(stderr_file));
    return out;
}

std::string find_program(llvm::StringRef name, const fs::path& tools = {}) {
    auto program = llvm::sys::findProgramByName(name);
    if (!program && !tools.empty()) {
        const std::string directory = tools.string();
        program = llvm::sys::findProgramByName(name, {directory});
    }
    require(static_cast<bool>(program), "cannot find " + name.str());
    return *program;
}

std::string dependencies(const fs::path& work, const fs::path& executable, const fs::path& tools) {
#if defined(__APPLE__)
    (void)tools;
    return run(work, {find_program("otool"), "-L", executable.string()});
#elif defined(_WIN32)
    return run(work, {find_program("llvm-objdump", tools), "-p", executable.string()});
#else
    (void)tools;
    const auto listing = run(work, {find_program("ldd"), executable.string()});
    require(!listing.contains("not found"), "unresolved loader dependency:\n" + listing);
    return listing;
#endif
}

fs::path executable_path(const fs::path& path) {
#if defined(_WIN32)
    return path.string() + ".exe";
#else
    return path;
#endif
}

fs::path link_input(fs::path library) {
#if defined(_WIN32)
    library.replace_extension(".lib");
#endif
    return library;
}

void compile_c(const fs::path& work, const std::string& compiler, bool msvc, const fs::path& include,
               const fs::path& source, const fs::path& object) {
    if (msvc) {
        run(work, {compiler, "/nologo", "/std:c11", "/MD", "/c", "/I" + include.string(),
                   "/Fo" + object.string(), source.string()});
    } else {
        run(work, {compiler, "-std=c11", "-fPIC", "-I", include.string(), "-c", source.string(),
                   "-o", object.string()});
    }
}

void test_runtime_boundary(const fs::path& work, const std::string& compiler, bool msvc,
                           const fs::path& include, const fs::path& static_runtime, const fs::path& tools) {
    const std::string lib_source = R"C(
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_keel_abi.h"

#if defined(_WIN32)
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif

extern uint64_t dep_type_id(void);
EXPORT keel_managed_ref_t create_in_library(keel_chunk_mgr_t** arena) {
    *arena = keel_chunk_mgr_create(128 * 1024);
    keel_managed_ref_t value = keel_chunk_mgr_alloc(*arena, sizeof(int));
    *(int*)value.ptr = 42;
    keel_ctx_push(dep_type_id(), value.ptr);
    keel_mem_push(*arena);
    return value;
}
EXPORT int64_t spawn_in_library(int64_t tasks) {
    return keel_vthread_spawn_dispatch(tasks, 19, 23);
}
)C";
    write(work / "dep.c", lib_source);
    const auto object = work / "dep.o";
    compile_c(work, compiler, msvc, include, work / "dep.c", object);

    // Compile the ID independently of the C caller. Its local alias and
    // package name differ from the canonical fingerprint/name pair.
    const std::string kir = R"KIR(KIR 2
PACKAGE "provider"
CTX_SLOT alias "package-fingerprint" "shared.identity"
CTX_KEY alias i64
ATTR fn identity export "dep_type_id"
FN identity i64
RET (CTX_ID alias)
ENDFN
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    require(keel::codegen::deserialize_kir_module(kir, types, module, error), "KIR: " + error);
    const auto id_object = work / "id.o";
    LlvmBackend backend;
    const CodegenOptions shared{.verify_llvm = true, .shared_library = true};
    require(backend.compile_object(module, id_object.string(), error, shared), "ID object: " + error);

    const auto first = work / "dep.a";
    const auto second = work / "id.a";
    require(LlvmBackend::archive_objects({object.string()}, first.string(), error), "first PIC archive: " + error);
    require(LlvmBackend::archive_objects({id_object.string()}, second.string(), error), "second PIC archive: " + error);
    const auto library = work / ("libboundary" + LlvmBackend::shared_library_suffix());
    CodegenOptions merge = shared;
    merge.shared_install_name = library.filename().string();
    merge.merge_package_archives = true;
    require(LlvmBackend::link_shared_library({first.string(), second.string()}, library.string(), error, {}, merge),
            "merge PIC archives: " + error);
    require(dependencies(work, library, tools).contains("keel_rt_shared"), "L1 imports the L0 runtime");

    const auto expected = keel::build::semantic_id_64("package-fingerprint", "shared.identity");
    require(expected > UINT32_MAX, "test TypeId must exercise the high bits");
    write(work / "entry.c", R"C(
#include <stdio.h>
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_keel_abi.h"

extern uint64_t dep_type_id(void);
extern keel_managed_ref_t create_in_library(keel_chunk_mgr_t** arena);
extern int64_t spawn_in_library(int64_t tasks);
static int dispatched;
static void dispatch(int64_t entry, int64_t arg) { dispatched = (int)(entry + arg); }

int main(void) {
    const uint64_t expected = UINT64_C()C" + std::to_string(expected) + R"C();
    keel_rt_domain_boot();
    if (dep_type_id() != expected) return 1;
    void* before = keel_mem_current();
    keel_chunk_mgr_t* arena = NULL;
    keel_managed_ref_t item = create_in_library(&arena);
    if (keel_mem_current() != arena || !keel_mem_has_scoped_arena()) return 2;
    if (keel_ctx_get(expected) != item.ptr || *(const int*)keel_ctx_get(expected) != 42) return 3;
    if (keel_ctx_get((uint32_t)expected) || !keel_chunk_validate(item)) return 4;
    if (keel_chunk_mgr_stats(arena).live_objects != 1) return 5;
    keel_ctx_pop(expected);
    keel_mem_pop();
    if (keel_ctx_get(expected) || keel_mem_current() != before) return 6;
    keel_chunk_mgr_destroy(arena);
    if (keel_chunk_mgr_stats(arena).live_objects != 0 || keel_chunk_validate(item)) return 7;
    keel_chunk_mgr_dispose(arena);
    keel_chunk_pool_reclaim_idle();
    if (keel_chunk_pool_cached_count() != 0) return 8;

    keel_vthread_set_dispatch(dispatch);
    int64_t tasks = keel_vthread_local_create(1);
    if (!tasks || spawn_in_library(tasks) != KEEL_SPAWN_OK) return 9;
    keel_vthread_set_dispatch(NULL);
    if (!keel_vthread_join(tasks, 0)) return 9;
    keel_vthread_destroy(tasks);
    if (dispatched != 42) return 10;
    keel_rt_domain_shutdown();
    puts("shared runtime state");
    return 0;
}
)C");
    const auto main_object = work / "entry.o";
    compile_c(work, compiler, msvc, include, work / "entry.c", main_object);
    const auto executable = executable_path(work / "boundary");
    const CodegenOptions dynamic{.linkage = LinkageMode::Dynamic};
    require(LlvmBackend::link_executable(main_object.string(), executable.string(), error,
                {link_input(library).string()}, dynamic), "link TLS fixture: " + error);
#if defined(_WIN32)
    require(LlvmBackend::run_executable(executable.string(), error) == 0, "Windows DLL search paths: " + error);
#endif
    const auto boundary_output = run(work, {executable.string()});
    require(boundary_output == "shared runtime state\n", "cross-image TLS and ownership: " + boundary_output);

    const auto rejected = work / "renamed.a";
    fs::copy_file(static_runtime, rejected);
    for (const auto& archive : {static_runtime, rejected}) {
        require(!LlvmBackend::link_executable(main_object.string(), executable.string(), error, {archive.string()}, dynamic) &&
                    error.contains("cannot embed the static Keel runtime"), "reject static runtime in debug executable: " + error);
        require(!LlvmBackend::link_shared_library(object.string(), library.string(), error, {archive.string()}, shared) &&
                    error.contains("cannot embed the static Keel runtime"), "reject static runtime in shared library: " + error);
    }
}

void test_shared_dispatch(const fs::path& work, const std::string& keelc, const std::string& compiler,
                          bool msvc, const fs::path& include) {
    write(work / "dispatch.keel", R"KEEL(
extern "c" fn keel_vthread_spawn_dispatch(manager: i64, entry: i64, arg: i64) -> i64
extern "c" fn keel_vthread_scope_spawn_dispatch(scope: i64, entry: i64, arg: i64) -> i64
extern "c" fn keel_vthread_chan_send(channel: i64, value: i64) -> i64

fn keel_vthread_entry(entry: i64, channel: i64) -> void {
    assert_eq(unsafe { keel_vthread_chan_send(channel, entry) }, 1)
}

@export fn submit_tasks(manager: i64, scope: i64, channel: i64) -> i64 {
    assert_eq(unsafe { keel_vthread_spawn_dispatch(manager, 19, channel) }, 0)
    return unsafe { keel_vthread_scope_spawn_dispatch(scope, 23, channel) }
}
)KEEL");
    const auto library = work / ("libdispatch" + LlvmBackend::shared_library_suffix());
    run(work, {keelc, "build", (work / "dispatch.keel").string(), "--shared", "-o", library.string()});
    write(work / "host.c", R"C(
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_keel_abi.h"

extern int64_t submit_tasks(int64_t manager, int64_t scope, int64_t channel);

int main(void) {
    keel_rt_domain_boot();
    int64_t manager = keel_vthread_local_create(2);
    int64_t scope = keel_vthread_scope_create(manager, 0);
    int64_t channel = keel_vthread_chan_create(2);
    if (!manager || !scope || !channel || submit_tasks(manager, scope, channel) != KEEL_SPAWN_OK) return 1;
    if (!keel_vthread_join(manager, 0) || keel_vthread_scope_join(scope) != 0) return 2;
    int64_t slot = keel_vthread_slot_create();
    if (!slot || !keel_vthread_chan_try_recv(channel, slot)) return 3;
    const int64_t first = keel_vthread_slot_value(slot);
    if (!keel_vthread_chan_try_recv(channel, slot)) return 4;
    const int64_t second = keel_vthread_slot_value(slot);
    if (!((first == 19 && second == 23) || (first == 23 && second == 19))) return 5;
    keel_vthread_slot_destroy(slot);
    keel_vthread_chan_destroy(channel);
    keel_vthread_scope_destroy(scope);
    keel_vthread_destroy(manager);
    keel_rt_domain_shutdown();
    return 0;
}
)C");
    const auto object = work / "host.o";
    compile_c(work, compiler, msvc, include, work / "host.c", object);
    const auto executable = executable_path(work / "host");
    const CodegenOptions dynamic{.linkage = LinkageMode::Dynamic};
    std::string error;
    const bool linked = LlvmBackend::link_executable(object.string(), executable.string(), error,
                                                       {link_input(library).string()}, dynamic);
    require(linked, "link C dispatcher host: " + error);
    run(work, {executable.string()});
}

void test_observed_linkage(const fs::path& work, const std::string& keelc, const fs::path& tools) {
    const auto source = work / "observed.keel";
    const auto output = executable_path(work / "observed");
    write(source, "package observed\nfn main() { println(\"observed\") }\n");
    const std::vector<std::string> build{keelc, "build", source.string(), "-O0", "--obs-anchors=explicit",
                                         "-o", output.string()};
    for (const auto* linkage : {"--linkage=dynamic", "--linkage=static"}) {
        auto command = build;
        command.emplace_back(linkage);
        run(work, command);
        require(fs::is_regular_file(output.string() + ".obs-manifest.json"), "observed manifest is emitted");
        const auto listing = dependencies(work, output, tools);
        require(listing.contains("keel_rt_shared") == (std::string_view(linkage) == "--linkage=dynamic"),
                "observed build uses " + std::string(linkage) + ":\n" + listing);
        require(run(work, {output.string()}) == "observed\n", "observed executable runs");
    }
    auto rejected = build;
    rejected.insert(rejected.end(), {"--linkage=dynamic", "--linker=mold"});
    run(work, rejected, 1);
    require(read(work / "stderr").contains("--linker=mold requires a Linux static executable link"),
            "observed build validates the selected linker");
#if defined(__linux__)
    if (llvm::sys::findProgramByName("mold")) {
        auto command = build;
        command.insert(command.end(), {"--linkage=static", "--linker=mold"});
        run(work, command);
        require(!dependencies(work, output, tools).contains("keel_rt_shared"), "observed mold build links the static runtime");
        require(run(work, {output.string()}) == "observed\n", "observed mold executable runs");
    }
#endif
}

std::vector<fs::path> merged_libraries(const fs::path& cache) {
    std::vector<fs::path> result;
    const auto folder = keel::build::GlobalCacheLayout(cache).runtime_path("native-deps");
    if (!fs::exists(folder)) return result;
    for (const auto& entry : fs::recursive_directory_iterator(folder)) {
        if (entry.is_regular_file() && entry.path().extension() == LlvmBackend::shared_library_suffix())
            result.push_back(entry.path());
    }
    return result;
}

void test_project(const fs::path& work, const std::string& keelc, const fs::path& tools,
                  const std::string& compiler, bool msvc, const fs::path& include) {
    const auto app = work / "app";
    const auto cache = work / "cache";
    const auto first = work / "first";
    const auto second = work / "second";
    set_environment("KEEL_GLOBAL_CACHE_DIR", cache.string().c_str());
    set_environment("KEEL_CGU_COUNT", "4");
    set_environment("KEEL_CGU_CACHE", "1");
    set_environment("KEEL_FRONTEND_CACHE", "1");

    const auto vendor = work / "vendor.o";
    write(work / "vendor.c", "int keel_vendor_value(void) { return 73; }\n");
    compile_c(work, compiler, msvc, include, work / "vendor.c", vendor);

    write(app / "keel.mod", R"KEEL(.{name: "app", deps: .{first: .{path = "../first"}, second: .{path = "../second"}}})KEEL");
    write(first / "keel.mod", R"KEEL(.{name: "first"})KEEL");
    write(second / "keel.mod", R"KEEL(.{name: "second"})KEEL");
    write(first / "src/lib.keel", R"KEEL(
package first
import std.task.{TaskMgr}

pub trait Reader { fn value(self) -> i64 }
struct Value { number: i64 }
impl Reader for Value {
    fn value(self) -> i64 { self.number }
}
fn private_value() -> i64 { 41 }
pub fn reader() -> dyn Reader { return Value { number: private_value() } }

pub const REQUEST: Key[i64] = Key[i64] {}
pub fn from_context() -> i64 { return context.get(REQUEST) orelse -1 }

extern "c" fn keel_vendor_value() -> i32
pub fn vendor_answer() -> i32 { return unsafe { keel_vendor_value() } }

pub fn launch(tasks: TaskMgr) {
    match tasks.spawn(move || { println("task") }) {
        Ok(_) => {},
        Err(_) => assert_msg(false, "spawn failed"),
    }
}
)KEEL");
    write(second / "src/lib.keel", R"KEEL(
package second
pub enum A { Alpha }
pub enum B { Beta(i64) }

pub fn answer(fail: bool) -> Result[i64, A | B] {
    defer println("deferred")
    if fail { return Err(.Beta(17)) }
    return Ok(42)
}
)KEEL");
    const auto main = app / "src/main.keel";
    const std::string source = R"KEEL(
import first
import second
import std.task.{TaskMgr}

fn plus(value: i64) -> i64 { return value + 1 }
fn zero() -> i64 { return 0 }
fn expected() -> i64 { return 42 }

fn main() -> i64 {
    assert_eq(vendor_answer() as i64, 73)
    let obj = reader()
    assert_eq(plus(obj.value()), expected())
    let val = with (REQUEST: 42) { from_context() }
    assert_eq(val, 42)
    let error = answer(true) catch |err| {
        match err {
            .Alpha => 0,
            .Beta(n) => n,
        }
    }
    assert_eq(error, 17)
    assert_eq(answer(false) catch |_| { 0 }, 42)
    let tasks = TaskMgr.local(1)
    defer tasks.destroy()
    launch(tasks)
    assert(tasks.join(0))
    println("ok")
    return zero()
}
)KEEL";
    write(main, source);
    run(work, {keelc, "fetch", app.string()});

    const auto output = work / "output";
    fs::create_directory(output);
    const auto debug = executable_path(output / "debug");
    const auto build = [&](const fs::path& binary, std::initializer_list<std::string> flags) {
        std::vector<std::string> command{keelc, "build", app.string(), "--timings", "--json",
                                         "--link-lib=" + vendor.string(), "-o", binary.string()};
        command.insert(command.end(), flags);
        return run(work, command);
    };
    build(debug, {});  // Auto picks Debug's shared runtime and merged dependencies.
    const auto merged = merged_libraries(cache);
    require(merged.size() == 1, "one merged dependency dylib for the lockfile slice");
    const auto& image = merged.front();
#if defined(_WIN32)
    const auto runtime = fs::path(LlvmBackend::shared_runtime_library()).filename();
    require(fs::is_regular_file(output / runtime) && fs::is_regular_file(output / image.filename()),
            "Debug runtime and merged DLL are staged beside the executable");
#endif
    const auto dependencies_debug = dependencies(work, debug, tools);
    require(dependencies_debug.contains("keel_rt_shared") && dependencies_debug.contains(image.filename().string()),
            "Debug imports L0 and L1:\n" + dependencies_debug);

#if defined(__APPLE__)
    const auto public_symbols = run(work, {find_program("nm"), "-gU", image.string()});
#elif defined(_WIN32)
    const auto public_symbols = dependencies(work, image, tools);
#else
    const auto public_symbols = run(work, {find_program("nm"), "-D", "--defined-only", image.string()});
#endif
    require(!public_symbols.contains("private_value"), "dependency internals stay hidden");
    require(!public_symbols.contains("vendor_answer"), "the native-backed caller stays in the executable");
    require(public_symbols.contains("keel_fn_reader") && public_symbols.contains("keel_fn_answer"),
            "merged image exports Keel calls from both packages");

    bool first_bmeta = false, second_bmeta = false;
    size_t archives = 0;
    for (const auto& entry : fs::recursive_directory_iterator(cache / "cas")) {
        if (!entry.is_regular_file() || entry.path().filename().string().size() != 64) continue;
        const auto blob = read(entry.path());
        if (blob.starts_with("!<arch>\n")) ++archives;
        if (!keel::build::is_bmeta_bin(blob)) continue;
        keel::build::HostBmeta metadata;
        std::string error;
        require(keel::build::decode_bmeta_bin(blob, metadata, error), error);
        first_bmeta |= metadata.pkg_name == "first" && metadata.find_symbol("reader");
        second_bmeta |= metadata.pkg_name == "second" && metadata.find_symbol("answer");
    }
    require(archives >= 2 && first_bmeta && second_bmeta, "PIC archives and their interface metadata are in CAS");

    const auto stamp = fs::last_write_time(image);
    const auto warm = build(debug, {"--linkage=dynamic", "--linker=lld"});
    require(fs::last_write_time(image) == stamp && merged_libraries(cache) == merged, "reuse the merged dylib on cache hit");
    require(warm.contains("\"cgu_hits\":4"), "workspace CGUs hit the cache:\n" + warm);

    auto edited = source;
    edited.replace(edited.find("return 0 }"), std::string_view("return 0 }").size(), "return 0 + 0 }");
    write(main, edited);
    const auto incremental = build(debug, {});
    require(fs::last_write_time(image) == stamp && merged_libraries(cache) == merged,
            "workspace-only edit reuses the lockfile dylib");
    require(incremental.contains("\"cgu_hits\":3"), "only the edited workspace CGU is rebuilt:\n" + incremental);
    const auto expected = run(work, {debug.string()});
    require(expected == "deferred\ndeferred\ntask\nok\n", "direct Debug execution with loader overrides unset: " + expected);

    for (const auto& flags : {std::vector<std::string>{"--release"}, {"--linkage=static"}, {"--release", "-O0"}}) {
        const auto binary = executable_path(work / "static");
        std::vector<std::string> command{keelc, "build", app.string(), "--link-lib=" + vendor.string(),
                                         "-o", binary.string()};
        command.insert(command.end(), flags.begin(), flags.end());
        run(work, command);
        require(run(work, {binary.string()}) == expected, "static and dynamic output agree");
        const auto listing = dependencies(work, binary, tools);
        require(!listing.contains("keel_rt_shared") && !listing.contains("libkeel_deps_"),
                "static executable embeds Keel code and runtime:\n" + listing);
    }

    const auto dependency_source = second / "src/lib.keel";
    auto updated = read(dependency_source);
    updated.replace(updated.find("deferred"), std::string_view("deferred").size(), "updated");
    write(dependency_source, updated);
    run(work, {keelc, "fetch", app.string()});
    build(debug, {});
    const auto after_change = merged_libraries(cache);
    require(after_change.size() == 2 && fs::last_write_time(image) == stamp,
            "a changed dependency pin publishes a second immutable image");
    const auto fresh = std::ranges::find_if(after_change, [&](const auto& candidate) { return candidate != image; });
    require(fresh != after_change.end() && dependencies(work, debug, tools).contains(fresh->filename().string()),
            "updated executable imports the new lockfile image");
    require(run(work, {debug.string()}) == "updated\nupdated\ntask\nok\n",
            "updated dependency code is used by the executable");
}

}  // namespace

int main(int argc, char** argv) {
    try {
        require(argc == 8 || argc == 9, "expected keelc, C compiler, compiler style, headers, static runtime, "
                                        "LLVM tools, build dir, and optional test case");
        set_environment("DYLD_LIBRARY_PATH", nullptr);
        set_environment("LD_LIBRARY_PATH", nullptr);
        set_environment("KEEL_CACHE_DIR", nullptr);
        Scratch scratch(argv[7]);
        set_environment("TMPDIR", scratch.path.string().c_str());
#if defined(_WIN32)
        set_environment("TEMP", scratch.path.string().c_str());
        set_environment("TMP", scratch.path.string().c_str());
#endif
        set_environment("KEEL_GLOBAL_CACHE_DIR", (scratch.path / "cache").string().c_str());
        if (argc == 9) {
            require(std::string_view(argv[8]) == "shared-dispatch", "unknown test case");
            test_shared_dispatch(scratch.path, argv[1], argv[2], std::string_view(argv[3]) == "msvc", argv[4]);
            return 0;
        }
        test_runtime_boundary(scratch.path, argv[2], std::string_view(argv[3]) == "msvc", argv[4], argv[5], argv[6]);
        test_observed_linkage(scratch.path, argv[1], argv[6]);
        test_project(scratch.path, argv[1], argv[6], argv[2], std::string_view(argv[3]) == "msvc", argv[4]);
        std::cout << "Debug fast-link checks passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
