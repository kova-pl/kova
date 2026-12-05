#include "keel/build/bmeta_bin.hpp"
#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/tidy.hpp"
#include "keel/build/wasm_chunks.hpp"

#include "../src/build/build_script.hpp"

#include <llvm/Support/Program.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstring>
#include <cstdlib>
#include <filesystem>
#include <future>
#include <fstream>
#include <iostream>
#include <limits>
#include <optional>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <thread>

namespace keel::codegen::detail {
std::string find_native_runtime_archive(const std::filesystem::path& executable_dir,
                                        const std::filesystem::path& override_path,
                                        const std::filesystem::path& built_path,
                                        std::string_view installed_name, bool main_runtime,
                                        std::string& error_out);
}

namespace {
namespace fs = std::filesystem;
using namespace keel::build;

void check(bool condition, std::string_view message) {
    if (!condition) throw std::runtime_error(std::string(message));
}

class TempDir {
public:
    TempDir() {
        do {
            path = fs::temp_directory_path() / ("keel-build-test-" + std::to_string(std::random_device{}()));
        } while (!fs::create_directory(path));
    }

    ~TempDir() {
        std::error_code ignored;
        fs::remove_all(path, ignored);
    }

    fs::path path;
};

void write_file(const fs::path& path, std::string_view contents) {
    fs::create_directories(path.parent_path());
    std::ofstream output(path, std::ios::binary);
    output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
    output.close();
    check(static_cast<bool>(output), "write test fixture");
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    check(static_cast<bool>(input), "open test file");
    std::ostringstream contents;
    contents << input.rdbuf();
    return std::move(contents).str();
}

bool is_read_only(const fs::path& path) {
    std::error_code error;
    const auto permissions = fs::status(path, error).permissions();
    if (error) return false;
    return (permissions & fs::perms::owner_write) == fs::perms::none &&
           (permissions & fs::perms::group_write) == fs::perms::none &&
           (permissions & fs::perms::others_write) == fs::perms::none;
}

void set_writable(const fs::path& path) {
    std::error_code error;
    fs::permissions(path, fs::perms::owner_read | fs::perms::owner_write, fs::perm_options::replace, error);
    check(!error, "make cache file writable");
}

class EnvGuard {
public:
    EnvGuard(const char* name, const char* value) : name_(name) {
        if (const auto* previous = std::getenv(name)) previous_ = previous;
#ifdef _WIN32
        _putenv_s(name, value ? value : "");
#else
        if (value) setenv(name, value, 1);
        else unsetenv(name);
#endif
    }

    ~EnvGuard() {
        if (previous_) {
#ifdef _WIN32
            _putenv_s(name_.c_str(), previous_->c_str());
#else
            setenv(name_.c_str(), previous_->c_str(), 1);
#endif
        } else {
#ifdef _WIN32
            _putenv_s(name_.c_str(), "");
#else
            unsetenv(name_.c_str());
#endif
        }
    }

    EnvGuard(const EnvGuard&) = delete;
    EnvGuard& operator=(const EnvGuard&) = delete;

private:
    std::string name_;
    std::optional<std::string> previous_;
};

constexpr std::array native_archive_names{
    "libkeel_rt.a", "libkeel_crypto_rt.a", "libkeel_rt_compact.a",
};

void test_native_runtime_search() {
    using keel::codegen::detail::find_native_runtime_archive;
    TempDir tmp;
    const auto bin = tmp.path / "bin";
    const auto lib = tmp.path / "lib";
    const auto configured = tmp.path / "external" / "custom-runtime.a";
    fs::create_directories(configured);  // A directory cannot satisfy the file override.

    std::string error;
    for (const auto* name : native_archive_names) {
        const auto built = tmp.path / "build" / name;
        const bool main_runtime = std::string_view(name) == "libkeel_rt.a";
        const auto resolve = [&](const fs::path& build_path) {
            return find_native_runtime_archive(bin, configured, build_path, name, main_runtime, error);
        };
        const auto start = error.size();
        check(resolve(built).empty(), "missing native archive");
        const auto diagnostic = std::string_view(error).substr(start);
        check(diagnostic.contains(std::string("native runtime archive `") + name + "` not found\nSearched paths"),
              diagnostic);
        const auto adjacent_at = diagnostic.find((bin / name).string());
        const auto external_at = diagnostic.find((configured.parent_path() / name).string());
        const auto installed_at = diagnostic.find((lib / name).string());
        const auto built_at = diagnostic.find(built.string());
        check(adjacent_at < external_at && external_at < installed_at && installed_at < built_at &&
              built_at != std::string_view::npos, diagnostic);
        const auto override_at = diagnostic.find(configured.string());
        check(main_runtime ? adjacent_at < override_at && override_at < external_at
                           : override_at == std::string_view::npos, diagnostic);

        error.clear();
        write_file(built, "build archive");
        fs::create_directories(bin / name);
        check(resolve(built) == built.string() && error.empty(), "regular build fallback");
        const auto windows_name = fs::path(name).stem().string().substr(3) + ".lib";
        const auto alternate = tmp.path / "other-build" / windows_name;
        write_file(bin / alternate.filename(), "platform build filename");
        check(resolve(alternate) == (bin / alternate.filename()).string() && error.empty(),
              "adjacent platform build name");
    }
}

#ifndef _WIN32
void test_relocated_crypto(char** args) {
    TempDir tmp;
    const auto root = fs::canonical(tmp.path);
    const auto bin = root / "bin";
    const auto installed = root / "lib";
    const auto external = root / "external";
    const auto compiler = (bin / fs::path(args[0]).filename()).string();
    const auto source = (root / "ed25519.keel").string();
    const auto configured = (external / "custom-runtime.a").string();
    const auto output = (root / "ed25519").string();
    const auto dependencies = (root / "link-dependencies").string();
    const auto log = (root / "link.log").string();
    const auto cache = (root / "cache").string();
    EnvGuard cache_dir("KEEL_CACHE_DIR", cache.c_str());
    EnvGuard global_cache_dir("KEEL_GLOBAL_CACHE_DIR", cache.c_str());
    EnvGuard crash_output("KEEL_CRASH_OUT", nullptr);
    EnvGuard bench_build("KEEL_BENCH_BUILD", nullptr);

    for (const auto& dir : {bin, installed, external}) fs::create_directory(dir);
    fs::copy_file(args[0], compiler);
    fs::copy(args[1], root / "std", fs::copy_options::recursive);
    fs::copy_file(args[2], source);
    for (size_t i = 0; i < native_archive_names.size(); ++i) {
        const auto* name = native_archive_names[i];
        const auto* archive = args[i + 3];
        fs::copy_file(archive, bin / name);
        fs::copy_file(archive, installed / name);
        fs::copy_file(archive, i == 0 ? fs::path(configured) : external / name);
    }

    const auto dependency_path = [](std::string_view path) {
#ifdef __APPLE__
        return std::string(path);
#else
        // ELF LLD writes Makefile prerequisites.
        std::string escaped;
        for (const auto ch : path) {
            if (ch == ' ' || ch == '#') escaped += '\\';
            if (ch == '$') escaped += '$';
            escaped += ch;
        }
        return escaped;
#endif
    };
    const auto build_and_run = [&](const char* override_path, const fs::path& selected) {
        EnvGuard runtime_lib("KEEL_RT_LIB", override_path);
        fs::remove(dependencies);
        fs::remove(output);
        std::vector<llvm::StringRef> command{compiler, "build", source, "--release", "-o", output};
#ifdef __APPLE__
        command.push_back("--link-lib=-dependency_info");
        const auto dependency_option = "--link-lib=" + dependencies;
#else
        const auto dependency_option = "--link-lib=--dependency-file=" + dependencies;
#endif
        command.push_back(dependency_option);
        const std::array<std::optional<llvm::StringRef>, 3> streams{std::nullopt, log, log};
        std::string launch_error;
        const auto status = llvm::sys::ExecuteAndWait(compiler, command, std::nullopt, streams, 60, 0, &launch_error);
        check(status >= 0, launch_error);
        check(status == 0, read_file(log));
        const auto inputs = read_file(dependencies);
        for (size_t i = 0; i < native_archive_names.size(); ++i) {
            const auto archive = i == 0 && selected == external ? fs::path(configured)
                                                               : selected / native_archive_names[i];
            check(inputs.contains(dependency_path(archive.string())), "expected link input " + archive.string());
            check(!inputs.contains(dependency_path(args[i + 3])), "unexpected original build archive");
        }
        check(llvm::sys::ExecuteAndWait(output, {output}, std::nullopt, {}, 30) == 0,
              "relocated compiler's Ed25519 executable");
    };

    build_and_run(configured.c_str(), bin);
    for (const auto* name : native_archive_names) fs::remove(bin / name);
    fs::create_directory(bin / native_archive_names[1]);
    build_and_run(configured.c_str(), external);
    build_and_run(nullptr, installed);
}
#endif

void test_fetch_path_dependencies() {
    TempDir tmp;
    const auto app = tmp.path / "app";
    const auto lib = tmp.path / "lib";
    write_file(app / "keel.mod", R"(.{name: "app", deps: .{util: .{package: "lib", path = "../lib"}}})");
    write_file(lib / "keel.mod", R"(.{name: "lib", deps: .{nested: .{path: "../nested"}}})");
    write_file(lib / "src/lib.keel", "package lib\npub fn answer() -> i64 { 42 }\n");
    write_file(lib / "src/math.keel", "package lib.math\n");
    write_file(tmp.path / "nested/keel.mod", R"(.{name: "nested"})");

    std::string error;
    check(fetch_dependencies(app, {}, error), error);
    const auto lock_path = app / "keel.lock";
    const auto initial = read_file(lock_path);
    Lockfile lock;
    check(read_fetch_lock(lock_path, lock, error), error);
    check(lock.entries.size() == 2 && lock.entries.front().name == "lib" &&
          lock.entries.front().url == "path:../lib" &&
          lock.entries.front().dependencies.at("nested") == "0.1.0" &&
          lock.entries.front().hash.starts_with("blake3-"), "relative path dependency and digest");
    write_file(lib / "README.md", "irrelevant to source digest");
    fs::rename(lib / "src/lib.keel", lib / "src/temporary");
    fs::rename(lib / "src/temporary", lib / "src/lib.keel");
    check(fetch_dependencies(app, {}, error) && read_file(lock_path) == initial, "deterministic path lock");
    check(fetch_dependencies(app, {.offline = true}, error), error);
    write_file(lib / "src/lib.keel", "package lib\npub fn answer() -> i64 { 43 }\n");
    check(!fetch_dependencies(app, {.offline = true}, error) && read_file(lock_path) == initial,
          "offline path digest mismatch preserves lock");
    check(fetch_dependencies(app, {}, error) && read_file(lock_path) != initial, "path source change updates digest");
    const auto updated = read_file(lock_path);
    std::error_code symlink_error;
    fs::create_symlink(lib / "README.md", lib / "src/external", symlink_error);
    if (!symlink_error) {
        check(!fetch_dependencies(app, {}, error) && read_file(lock_path) == updated,
              "reject symlink in path dependency");
        fs::remove(lib / "src/external");
    }
    fs::remove(lib / "keel.mod");
    check(!fetch_dependencies(app, {}, error) && read_file(lock_path) == updated,
          "missing path manifest preserves lock");
    write_file(app / "keel.mod", R"(.{name: "app", deps: .{lib: .{path: "/etc"}}})");
    check(!fetch_dependencies(app, {}, error) && read_file(lock_path) == updated, "reject absolute dependency path");
}

void test_fetch_git_dependencies() {
    TempDir tmp;
    const auto app = tmp.path / "app";
    const auto cache_parent = tmp.path / "cache-real";
    const auto cache_parent_alias = tmp.path / "cache-alias";
    fs::create_directories(cache_parent);
    std::error_code cache_symlink_error;
    fs::create_directory_symlink(cache_parent, cache_parent_alias, cache_symlink_error);
    const auto cache = cache_parent / ".keel-cache";
    const auto cache_text = (cache_symlink_error ? cache : cache_parent_alias / ".keel-cache").string();
    EnvGuard cache_dir("KEEL_CACHE_DIR", cache_text.c_str());
    EnvGuard global_cache_dir("KEEL_GLOBAL_CACHE_DIR", nullptr);
    const auto original_dir = fs::current_path();
    struct RestoreDirectory {
        fs::path path;
        ~RestoreDirectory() { std::error_code ignored; fs::current_path(path, ignored); }
    } restore{original_dir};
    fs::current_path(tmp.path);
    const auto git = [](const char* command) { check(std::system(command) == 0, command); };
    git("git init -q --bare remote.git");
    git("git init -q -b main work");
    write_file("work/keel.mod", R"(.{name: "remote"})");
    write_file("work/src/lib.keel", "package remote\npub fn answer() -> i64 { 42 }\n");
    git("git -C work add .");
    git("git -C work -c user.name=Keel -c user.email=keel@example.invalid -c commit.gpgsign=false commit -qm first");
    git("git -C work tag v1");
    git("git -C work push -q ../remote.git main --tags");
    git("git --git-dir=remote.git symbolic-ref HEAD refs/heads/main");

    const auto manifest = app / "keel.mod";
    const auto lock_path = app / "keel.lock";
    write_file(manifest, R"(.{name: "app", deps: .{remote: .{git = "../remote.git", branch = "main"}}})");
    std::string error;
    check(fetch_dependencies(app, {}, error), error);
    const auto cache_target = tmp.path / "cache-target";
    const auto cache_leaf_link = tmp.path / "cache-link";
    fs::create_directories(cache_target);
    std::error_code leaf_symlink_error;
    fs::create_directory_symlink(cache_target, cache_leaf_link, leaf_symlink_error);
    if (!leaf_symlink_error) {
        const auto linked_cache_no_slash = cache_leaf_link.string();
        EnvGuard linked_cache_dir("KEEL_CACHE_DIR", linked_cache_no_slash.c_str());
        check(!fetch_dependencies(app, {}, error) && error.find("symbolic link") != std::string::npos,
              "reject symlinked cache leaf without trailing slash");
    }
    if (!leaf_symlink_error) {
        const auto linked_cache_with_slash = cache_leaf_link.string() + "/";
        EnvGuard linked_cache_dir("KEEL_CACHE_DIR", linked_cache_with_slash.c_str());
        check(!fetch_dependencies(app, {}, error) && error.find("symbolic link") != std::string::npos,
              "reject symlinked cache leaf with trailing slash");
    }
    const auto initial = read_file(lock_path);
    Lockfile lock;
    check(read_fetch_lock(lock_path, lock, error) && lock.entries.size() == 1, error);
    const auto first = lock.entries.front().git_revision;
    check(first.size() == 40, "first fetch pins a full commit");
    const auto first_cache = cache / ("remote-" + first.substr(0, 12));
    check(fs::is_regular_file(first_cache / "src/lib.keel") && !fs::exists(first_cache / ".git"), "checkout published");

    write_file("work/src/lib.keel", "package remote\npub fn answer() -> i64 { 43 }\n");
    git("git -C work add .");
    git("git -C work -c user.name=Keel -c user.email=keel@example.invalid -c commit.gpgsign=false commit -qm second");
    git("git -C work push -q ../remote.git main");
    fs::remove_all(first_cache);
    check(fetch_dependencies(app, {}, error) && read_file(lock_path) == initial, "ordinary fetch restores original pin");
    check(fetch_dependencies(app, {.update = true}, error), error);
    check(read_fetch_lock(lock_path, lock, error), error);
    const auto second = lock.entries.front().git_revision;
    check(second.size() == 40 && second != first, "update advances the branch pin");

    write_file(manifest, R"(.{name: "app", deps: .{remote: .{git: "../remote.git", tag: "v1"}}})");
    check(fetch_dependencies(app, {.update = true}, error) &&
          read_fetch_lock(lock_path, lock, error) && lock.entries.front().git_revision == first,
          "resolve Git tag");
    write_file(manifest, ".{name: \"app\", deps: .{remote: .{git: \"../remote.git\", rev: \"" + second + "\"}}}");
    check(fetch_dependencies(app, {.update = true}, error) &&
          read_fetch_lock(lock_path, lock, error) && lock.entries.front().git_revision == second,
          "resolve explicit Git revision");
    const auto updated = read_file(lock_path);
    fs::rename("remote.git", "removed.git");
    check(fetch_dependencies(app, {.offline = true}, error) && read_file(lock_path) == updated, error);
    Manifest mod;
    std::vector<DependencySource> sources;
    check(load_dependency_sources(app, mod, sources, error) && sources.size() == 1 &&
          read_file(sources.front().root / "src/lib.keel").find("43") != std::string::npos,
          "load pinned checkout while the remote is absent");
    check(!fetch_dependencies(app, {.update = true}, error) && read_file(lock_path) == updated,
          "unavailable remote preserves existing lock");
    write_file(manifest, R"(.{name: "app", deps: .{remote: .{git: "../remote.git", tag: "v1", branch: "main"}}})");
    check(!fetch_dependencies(app, {}, error) && read_file(lock_path) == updated, "reject multiple selectors");
    write_file(manifest, R"(.{name: "app", deps: .{remote: .{git: "../work/keel.mod"}}})");
    check(!fetch_dependencies(app, {.update = true}, error) && read_file(lock_path) == updated,
          "malformed repository preserves existing lock");
    write_file(manifest, R"(.{name: "app", deps: .{remote: .{git: "../remote.git"}}})");
    fs::remove_all(cache / ("remote-" + second.substr(0, 12)));
    check(!fetch_dependencies(app, {.offline = true}, error) && read_file(lock_path) == updated,
          "offline fetch fails for missing checkout");
}

void test_manifests() {
    Manifest mod;
    std::string err;
    const auto fp = generate_fingerprint("service");
    check(fp == generate_fingerprint("service"), "deterministic fingerprint");
    check(fp != generate_fingerprint("service", 41), "fork gets a distinct identity");
    check(verify_fingerprint("service", fp), "verify fingerprint");
    check(!verify_fingerprint("impostor", fp), "reject mismatched package checksum");
    auto hex = format_fingerprint_hex(fp);
    hex.insert(6, "_");
    const auto contents = ".{name: \"service\", fingerprint: " + hex + R"(,
        version: "1.2.3", keel: "0.1.0",
        paths: ["src", "keel.mod"],
        capabilities: [.fs, .net, .env, .ffi, .unsafe],
        deps: .{sql: .{package: "pg_wire", version: "1.8.0", lazy: true,
                         options: .{tls: true, max_rows: -5, backend: .fast, tag: "db"}},
                local: .{path: "../lib"}},
        dev_deps: .{sim: .{version: "0.1.0"}},
        build_deps: .{generator: .{version: "2.1.0"}},
        links_native: Some("keel_service"),
    })";
    check(parse_keel_mod(contents, mod, err), err);
    check(mod.name == "service" && mod.fingerprint == fp && mod.capabilities.size() == 5,
          "manifest identity and capability declarations");
    const auto& sql = mod.deps.at("sql");
    check(sql.package == "pg_wire" && sql.lazy && std::get<bool>(sql.options.at("tls")) &&
          std::get<int64_t>(sql.options.at("max_rows")) == -5 &&
          std::get<EnumOptionValue>(sql.options.at("backend")).tag == "fast",
          "typed dependency declaration");
    check(mod.deps.at("local").path == "../lib" && mod.dev_deps.contains("sim") &&
          mod.build_deps.contains("generator") && mod.links_native == "keel_service", "scoped dependencies");
    for (const auto* bad : {
             "name: \"service\"", "{name: \"service\"",
             "{name: \"service\"} trailing", "{name: \"service\", name: \"twice\"}",
             "{name: \"../service\"}", "{name: \"service\", paths: [\"../private\"]}",
             "{name: \"service\", capabilities: [.unknown]}",
             "{name: \"service\", capabilities: [.ffi, .ffi]}",
             "{name: \"service\", capabilities: [\"net\"]}",
             "{name: \"service\", version: \"1.2.3oops\"}",
             "{name: \"service\", fingerprint: 0x10000000000000000}",
             "{name: \"service\", deps: .{local: .{path: \"../lib\", url: \"x\"}}}",
             "{name: \"service\", version: sys()}"}) {
        check(!parse_keel_mod(bad, mod, err) && err.starts_with("keel.mod:"), bad);
        check(mod.fingerprint == fp, "failed manifest parse preserves prior output");
    }
    check(parse_keel_mod("{name: \"legacy\", dependencies: [\"dep\"]}", mod, err), err);
    check(mod.fingerprint == 0 && mod.deps.empty() && mod.dependencies.size() == 1,
          "legacy manifest compatibility");

    WorkspaceManifest work;
    check(parse_keel_work(R"(.{keel: "0.1.0", members: ["services/*", "tools/gen"],
        overrides: .{pg_wire: "../pg"}, registries: .{corp: "sparse+https://pkg.example/index/"},
        remote_cache: .{url: "grpcs://cache.example:9092", mode: .read_only_local_ci_write}})",
        work, err), err);
    check(work.members.size() == 2 && work.overrides.at("pg_wire") == "../pg" &&
          work.registries.contains("corp") && work.remote_cache_mode == "read_only_local_ci_write",
          "workspace settings");
    check(!parse_keel_work("{members: [\"a\", \"./a\"]}", work, err), "duplicate normalized members");
    check(!parse_keel_work("{members: [\"../a\"]}", work, err), "escaping workspace member");
    check(!parse_keel_work("{}", work, err), "missing workspace members");

    TempDir tmp;
    check(init_package(tmp.path.string(), "service", "bin", err), err);
    write_file(tmp.path / "src/lib.keel", "");
    write_file(tmp.path / "tests/z_test.keel", "");
    write_file(tmp.path / "tests/a_test.keel", "");
    write_file(tmp.path / "tests/unrelated.keel", "");
    fs::create_directory(tmp.path / "tests/directory_test.keel");
    mod.name = "service";
    const auto layout = synthesize_default_dag(tmp.path.string(), mod);
    check(fs::path(layout.entry_bin).filename() == "main.keel" &&
          fs::path(layout.entry_lib).filename() == "lib.keel" && layout.test_files.size() == 2 &&
          fs::path(layout.test_files.front()).filename() == "a_test.keel", "default layout is sorted");
    check(eject_build_keel(mod, layout).find("b.add_lib") != std::string::npos, "default graph ejection");
}

void test_options() {
    BuildOptions first;
    std::string err;
    first.declare_bool("tls", "Enable TLS", false);
    first.declare_string("label", "Build label", "prod");
    first.declare_i64("workers", "Worker count", 4);
    check(first.declare_enum("backend", "Storage backend", {"local", "remote"}, "local", err), err);
    const auto defaults = first.option_hash();
    check(first.apply_flag("tls", "1", err), err);
    check(first.apply_flag("workers", "-9223372036854775808", err), err);
    check(first.apply_flag("label", "\"quoted\"\\directory\nline\r\t", err), err);
    check(first.apply_flag("backend", ".remote", err), err);
    check(first.option_hash() != defaults, "effective config changes the option hash");
    const auto configured = first.option_hash();
    for (const auto* invalid : {"", "9223372036854775808", "-9223372036854775809", "1ab", " 4"}) {
        check(!first.apply_flag("workers", invalid, err), "reject invalid i64");
    }
    check(!first.apply_flag("tls", "yes", err) && !first.apply_flag("backend", "bogus", err) &&
          !first.apply_flag("unknown", "1", err) && !first.apply_value("tls", int64_t{1}, err),
          "strict flag and typed value validation");
    check(first.option_hash() == configured, "invalid flags preserve the configured hash");
    check(!first.declare_enum("workers", "", {"ready"}, "ready", err) &&
          !first.declare_enum("other", "", {"ready", "ready"}, "ready", err), "duplicate schema rejected");

    BuildOptions reordered;
    check(reordered.declare_enum("backend", "", {"local", "remote"}, "remote", err), err);
    reordered.declare_i64("workers", "", std::numeric_limits<int64_t>::min());
    reordered.declare_string("label", "", "\"quoted\"\\directory\nline\r\t");
    reordered.declare_bool("tls", "", true);
    check(first.option_hash() == reordered.option_hash(), "declaration order and help do not affect config");
    check(first.render_help().find("local|remote") != std::string::npos, "enum choices in help");

    const auto module = first.emit_build_cfg_keel();
    check(module.find("Option_backend.remote") != std::string::npos &&
          module.find(R"("\"quoted\"\\directory\nline\r\t")") != std::string::npos,
          "build_cfg preserves typed enum and escaped string values");
    const auto scanned = detail::BuildLexer(module).scan();
    check(!scanned.invalid, "generated build_cfg tokenizes as Keel");
    detail::build_script::BuildScript config;
    detail::build_script::ScriptReader(module, scanned.tokens, config).read();
    check(config.package_path == std::vector<std::string>{"build_cfg"} && config.decls.size() == 5,
          "generated build_cfg parses with all typed declarations");
}

void test_phase0_option_values() {
    check(parse_cli_uint("0") == 0 &&
          parse_cli_uint("18446744073709551615") == std::numeric_limits<uint64_t>::max(),
          "bench and test accept the full unsigned input range");
    for (const std::string_view invalid : {"", "-1", "+1", " 1", "1extra", "18446744073709551616"}) {
        check(!parse_cli_uint(invalid), "bench and test reject malformed or overflowing counts");
    }
    check(parse_release_symbols("none") == ReleaseSymbols::None &&
          parse_release_symbols("line-tables") == ReleaseSymbols::LineTables,
          "release symbol modes parse explicitly");
    check(!parse_release_symbols("") && !parse_release_symbols("full"),
          "unknown release symbol modes are rejected");
}

void test_resolution() {
    std::string err;
    SemVer version;
    check(SemVer::parse("4294967295.0.12", version) && version.major == 4294967295u, "semver ceiling");
    for (const auto* raw : {"1.2", "01.2.3", "1.2.3.x", "1.2.3oops", "4294967296.0.1", "-1.0.0", "1..0"}) {
        check(!SemVer::parse(raw, version), raw);
    }
    const auto fp = generate_fingerprint("pg_wire", 10);
    const auto v1 = package_instance_id("pg_wire", fp, {1, 0, 0});
    const auto v2 = package_instance_id("pg_wire", fp, {2, 0, 0});
    const auto codec_id = package_instance_id("codec", 0, {0, 2, 0});
    BuildOptions schema;
    check(schema.declare({"tls", "", false, false, {}, true}, err), err);
    schema.declare_i64("rows", "", 16);
    schema.declare_string("label", "", "default");
    check(schema.declare_enum("backend", "", {"local", "remote"}, "local", err), err);

    Manifest app;
    check(parse_keel_mod(R"(.{name: "app", deps: .{
        pg_v1: .{package: "pg_wire", version: "1.2.0",
                 options: .{tls: false, rows: 32, backend: .remote, label: "true"}},
        pg_v2: .{package: "pg_wire", version: "2.0.1"},
    }})", app, err), err);

    MinVerResolver resolver;
    resolver.add_workspace_override("codec", "packages/codec");
    resolver.set_option_schema("pg_wire", {1, 0, 0}, schema);
    resolver.add_requirement({"other", "pg", "pg_wire", fp, {1, 4, 0}, {
        {"tls", "true", false, std::nullopt}, {"rows", "32", false, std::nullopt}}, {}});
    for (const auto& [alias, dep] : app.deps) check(resolver.add_requirement("app", alias, dep, err), err);
    resolver.add_requirement({v1, "codec", "codec", 0, {0, 2, 0}, {}, {}});
    resolver.add_requirement({v2, "codec", "codec", 0, {0, 3, 0}, {}, {}});
    ResolutionGraph graph;
    check(resolver.resolve(graph, err), err);
    check(graph.packages.size() == 4 && graph.alias_map.at("app::pg_v1") == v1 &&
          graph.alias_map.at("app::pg_v2") == v2 && graph.alias_map.at("other::pg") == v1,
          "same-major merge and side-by-side aliases");
    const auto first = std::ranges::find(graph.packages, v1, &ResolvedPackage::mangled_id);
    check(first != graph.packages.end() && first->selected_version == SemVer{1, 4, 0} &&
          first->dependencies.at("codec") == codec_id, "MinVer picks maximum lower bound and wires closure");
    check(graph.packages.front().local_override_path == "packages/codec", "workspace override");
    check(apply_package_options(*first, schema, err), err);
    check(std::get<bool>(schema.find("tls")->current_value) &&
          std::get<int64_t>(schema.find("rows")->current_value) == 32 &&
          std::get<std::string>(schema.find("label")->current_value) == "true" &&
          std::get<EnumOptionValue>(schema.find("backend")->current_value).tag == "remote",
          "typed options propagate to the dependency configuration");

    const auto success = graph.packages.size();
    auto bad = resolver;
    bad.add_requirement({"conflicting", "pg", "pg_wire", fp, {1, 3, 0}, {{"rows", "42", false, std::nullopt}}, {}});
    check(!bad.resolve(graph, err) && err.find("conflicting") != std::string::npos &&
          err.find("rows") != std::string::npos && graph.packages.size() == success,
          "conflicting option names both requesters and preserves graph");
    bad = resolver;
    bad.add_requirement({"typed", "pg", "pg_wire", fp, {1, 3, 0},
                         {{"rows", {}, false, OptionValue{std::string("32")}}}, {}});
    check(!bad.resolve(graph, err) && err.find("expects i64") != std::string::npos, "reject type mismatch");
    bad = resolver;
    bad.add_requirement({"app", "pg_v1", "pg_wire", fp, {2, 1, 0}, {}, {}});
    check(!bad.resolve(graph, err) && err.find("alias conflict") != std::string::npos, "reject alias rebinding");
    bad = resolver;
    bad.add_requirement({"impostor", "pg", "pg_wire", generate_fingerprint("pg_wire", 11), {1, 0, 0}, {}, {}});
    check(!bad.resolve(graph, err) && err.find("fingerprints") != std::string::npos, "reject identity substitution");
    bad = resolver;
    bad.add_requirement({codec_id, "pg", "pg_wire", fp, {1, 0, 0}, {}, {}});
    check(!bad.resolve(graph, err) && err.find("cycle") != std::string::npos, "reject dependency cycle");

    Manifest another = app;
    app.links_native = another.links_native = "pg";
    another.version = "2.0.0";
    check(!validate_links_native_unique({app, another}, err), "native linkage conflict across major versions");
}

void test_registry_and_lockfile() {
    check(blake3_hex("") == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262",
          "BLAKE3 empty vector");
    check(blake3_hex("abc") == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85",
          "BLAKE3 abc vector");
    std::string input(8193, '\0');
    for (size_t i = 0; i < input.size(); ++i) input[i] = static_cast<char>(i % 251);
    check(blake3_hex(std::string_view(input).substr(0, 64)) ==
          "4eed7141ea4a5cd4b788606bd23f46e212af9cacebacdc7d1f4c6dc7f2511b98", "BLAKE3 block");
    check(blake3_hex(std::string_view(input).substr(0, 1024)) ==
          "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7", "BLAKE3 exact chunk");
    check(blake3_hex(std::string_view(input).substr(0, 1025)) ==
          "d00278ae47eb27b34faecf67b4fe263f82d5412916c1ffd97c8cb7fb814b8444", "BLAKE3 two chunks");
    check(blake3_hex(input) == "bab6c09cb8ce8cf459261398d2e7aef35700bf488116ceb94a36d0f5f1b7bc3b",
          "BLAKE3 multi-level tree");

    std::string err;
    check(sparse_index_rel_path("a") == "1/a" && sparse_index_rel_path("ab") == "2/ab" &&
          sparse_index_rel_path("abc") == "3/a/abc" && sparse_index_rel_path("abcd") == "ab/cd/abcd" &&
          sparse_index_rel_path("../a").empty(), "sparse index routing");
    check(validate_sparse_index_url("sparse+https://pkg.example:8443/index/", err), err);
    for (const auto* invalid : {"https://pkg.example/index/", "sparse+http://pkg.example/",
                                "sparse+https:///anything/", "sparse+https://me@pkg.example/",
                                "sparse+https://pkg.example:65536/", "sparse+https://pkg.example/%0a/",
                                "sparse+https://pkg.example/index?bad=/", "sparse+https://pkg.example/no_slash"}) {
        check(!validate_sparse_index_url(invalid, err), invalid);
    }
    const std::string commit(40, 'a');
    check(validate_git_source("https://git.example/p.git", commit, err), err);
    check(!validate_git_source("file:///etc/passwd", commit, err) &&
          !validate_git_source("https://git.example/p.git", "main", err), "reject mutable or local Git source");

    TempDir temp;
    const auto root = temp.path / "tree";
    const auto mirrored = temp.path / "mirror";
    write_file(root / "src/lib.keel", input);
    write_file(root / "README", "excluded");
    write_file(mirrored / "src/lib.keel", input);
    write_file(mirrored / "README", "different");
    const auto hash = compute_package_tree_hash(root.string(), {"src"});
    check(hash.starts_with("blake3-") && hash.size() == 71 &&
          hash == compute_package_tree_hash(mirrored.string(), {"src"}), "whitelist and root independence");
    check(compute_package_tree_hash((temp.path / "missing").string(), {}).empty() &&
          compute_package_tree_hash(root.string(), {"../escape"}).empty(), "reject missing or escaping tree");
    std::error_code symlink_error;
    fs::create_symlink(root / "README", root / "src/external", symlink_error);
    if (!symlink_error) {
        check(compute_package_tree_hash(root.string(), {"src"}).empty(), "reject symlinks in package tree");
        fs::remove(root / "src/external");
    }

    LockEntry prior;
    prior.name = "pkg";
    prior.version = "1.1.0";
    prior.hash = hash;
    prior.url = "sparse+https://pkg.example/index/";
    prior.capabilities = {"net"};
    prior.fingerprint = generate_fingerprint(prior.name);
    LockEntry updated = prior;
    updated.version = "1.2.0";
    updated.capabilities = {"unsafe", "net", "fs", "ffi"};
    updated.options = {{"backend", EnumOptionValue{"fast"}}, {"count", int64_t{-10}}, {"tls", true},
                       {"label", std::string("\"a\"\\b\n")}};
    updated.dependencies = {{"codec", "1.0.0"}};
    LockEntry v2 = prior;
    v2.version = "2.0.0";
    v2.url = "git+https://git.example/p.git#" + commit;
    v2.lazy = true;
    v2.capabilities = {"env"};
    Lockfile lock{{v2, updated}};
    const std::string canonical = serialize_keel_lock(lock);
    std::ranges::reverse(lock.entries);
    std::ranges::reverse(lock.entries[0].capabilities);
    check(serialize_keel_lock(lock) == canonical, "lock order independent of input order");

    Lockfile parsed;
    check(parse_keel_lock(canonical, parsed, err), err);
    check(parsed.entries.size() == 2 && parsed.entries[0].options == updated.options &&
          parsed.entries[0].dependencies == updated.dependencies &&
          parsed.entries[1].git_revision == commit && parsed.entries[1].lazy &&
          serialize_keel_lock(parsed) == canonical, "lock data round trip");
    const auto keel_lock = ".{lock_version: 1, packages: [.{name: \"pkg\", version: \"1.2.0\", "
        "source: \"https://pkg.example/a\", hash: \"" + hash + "\", capabilities: [.ffi, .unsafe],},],}";
    check(parse_keel_lock("// Keel lockfile\n" + keel_lock, parsed, err) &&
          parsed.entries.size() == 1, err);
    check(parse_keel_lock(keel_lock.substr(1), parsed, err) && parsed.entries[0].name == "pkg", err);
    for (const auto& corrupt : {
             std::string("{}"), std::string("{\"lock_version\":1,\"packages\":[],}"),
             std::string("{\"lock_version\":2,\"packages\":[]}"),
             std::string("{/* comment */\"lock_version\":1,\"packages\":[]}"),
             canonical + "junk", serialize_keel_lock({{prior, updated}})}) {
        check(!parse_keel_lock(corrupt, parsed, err) && !err.empty(), "reject corrupt lock or duplicate family");
    }
    check(parsed.entries.size() == 1, "failed lock parse preserves output");

    std::vector<SparseIndexRecord> index;
    const auto line = "{ \"name\": \"pkg\", \"vers\": \"1.2.0\", \"hash\": \"" + hash +
                      "\", \"url\": \"https://pkg.example/pkg.tar\", \"capabilities\": [\"ffi\"] }";
    check(parse_sparse_index_ndjson("\n" + line + "\r\n", index, err) && index.size() == 1, err);
    check(!parse_sparse_index_ndjson(line + "\n" + line, index, err) &&
          !parse_sparse_index_ndjson("{\"name\":\"pkg\",\"name\":\"forged\"}", index, err) &&
          index.size() == 1, "sparse index must be well-formed and unique");
    check(verify_locked_entry(updated, true, root.string(), {"src"}, err), err);
    check(verify_locked_entry(v2, false, "not-a-real-directory", {}, err), "inactive lazy verification skips I/O");
    write_file(root / "src/lib.keel", "tampered");
    check(!verify_locked_entry(updated, true, root.string(), {"src"}, err) &&
          err.find("integrity violation") != std::string::npos, "reject tampered package");
    const auto escalations = audit_capability_escalation({{v2, prior}}, lock);
    check(escalations.size() == 1 && escalations[0].old_version == "1.1.0" &&
          escalations[0].added_capabilities == std::vector<std::string>{"ffi", "fs", "unsafe"},
          "capability delta compares matching compatibility families");

    const auto cache = temp.path / "packages";
    const auto vendor = temp.path / "vendor";
    write_file(cache / hash / "src/lib.keel", input);
    check(vendor_packages({{updated}}, cache.string(), vendor.string(), err), err);
    check(verify_locked_entry(updated, true, (vendor / "pkg-1.2.0").string(), {}, err), err);
    write_file(vendor / "pkg-1.2.0" / "src/lib.keel", "local modification");
    check(!vendor_packages({{updated}}, cache.string(), vendor.string(), err), "preserve existing modified vendor tree");
}

void test_tidy_transitive_lock_hygiene() {
    TempDir tmp;
    const auto app = tmp.path / "app";
    const auto lib = app / "deps" / "lib";
    write_file(app / "keel.mod", R"({
        name: "app",
        version: "0.1.0",
        paths: ["src"],
        deps: .{lib: .{package: "lib", path: "deps/lib"}},
    })");
    write_file(app / "src/main.keel", "package app\n");
    write_file(lib / "keel.mod", R"({
        name: "lib",
        version: "0.1.0",
        paths: ["src"],
        deps: .{
            shared: .{package: "shared", path: "../../shared"},
            util: .{package: "util", version: "0.1.0"},
        },
        dev_deps: .{testonly: .{package: "testonly", path: "../../testonly"}},
    })");
    write_file(lib / "src/lib.keel", "package lib\n");
    write_file(app / "shared/keel.mod", R"({name: "shared", version: "0.2.0", paths: ["src"]})");
    write_file(app / "shared/src/lib.keel", "package shared\n");
    write_file(app / "testonly/keel.mod", R"({name: "testonly", version: "0.1.0", paths: ["src"]})");
    write_file(app / "testonly/src/lib.keel", "package testonly\n");

    Manifest manifest;
    std::string error;
    check(parse_keel_mod(read_file(app / "keel.mod"), manifest, error), error);
    Lockfile prior;
    prior.entries.push_back(LockEntry{
        .name = "util", .version = "0.1.0", .hash = "blake3-util", .url = "registry:util"});
    prior.entries.push_back(LockEntry{
        .name = "ghost", .version = "0.1.0", .hash = "blake3-ghost", .url = "registry:ghost"});

    tidy_detail::LockSynchronizer sync(app, prior);
    check(sync.sync(manifest, error), error);
    const auto& lock = sync.lock();
    std::set<std::string> names;
    std::string shared_url;
    for (const auto& entry : lock.entries) {
        names.insert(entry.name);
        if (entry.name == "shared") shared_url = entry.url;
    }
    check(names.contains("lib") && names.contains("shared") && names.contains("util"),
          "transitive dependency graph keeps the real dependencies");
    check(!names.contains("ghost"),
          "same-version transitive retention does not resurrect a different dependency name");
    check(!names.contains("testonly"),
          "transitive dependency traversal ignores a dependency's dev_deps");
    check(shared_url == "path:shared",
          "transitive path URLs are relative to the project root, not the intermediate package");
}

void test_build_graph() {
    StepDag dag;
    const auto make_step = [&](std::string name, StepKind kind) {
        BuildStep step;
        step.name = std::move(name);
        step.kind = kind;
        return dag.add_step(std::move(step));
    };
    const auto generator = make_step("generator", StepKind::WriteFiles);
    const auto independent = make_step("independent", StepKind::CompileLib);
    const auto compile = make_step("compile", StepKind::CompileExe);
    const auto install = make_step("install", StepKind::Install);
    (void)make_step("unused", StepKind::Run);
    const auto gen = dag.make_generated_output(generator, ".keel-cache/gen/table.keel");
    dag.add_file(generator, gen, "package table");
    dag.add_module(compile, "table", gen);
    dag.depend_on(install, compile);
    dag.depend_on(install, independent);
    std::string err;
    std::vector<std::vector<StepId>> plan;
    check(dag.parallel_plan(install, plan, err), err);
    check(plan == std::vector<std::vector<StepId>>{{generator, independent}, {compile}, {install}},
          "independent steps share a batch and unreachable steps are pruned");
    check(dag.prune_and_schedule(install) == std::vector<StepId>{generator, independent, compile, install},
          "topological linear order");
    auto bad = dag;
    bad.depend_on(generator, install);
    check(!bad.validate(err) && err.find("cycle") != std::string::npos, "implicit LazyPath edges detect cycles");
    bad = dag;
    bad.consume_lazy_path(compile, {generator, ".keel-cache/missing", true});
    check(!bad.validate(err) && err.find("undeclared LazyPath") != std::string::npos, "reject forged output");
    bad = dag;
    (void)bad.make_generated_output(independent, "./.keel-cache/gen/table.keel");
    check(!bad.validate(err) && err.find("conflicting output") != std::string::npos, "canonical output conflicts");
    bad = dag;
    (void)bad.make_generated_output(independent, ".keel-cache/gen");
    check(!bad.validate(err) && err.find("overlapping output") != std::string::npos, "directory output conflicts");
    bad = dag;
    BuildStep update;
    update.name = "update";
    update.kind = StepKind::UpdateSourceFiles;
    bad.depend_on(generator, bad.add_step(std::move(update)));
    check(!bad.validate(err) && err.find("UpdateSourceFiles") != std::string::npos, "install cannot transitively write sources");
    bad = dag;
    bad.depend_on(compile, kInvalidStep);
    check(!bad.validate(err) && err.find("invalid dependency") != std::string::npos, "reject dangling dependency");

    Manifest mod;
    mod.name = "app";
    ManifestDependency codec;
    codec.package = "codec";
    mod.deps.emplace("codec", codec);
    const std::string script = R"(
        package build
        import std.build.{Build}
        enum Backend { local, remote }
        pub fn build(mut b: Build) -> void {
            // std.net is harmless in a comment or a string.
            let tls = b.option[bool]("tls", "std.net", false)
            let workers = b.option[i64]("workers", "Threads", 4)
            let label = b.option[String]("label", "Package label", "test")
            let backend = b.option[Backend]("backend", "Backend", .local)
            let target = b.standard_target()
            let fmt_tool = b.add_exe(name: "fmt_tool", root: b.path("tools/fmt.keel"), target: b.host)
            let generate = b.add_run_artifact(fmt_tool)
            generate.add_file_arg(b.path("schema.txt"))
            let generated = generate.add_output_file("schema.keel")
            let srv = b.add_exe(name: "app", root: b.path("src/main.keel"), target: target)
            srv.add_generated_module("schema", generated)
            let cfg = b.add_options()
            cfg.add("workers", workers)
            cfg.add("backend", backend)
            srv.add_options("config", cfg)
            if tls && target.os == .linux {
                let addons = b.add_write_files()
                srv.add_generated_module("feature", addons.add("feature.keel", label))
            }
            b.install_artifact(srv)
        }
    )";
    BuildOptions options;
    BuildEvalResult result;
    BuildEvalDomain domain{"x86_64-linux-gnu", "aarch64-macos-none",
                           {{"tls", "true"}, {"workers", "8"}, {"backend", "remote"}}};
    check(domain.evaluate(script, mod, dag, options, result, err), err);
    check(result.entry_source == "src/main.keel" && result.targets.at("install") == result.default_target &&
          result.graph_key.to_hex().size() == 16, "selected installed entry and graph identity");
    check(dag.steps()[0].target == "aarch64-macos-none" && dag.steps()[1].outputs.size() == 1 &&
          !dag.steps()[1].side_effect, "host code generator is tracked as a cacheable transformation");
    check(dag.steps()[2].modules.size() == 3 && dag.steps()[2].target == "x86_64-linux-gnu" &&
          dag.steps()[2].package_dependencies.contains("codec"), "typed options and generated inputs wire edges");
    check(std::get<int64_t>(options.find("workers")->current_value) == 8, "evaluator applies typed flags");
    const auto enabled_key = result.graph_key.to_hex();
    check(evaluate_build_keel(script, mod, "x86_64-linux-gnu", dag, options, result, err), err);
    check(result.graph_key.to_hex() != enabled_key && dag.steps()[2].modules.size() == 2,
          "flags change graph and can enable conditional steps");
    const auto prior_key = result.graph_key.to_hex();
    // The final case intentionally keeps `orelse` to cover its legacy
    // diagnostic path; the other cases exercise domain restrictions.
    for (const auto* unsafe : {
        "import std.net\npub fn build(mut b: Build) -> void {}",
        "pub fn build(mut b: Build) -> void { unsafe { b.path(\"ok\") } }",
        "pub fn build(mut b: Build) -> void { b.path(\"../outside\") }",
        "pub fn build(mut b: Build) -> void { if false { system(\"echo\") } }",
        "pub fn build(mut b: Build) -> void { b.add_system_cmd(\"echo\") }",
        "pub fn build(mut b: Build) -> void { let t = b.option[bool](\"t\", \"x\") orelse \"bad\" }"}) {
        check(!evaluate_build_keel(unsafe, mod, "x86_64-linux-gnu", dag, options, result, err) &&
              err.find("BuildEvalDomain") != std::string::npos && result.graph_key.to_hex() == prior_key, unsafe);
    }
    check(!evaluate_build_keel(R"(pub fn build(b: Build) {
    if false { let msg = f"{foreign()}" }
})", mod, "x86_64-linux-gnu", dag, options, result, err) &&
          err == "build.keel:2:29: BuildEvalDomain: call is outside the std.build allowlist" &&
          result.graph_key.to_hex() == prior_key, "forbidden template call retains its source location");

    // This fixture intentionally keeps typed legacy bindings, grouped
    // signatures, `using let`, and `++` to cover compatibility parsing.
    check(evaluate_build_keel(R"(//! Build the legacy options.
        package build
        lazy import std.build.{Build as Builder}
        enum Flavor { dev(), release }
        pub comptime fn build(own mut b: (i64),) -> (void) {
            using let mut label: String = "before"
            label = if true { "build" ++ "-label" } else { "other" }
            const signed = -0x8_0
            if false { let value = missing[0].another }
            b
                .path(root: "src/main.keel")
        }
    )", mod, "x86_64-linux-gnu", dag, options, result, err) &&
          std::get<std::string>(options.find("label")->current_value) == "before" &&
          std::get<int64_t>(options.find("signed")->current_value) == -128,
          err.empty() ? "typed legacy bindings and grouped syntax must preserve their values" : err);

    // This fixture intentionally keeps the legacy `i64` builder parameter.
    check(evaluate_build_keel("pub fn build(mut b: i64) -> void { let enable_tls = false }",
                             mod, "x86_64-linux-gnu", dag, options, result, err) &&
          options.find("enable_tls") && result.entry_source == "src/main.keel", "legacy build script fixture");
    const auto legacy_key = result.graph_key.to_hex();
    const BuildEvalDomain legacy{"x86_64-linux-gnu", {}, {{"enable_tls", "true"}}};
    check(legacy.evaluate("pub fn build(mut b: i64) -> void { let enable_tls = false }",
                          mod, dag, options, result, err) &&
          std::get<bool>(options.find("enable_tls")->current_value) &&
          result.graph_key.to_hex() != legacy_key, "legacy build options honor command-line flags");

    check(evaluate_build_keel(R"(pub fn build(mut b: Build) -> void {
            b.add_exe("host_tool", b.path("tools/main.keel"), b.host)
            b.add_exe("client", b.path("src/main.keel"), b.standard_target())
        })", mod, "wasm32-wasi-none", dag, options, result, err), err);
    check(dag.steps()[0].target != "wasm32-wasi-none" && dag.steps()[1].target == "wasm32-wasi-none",
          "legacy evaluator uses the native build host for tools during cross builds");

    auto native_mod = mod;
    native_mod.capabilities.push_back("proc");
    check(evaluate_build_keel(R"(pub fn build(mut b: Build) -> void {
        let codegen = b.add_system_cmd(["generator", "two words"])
        let generated = codegen.add_output_file("generated.cc")
        let lib = b.add_lib("codec", b.path("src/lib.keel"))
        lib.add_c_source_files([b.path("native/decode.c"), generated], ["-DTEST=1"])
        lib.add_include_path(b.path("headers"))
        lib.link_system_library("z")
        lib.link_system_library("framework:Foundation")
    })", native_mod, "aarch64-macos-none", dag, options, result, err), err);
    const auto& native = dag.steps()[result.entry_step];
    check(native.kind == StepKind::CompileLib && native.native_sources.size() == 2 &&
          native.native_sources[1].flags == std::vector<std::string>{"-DTEST=1"} &&
          native.include_paths.front().rel_path == "headers" &&
          native.system_libraries == std::vector<std::string>{"z", "framework:Foundation"} &&
          dag.prune_and_schedule(result.default_target) == std::vector<StepId>{0, 1} &&
          dag.steps()[0].kind == StepKind::SystemCommand && dag.steps()[0].args[1] == "two words",
          "native artifact methods record ordered inputs, flags, libraries and codegen dependencies");
    check(!evaluate_build_keel(R"(pub fn build(mut b: Build) -> void {
        b.add_system_cmd(["generator"])
    })", mod, "aarch64-macos-none", dag, options, result, err) &&
          err.find(".proc") != std::string::npos, "host command requires manifest permission");

    TempDir tmp;
    write_file(tmp.path / "src/main.keel", "");
    write_file(tmp.path / "src/lib.keel", "");
    write_file(tmp.path / "tests/smoke_test.keel", "");
    write_file(tmp.path / "benches/hot_bench.keel", "");
    const auto layout = synthesize_default_dag(tmp.path.string(), mod);
    check(synthesize_default_step_dag(layout, mod, "x86_64-linux-gnu", dag, result, err), err);
    check(result.targets.size() == 5 && result.entry_source == "src/main.keel" &&
          dag.prune_and_schedule(result.targets.at("test")).size() == 7 &&
          dag.prune_and_schedule(result.targets.at("bench")).size() == 7 &&
          dag.prune_and_schedule(result.targets.at("doc")).size() == 3, "default install/run/test/bench/doc graph");
}

void test_action_cache() {
    TempDir tmp;
    ActionCache cache(tmp.path);
    BuildStep library;
    library.name = "compile:lib";
    library.kind = StepKind::CompileLib;
    library.output_path = "out/lib.o";
    library.inputs.push_back({kInvalidStep, "src/lib.keel", false});
    BuildStep consumer;
    consumer.name = "compile:app";
    consumer.output_path = "out/app.o";
    BuildStep linker;
    linker.name = "link";
    linker.output_path = "out/app";
    BuildStep side_effect;
    side_effect.name = "run";
    side_effect.kind = StepKind::Run;
    side_effect.side_effect = true;

    ActionSpec lib_spec{"keelc@123", "aarch64-macos-none", "debug", {{"src/lib.keel", blake3_hex("private-v1")}}};
    ActionSpec app_spec{"keelc@123", "aarch64-macos-none", "debug", {}};
    ActionSpec link_spec = app_spec;
    std::string err;
    CachedActionResult lib, app, linked, ignored;
    int lib_compiles = 0, app_compiles = 0, links = 0, runs = 0;
    const auto lib_compile = [&](ActionOutputs& out, std::string&) {
        ++lib_compiles;
        out.artifacts[library.output_path] = "lib-object-" + std::to_string(lib_compiles);
        out.public_bmeta = lib_compiles < 3 ? "pub fn sum(i64) i64" : "pub fn sum(i64, i64) i64";
        return true;
    };
    const auto app_compile = [&](ActionOutputs& out, std::string&) {
        ++app_compiles;
        out.artifacts[consumer.output_path] = "app-object-" + std::to_string(app_compiles);
        return true;
    };
    const auto link = [&](ActionOutputs& out, std::string&) {
        ++links;
        out.artifacts[linker.output_path] = "linked-" + std::to_string(links);
        return true;
    };
    const auto evaluate = [&] {
        check(cache.run(library, lib_spec, lib_compile, lib, err), err);
        app_spec.inputs["pkg::lib.bmeta"] = lib.compile_digest();
        check(cache.run(consumer, app_spec, app_compile, app, err), err);
        link_spec.inputs["lib"] = lib.artifact_digest();
        link_spec.inputs["app"] = app.artifact_digest();
        check(cache.run(linker, link_spec, link, linked, err), err);
    };

    evaluate();
    const auto initial = lib;
    evaluate();
    check(lib_compiles == 1 && app_compiles == 1 && links == 1, "warm build restores all three actions");
    lib_spec.inputs.at("src/lib.keel") = blake3_hex("private-v2");
    evaluate();
    check(lib_compiles == 2 && links == 2 && app_compiles == 1 &&
          lib.artifact_digest() != initial.artifact_digest() && lib.compile_digest() == initial.compile_digest(),
          "a private edit recompiles and relinks, with downstream compilation cut off");
    lib_spec.inputs.at("src/lib.keel") = blake3_hex("public-v3");
    evaluate();
    check(lib_compiles == 3 && links == 3 && app_compiles == 2 &&
          lib.compile_digest() != initial.compile_digest(), "public .bmeta changes recompile downstream");
    check(cache.metrics().hits == 4 && cache.metrics().misses == 8, "deterministic cache accounting");

    const auto run = [&](ActionOutputs&, std::string&) { ++runs; return true; };
    check(cache.run(side_effect, {}, run, ignored, err) && cache.run(side_effect, {}, run, ignored, err) &&
          runs == 2 && cache.metrics().bypasses == 2, "side effects always execute");
    auto incomplete = lib_spec;
    incomplete.inputs.clear();
    check(!cache.run(library, incomplete, lib_compile, ignored, err), "cache rejects untracked inputs");
    check(!cache.read_blob("../bad", err), "invalid CAS digest cannot reach filesystem");

    ActionCache reopened(tmp.path);
    check(reopened.run(library, lib_spec, lib_compile, ignored, err) && lib_compiles == 3,
          "action cache survives reopening");
    std::string bytes;
    const auto blob = lib.artifacts.at(library.output_path);
    check(reopened.read_blob(blob, bytes) && bytes == "lib-object-3", "CAS returns verified artifact bytes");
    const auto blob_path = GlobalCacheLayout(tmp.path).cas_path(blob);
    set_writable(blob_path);
    write_file(blob_path, "corrupt");
    check(!reopened.read_blob(blob, bytes) && reopened.run(library, lib_spec, lib_compile, ignored, err) &&
          lib_compiles == 4 && reopened.metrics().misses == 1, "a corrupt blob triggers a rebuild");
    check(reopened.trim(0, err) && reopened.metrics().action_evictions == 8 &&
          reopened.metrics().blob_evictions == 11, err);
    check(fs::is_empty(tmp.path / "ac") && fs::is_empty(tmp.path / "cas"), "trim reclaims unreferenced CAS");

    ActionCache parallel(tmp.path);
    ActionSpec spec{"keelc@123", "aarch64-macos-none", "debug", {}};
    std::atomic<int> attempts = 0;
    const auto invoke = [&] {
        CachedActionResult result;
        std::string error;
        return parallel.run(consumer, spec, [&](ActionOutputs& out, std::string&) {
            ++attempts;
            out.artifacts[consumer.output_path] = "shared";
            return true;
        }, result, error);
    };
    auto first = std::async(std::launch::async, invoke);
    auto second = std::async(std::launch::async, invoke);
    check(first.get() && second.get() && attempts == 1 && parallel.metrics().hits == 1 &&
          parallel.metrics().misses == 1, "concurrent identical actions coalesce");
    spec.options_key = "release";
    check(!parallel.run(consumer, spec, [](ActionOutputs&, std::string&) -> bool {
        throw std::runtime_error("compiler failed");
    }, ignored, err) && err.find("compiler failed") != std::string::npos, "failed action produces diagnostics");
    check(parallel.run(consumer, spec, app_compile, ignored, err), "failed action can be retried");
}

void test_global_cache_layout_and_sealing() {
    TempDir tmp;
    const auto global = tmp.path / "global";
    const auto local = tmp.path / "local";
    ActionCache cache(global, local);
    BuildStep step;
    step.name = "compile:lib";
    step.kind = StepKind::CompileLib;
    step.output_path = "out/lib.o";
    const ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug", {}};
    CachedActionResult result;
    std::string error;
    check(cache.run(step, spec, [](ActionOutputs& out, std::string&) {
        out.artifacts["out/lib.o"] = "sealed-object";
        out.public_bmeta = "pub fn sum(i64) i64";
        return true;
    }, result, error), error);

    const GlobalCacheLayout layout(global);
    const auto key = ActionCache::action_key(step, spec);
    const auto action = layout.action_path(key);
    check(fs::is_regular_file(action), "action cache record published");
    check(action.parent_path().filename().string() == key.substr(0, 2), "2-char action shard");
    check(is_read_only(action), "action cache record sealed read-only");

    const auto artifact = result.artifacts.at("out/lib.o");
    const auto blob = layout.cas_path(artifact);
    check(fs::is_regular_file(blob), "CAS blob published");
    check(blob.parent_path().filename().string() == artifact.substr(0, 2), "2-char CAS shard");
    check(is_read_only(blob), "CAS blob sealed 0444");
    check(result.artifact_sizes.at("out/lib.o") == std::string_view("sealed-object").size(),
          "artifact size recorded for stat-only hits");
    check(result.public_bmeta && result.public_bmeta_size == std::string_view("pub fn sum(i64) i64").size(),
          "public bmeta size recorded");
    check(is_read_only(layout.cas_path(*result.public_bmeta)), "public bmeta sealed 0444");
    check(!fs::exists(local / "cas") && !fs::exists(local / "ac"), "local project cache stays thin");
}

void test_cache_root_resolution() {
    TempDir tmp;
    const auto env_global = (tmp.path / "env-global").string();
    const auto env_local = (tmp.path / "env-local").string();
    EnvGuard global_env("KEEL_GLOBAL_CACHE_DIR", env_global.c_str());
    EnvGuard local_env("KEEL_LOCAL_CACHE_DIR", env_local.c_str());
    const auto project = tmp.path / "project";
    check(resolve_global_cache_root() == fs::path(env_global).lexically_normal(),
          "KEEL_GLOBAL_CACHE_DIR is honored");
    check(resolve_global_cache_root(tmp.path / "explicit") ==
          (tmp.path / "explicit").lexically_normal(), "explicit global override wins");
    check(resolve_local_cache_root(project) == fs::path(env_local).lexically_normal(),
          "KEEL_LOCAL_CACHE_DIR is honored");
    check(resolve_local_cache_root(project, tmp.path / "explicit-local") ==
          (tmp.path / "explicit-local").lexically_normal(), "explicit local override wins");
    const auto roots = resolve_cache_roots(project);
    check(roots.global == fs::path(env_global).lexically_normal() &&
          roots.local == fs::path(env_local).lexically_normal() && roots.global_packages_enabled,
          "resolved roots use environment overrides");
    EnvGuard explicit_env("KEEL_GLOBAL_CACHE_DIR", nullptr);
    EnvGuard explicit_local("KEEL_LOCAL_CACHE_DIR", nullptr);
    const auto defaults = resolve_cache_roots(project);
    check(defaults.local == (project / ".keel-cache").lexically_normal(),
          "project-local cache is the default");
}

void test_stat_only_hit_and_integrity_audit() {
    TempDir tmp;
    const auto global = tmp.path / "global";
    ActionCache cache(global, tmp.path / "local");
    BuildStep step;
    step.name = "compile:app";
    step.kind = StepKind::CompileExe;
    step.output_path = "out/app.o";
    const ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug", {}};
    CachedActionResult result;
    std::string error;
    check(cache.run(step, spec, [](ActionOutputs& out, std::string&) {
        out.artifacts["out/app.o"] = "abcdefgh";
        return true;
    }, result, error), error);

    const GlobalCacheLayout layout(global);
    const auto blob = layout.cas_path(result.artifacts.at("out/app.o"));
    check(verify_cas(global, result, false, error), error);
    set_writable(blob);
    write_file(blob, "xxxxxxxx");
    check(verify_cas(global, result, false, error), "stat-only hot path trusts same-size metadata");
    check(!verify_integrity(global, result, error), "full integrity audit catches same-size tampering");
    const auto report = verify_integrity(global);
    check(report.checked == 1 && report.corrupted == 1 && report.corrupt_digests.front() ==
          result.artifacts.at("out/app.o"), "whole-cache verify reports the corrupted blob");
    write_file(blob, "short");
    check(!verify_cas(global, result, false, error), "stat-only hot path catches size mismatch");
}

void test_workspace_hash_index() {
    TempDir tmp;
    const auto local = tmp.path / "local";
    const auto source = tmp.path / "src/lib.keel";
    write_file(source, "package lib\npub fn answer() -> i64 { 42 }\n");
    WorkspaceHashIndex index = WorkspaceHashIndex::for_local_cache(local);
    std::string error;
    const auto first = index.hash_file(source, error);
    check(first && *first == blake3_hex("package lib\npub fn answer() -> i64 { 42 }\n"), error);
    check(index.full_reads() == 1 && index.hits() == 0, "first hash reads the file");
    const auto second = index.hash_file(source, error);
    check(second == first && index.hits() == 1 && index.full_reads() == 1,
          "unchanged file hits the stat index without a read");

    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    write_file(source, "package lib\npub fn answer() -> i64 { 43 }\n");
    const auto third = index.hash_file(source, error);
    check(third && *third != *first && index.full_reads() == 2,
          "same-size content edit invalidates via mtime");
    check(index.save(error), error);

    WorkspaceHashIndex reopened = WorkspaceHashIndex::for_local_cache(local);
    check(reopened.load(error), error);
    const auto fourth = reopened.hash_file(source, error);
    check(fourth == third && reopened.hits() == 1 && reopened.full_reads() == 0,
          "persistent stat index survives reopening");
    check(fs::is_regular_file(local / "stat-index.v1"), "stat index persisted in the local cache");
    check(save_step_dag_snapshot(local, "dag-snapshot-bytes", error), error);
    std::string snapshot;
    check(load_step_dag_snapshot(local, snapshot, error) && snapshot == "dag-snapshot-bytes",
          "local step DAG snapshot round-trips");
}

void test_cross_project_virtualized_cache() {
    TempDir tmp;
    const auto global = tmp.path / "global";
    const auto proj_a = tmp.path / "proj_a";
    const auto proj_b = tmp.path / "proj_b";
    const auto dep_a = tmp.path / "deps_a/pkg_x";
    const auto dep_b = tmp.path / "deps_b/pkg_x";
    const std::string workspace_source = "package app\npub fn run() -> i64 { 1 }\n";
    const std::string package_source = "package pkg_x\npub fn shared() -> i64 { 7 }\n";
    write_file(proj_a / "src/lib.keel", workspace_source);
    write_file(proj_b / "src/lib.keel", workspace_source);
    write_file(dep_a / "src/lib.keel", package_source);
    write_file(dep_b / "src/lib.keel", package_source);

    const auto package_prefix = package_virtual_prefix("pkg_x", "1.0.0", blake3_hex("pkg_x-1.0.0"));
    const auto make_virtualizer = [&](const fs::path& project, const fs::path& dep) {
        PathVirtualizer virtualizer;
        virtualizer.add_mapping(project.string(), workspace_virtual_prefix("app"));
        virtualizer.add_mapping(dep.string(), package_prefix);
        return virtualizer;
    };
    const auto virtualizer_a = make_virtualizer(proj_a, dep_a);
    const auto virtualizer_b = make_virtualizer(proj_b, dep_b);

    BuildStep step;
    step.name = "compile:app";
    step.kind = StepKind::CompileExe;
    step.output_path = "out/app.o";
    const auto make_spec = [&](const fs::path& project, const fs::path& dep) {
        ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug", {}};
        spec.inputs[normalize_cache_path((project / "src/lib.keel").string())] = blake3_hex(workspace_source);
        spec.inputs[normalize_cache_path((dep / "src/lib.keel").string())] = blake3_hex(package_source);
        return spec;
    };
    const auto spec_a = make_spec(proj_a, dep_a);
    const auto spec_b = make_spec(proj_b, dep_b);
    const auto step_a = [&] {
        auto copy = step;
        copy.inputs.push_back({kInvalidStep, normalize_cache_path((proj_a / "src/lib.keel").string()), false});
        copy.inputs.push_back({kInvalidStep, normalize_cache_path((dep_a / "src/lib.keel").string()), false});
        return copy;
    }();
    const auto step_b = [&] {
        auto copy = step;
        copy.inputs.push_back({kInvalidStep, normalize_cache_path((proj_b / "src/lib.keel").string()), false});
        copy.inputs.push_back({kInvalidStep, normalize_cache_path((dep_b / "src/lib.keel").string()), false});
        return copy;
    }();
    check(ActionCache::action_key(step_a, spec_a, virtualizer_a) ==
          ActionCache::action_key(step_b, spec_b, virtualizer_b),
          "virtualized paths produce identical action keys");
    check(devirtualize_path(workspace_virtual_prefix("app") + "/src/lib.keel", virtualizer_a) ==
          normalize_cache_path((proj_a / "src/lib.keel").string()), "workspace path round-trips");
    check(devirtualize_path(package_prefix + "/src/lib.keel", virtualizer_b) ==
          normalize_cache_path((dep_b / "src/lib.keel").string()), "package path round-trips");

    int executions = 0;
    const auto execute = [&](ActionOutputs& out, std::string&) {
        ++executions;
        out.artifacts["out/app.o"] = "cross-project-object";
        return true;
    };
    std::string error;
    CachedActionResult first, second;
    ActionCache cache_a(global, proj_a / ".keel-cache");
    cache_a.set_path_virtualizer(virtualizer_a);
    check(cache_a.run(step_a, spec_a, execute, first, error), error);
    check(executions == 1, "project A executes once");

    ActionCache cache_b(global, proj_b / ".keel-cache");
    cache_b.set_path_virtualizer(virtualizer_b);
    check(cache_b.run(step_b, spec_b, execute, second, error), error);
    check(executions == 1, "project B reuses the global action cache with zero executions");
    check(second.artifacts == first.artifacts && cache_b.metrics().hits == 1,
          "project B records a global cache hit");
}

void test_singleflight_lock() {
    TempDir tmp;
    const auto lock_path = GlobalCacheLayout(tmp.path / "global").lock_path(blake3_hex("shared-action"));
    std::atomic<int> active{0};
    std::atomic<int> max_active{0};
    std::atomic<int> acquisitions{0};
    const auto worker = [&] {
        SingleflightLock lock(lock_path);
        ++acquisitions;
        const auto now = ++active;
        auto observed = max_active.load();
        while (now > observed && !max_active.compare_exchange_weak(observed, now)) {}
        std::this_thread::sleep_for(std::chrono::milliseconds(40));
        --active;
    };
    auto first = std::async(std::launch::async, worker);
    auto second = std::async(std::launch::async, worker);
    first.get();
    second.get();
    check(acquisitions == 2 && max_active == 1, "flock serializes separate descriptors");

    const auto global = tmp.path / "global";
    BuildStep step;
    step.name = "compile:shared";
    step.kind = StepKind::CompileExe;
    step.output_path = "out/shared.o";
    const ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug", {}};
    std::atomic<int> executions{0};
    const auto invoke = [&](ActionCache& cache, std::string& error) {
        CachedActionResult result;
        return cache.run(step, spec, [&](ActionOutputs& out, std::string&) {
            ++executions;
            std::this_thread::sleep_for(std::chrono::milliseconds(80));
            out.artifacts["out/shared.o"] = "singleflight";
            return true;
        }, result, error);
    };
    ActionCache cache_a(global, tmp.path / "local_a");
    ActionCache cache_b(global, tmp.path / "local_b");
    std::string error_a, error_b;
    auto build_a = std::async(std::launch::async, [&] { return invoke(cache_a, error_a); });
    auto build_b = std::async(std::launch::async, [&] { return invoke(cache_b, error_b); });
    const bool ok_a = build_a.get();
    const bool ok_b = build_b.get();
    check(ok_a && ok_b, error_a + error_b);
    check(executions == 1, "dual-process singleflight executes the action exactly once");
}

void test_cache_cli() {
    TempDir tmp;
    const auto global = tmp.path / "global";
    const auto local = tmp.path / "local";
    ActionCache cache(global, local);
    BuildStep step;
    step.name = "compile:cli";
    step.kind = StepKind::CompileExe;
    step.output_path = "out/cli.o";
    const ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug", {}};
    CachedActionResult result;
    std::string error;
    check(cache.run(step, spec, [](ActionOutputs& out, std::string&) {
        out.artifacts["out/cli.o"] = "cli-blob";
        return true;
    }, result, error), error);

    const auto global_arg = "--global-cache-dir=" + global.string();
    const auto local_arg = "--local-cache-dir=" + local.string();
    const auto capture = [](std::vector<std::string> args) {
        std::vector<char*> argv;
        argv.reserve(args.size());
        for (auto& arg : args) argv.push_back(arg.data());
        std::ostringstream output;
        auto* previous = std::cout.rdbuf(output.rdbuf());
        const auto code = run_cache_cli(static_cast<int>(argv.size()), argv.data());
        std::cout.rdbuf(previous);
        return std::pair{code, output.str()};
    };

    const auto info = capture({"cache", "info", "--format=json", global_arg, local_arg});
    check(info.first == 0 && info.second.find("\"global_cache\"") != std::string::npos &&
          info.second.find("\"cas_count\":1") != std::string::npos &&
          info.second.find("\"ac_count\":1") != std::string::npos, info.second);
    const auto clean_verify = capture({"cache", "verify", global_arg});
    check(clean_verify.first == 0 && clean_verify.second.find("corrupted 0") != std::string::npos,
          clean_verify.second);

    const auto blob = GlobalCacheLayout(global).cas_path(result.artifacts.at("out/cli.o"));
    set_writable(blob);
    write_file(blob, "zzzzzzzz");
    const auto corrupt_verify = capture({"cache", "verify", global_arg});
    check(corrupt_verify.first == 1 && corrupt_verify.second.find("corrupted 1") != std::string::npos,
          corrupt_verify.second);

    const auto gc = capture({"cache", "gc", "--max-size=1", global_arg});
    check(gc.first == 0, gc.second);
    check(inspect_global_cache(global).total_bytes <= 1, "gc enforces the byte cap");
    const auto cleaned = capture({"cache", "clean", global_arg});
    check(cleaned.first == 0, cleaned.second);
    const auto after = inspect_global_cache(global);
    check(after.cas_count == 0 && after.ac_count == 0 && after.total_bytes <= 1,
          "clean removes entries after clearing read-only bits");
}

void test_fetch_global_package_cache() {
    TempDir tmp;
    const auto global = tmp.path / "global";
    const auto global_text = global.string();
    EnvGuard global_cache_dir("KEEL_GLOBAL_CACHE_DIR", global_text.c_str());
    EnvGuard cache_dir("KEEL_CACHE_DIR", nullptr);
    EnvGuard global_opt_in("KEEL_GLOBAL_CACHE", nullptr);

    const auto app = tmp.path / "app";
    const auto original_dir = fs::current_path();
    struct RestoreDirectory {
        fs::path path;
        ~RestoreDirectory() { std::error_code ignored; fs::current_path(path, ignored); }
    } restore{original_dir};
    fs::current_path(tmp.path);
    const auto git = [](const char* command) { check(std::system(command) == 0, command); };
    git("git init -q --bare remote.git");
    git("git init -q -b main work");
    write_file("work/keel.mod", R"(.{name: "remote"})");
    write_file("work/src/lib.keel", "package remote\npub fn answer() -> i64 { 42 }\n");
    git("git -C work add .");
    git("git -C work -c user.name=Keel -c user.email=keel@example.invalid -c commit.gpgsign=false commit -qm first");
    git("git -C work push -q ../remote.git main");
    git("git --git-dir=remote.git symbolic-ref HEAD refs/heads/main");
    write_file(app / "keel.mod", R"(.{name: "app", deps: .{remote: .{git = "../remote.git", branch = "main"}}})");

    std::string error;
    check(fetch_dependencies(app, {}, error), error);
    Lockfile lock;
    check(read_fetch_lock(app / "keel.lock", lock, error) && lock.entries.size() == 1, error);
    const auto& hash = lock.entries.front().hash;
    check(hash.starts_with("blake3-") && hash.size() == 71, "lock records a content hash");
    const auto hex = hash.substr(7);
    const auto package = GlobalCacheLayout(global).package_path(hex);
    check(package.parent_path().filename().string() == hex.substr(0, 2), "2-char package shard");
    check(fs::is_regular_file(package / "src/lib.keel"), "package published into the global cache");
    check(is_read_only(package / "src/lib.keel"), "global package files are read-only");
    check(fetch_dependencies(app, {.offline = true}, error), "offline fetch reuses the global package");
}

void test_tidy_x_dependency() {
    TempDir tmp;
    const auto project = tmp.path / "app";
    write_file(tmp.path / "dependency/keel.mod", R"({name: "driver_dependency", version: "0.1.0"})");
    write_file(tmp.path / "dependency/src/lib.keel", "package driver_dependency\n");
    write_file(project / "src/main.keel", "package app\nimport x\nimport x.pg\n");
    for (const std::string group : {"deps", "dev_deps", "build_deps"}) {
        write_file(project / "keel.mod",
            "{name: \"app\", version: \"0.1.0\", " + group +
            ": {x: {package: \"driver_dependency\", path: \"../dependency\"}}}");
        std::string error;
        const auto report = tidy_project(project, {}, error);
        check(error.empty(), error);
        Manifest manifest;
        check(parse_keel_mod(read_file(project / "keel.mod"), manifest, error), error);
        check(report.removed_deps.empty() && manifest.has_dependency_alias("x"),
              "tidy preserves a declared x alias in " + group);
    }
}

void test_keelc_tidy() {
    TempDir tmp;
    const auto app = tmp.path / "app";
    const auto helper = tmp.path / "deps" / "helper";
    const auto used = tmp.path / "deps" / "used";
    const auto unused = tmp.path / "deps" / "unused";

    write_file(tmp.path / "keel.work", R"({
        members: ["app", "deps/helper", "deps/used", "deps/unused"],
    })");
    write_file(app / "keel.mod", R"(.{name: "app", version: "0.1.0", paths: ["src", "keel.mod"], deps: .{
        unused: .{package: "unused", path: "../deps/unused"},
        used: .{package: "used", path: "../deps/used"},
    }})");
    write_file(app / "src/main.keel", R"(package app
import std.math
import used.{Thing}
import helper.util
import cached_pkg
import app.local
pub fn main() -> i64 { 0 }
)");
    write_file(app / "src/local.keel", "package app.local\n");
    write_file(app / "tests/checker.keel", "package app.tests\nimport used\n");
    write_file(helper / "keel.mod", R"({name: "helper", version: "0.3.0", paths: ["src"]})");
    write_file(helper / "src/lib.keel", "package helper\npub fn help() -> i64 { 1 }\n");
    write_file(used / "keel.mod", R"({name: "used", version: "0.1.0", paths: ["src"]})");
    write_file(used / "src/lib.keel", "package used\npub struct Thing {}\n");
    write_file(unused / "keel.mod", R"({name: "unused", version: "0.1.0", paths: ["src"]})");
    write_file(unused / "src/lib.keel", "package unused\n");

    std::string err;
    check(fetch_dependencies(app, {}, err), err);
    Lockfile initial_lock;
    check(read_fetch_lock(app / "keel.lock", initial_lock, err) && initial_lock.entries.size() == 2,
          "tidy fixture starts with both declared path dependencies locked");

    write_file(app / ".keel-cache/build_cfg.keel", "package build_cfg\n");
    write_file(app / ".keel-cache/graph.key", "graph\n");
    write_file(app / ".keel-cache/files/1/generated.keel", "package generated\n");
    write_file(app / ".keel-cache/orphan-old/keel.mod", R"({name: "orphan", version: "0.1.0"})");
    write_file(app / ".keel-cache/orphan-old/src/lib.keel", "package orphan\n");
    write_file(app / ".keel-cache/used-deadbeef1234/keel.mod", R"({name: "used", version: "0.1.0"})");
    write_file(app / ".keel-cache/used-deadbeef1234/src/lib.keel", "package used\n");
    write_file(app / ".keel-cache/cached_pkg-abcdef123456/keel.mod",
               R"({name: "cached_pkg", version: "0.2.0", paths: ["src"]})");
    write_file(app / ".keel-cache/cached_pkg-abcdef123456/src/lib.keel", "package cached_pkg\n");

    const auto before_manifest = read_file(app / "keel.mod");
    const auto before_lock = read_file(app / "keel.lock");
    const auto dry = tidy_project(app, {.check_only = true}, err);
    check(err.empty(), err);
    check(std::ranges::find(dry.added_deps, "helper") != dry.added_deps.end() &&
          std::ranges::find(dry.added_deps, "cached_pkg") != dry.added_deps.end(),
          "--check discovers workspace and cached imports");
    check(std::ranges::find(dry.removed_deps, "unused") != dry.removed_deps.end(),
          "--check reports the unused dependency");
    check(std::ranges::find(dry.pruned_cache, ".keel-cache/orphan-old") != dry.pruned_cache.end(),
          "--check reports the orphan cache entry");
    check(dry.unresolved_imports.empty() && dry.manifest_changed && dry.lockfile_changed && dry.changed(),
          "--check computes the complete dry-run diff");
    check(read_file(app / "keel.mod") == before_manifest && read_file(app / "keel.lock") == before_lock,
          "--check never modifies the manifest or lockfile");
    check(fs::is_directory(app / ".keel-cache/orphan-old"), "--check never prunes cache directories");

    const auto invoke = [](std::initializer_list<std::string> args) {
        std::vector<std::string> owned{"keelc"};
        owned.insert(owned.end(), args.begin(), args.end());
        std::vector<char*> argv;
        for (auto& value : owned) argv.push_back(value.data());
        std::ostringstream out;
        std::ostringstream output_error;
        auto* prior_out = std::cout.rdbuf(out.rdbuf());
        auto* prior_error = std::cerr.rdbuf(output_error.rdbuf());
        const int code = keel::build::run_tidy_cli(static_cast<int>(argv.size()), argv.data());
        std::cout.rdbuf(prior_out);
        std::cerr.rdbuf(prior_error);
        return std::tuple{code, std::move(out).str(), std::move(output_error).str()};
    };

    {
        const auto [code, output, cli_error] = invoke({"tidy", app.string(), "--check", "--json"});
        check(code == 1 && cli_error.empty(), "--check exits 1 before tidy");
        check(output.find("\"changed\":true") != std::string::npos &&
              output.find("\"unresolved_imports\":[]") != std::string::npos &&
              output.find("orphan-old") != std::string::npos,
              "JSON dry-run report is structured: " + output);
    }

    const auto report = tidy_project(app, {}, err);
    check(err.empty(), err);
    check(report.added_deps.size() == 2 && report.removed_deps.size() == 1 &&
          report.pruned_cache.size() == 1, "tidy applies the dry-run diff");
    check(report.manifest_changed && report.lockfile_changed && report.changed(), "tidy reports its changes");

    const auto manifest_text = read_file(app / "keel.mod");
    Manifest manifest;
    check(parse_keel_mod(manifest_text, manifest, err), err);
    check(manifest.deps.contains("used") && manifest.deps.contains("helper") &&
          manifest.deps.contains("cached_pkg") && !manifest.deps.contains("unused"),
          "tidy removes unused and adds discovered dependencies");
    check(manifest.deps.at("helper").path == "../deps/helper" &&
          manifest.deps.at("cached_pkg").path == ".keel-cache/cached_pkg-abcdef123456",
          "workspace and cache dependencies use relative paths");
    check(keel::build::tidy_detail::render_manifest(manifest) == manifest_text,
          "canonical keel.mod formatting round-trips through parse_keel_mod");
    check(manifest_text.find("    deps: {") != std::string::npos &&
          manifest_text.find("        cached_pkg: {") != std::string::npos &&
          manifest_text.find("        helper: {") != std::string::npos &&
          manifest_text.find("        used: {") != std::string::npos,
          "dependencies are sorted with four-space indentation");

    Lockfile lock;
    check(read_fetch_lock(app / "keel.lock", lock, err), err);
    check(lock.entries.size() == 3, "lockfile contains exactly the tidied direct dependencies");
    for (const auto& entry : lock.entries) {
        check(entry.name != "unused", "unused dependency removed from keel.lock");
        check(entry.hash.starts_with("blake3-"), "synced lock entries carry fetch-compatible digests");
    }
    check(read_file(app / "keel.lock") == serialize_keel_lock(lock), "keel.lock remains canonical");

    check(fs::is_regular_file(app / ".keel-cache/build_cfg.keel") &&
          fs::is_regular_file(app / ".keel-cache/graph.key") &&
          fs::is_regular_file(app / ".keel-cache/files/1/generated.keel"),
          "cache pruning strictly preserves build artifacts");
    check(fs::is_directory(app / ".keel-cache/used-deadbeef1234") &&
          fs::is_directory(app / ".keel-cache/cached_pkg-abcdef123456"),
          "cache pruning preserves active dependencies");
    check(!fs::exists(app / ".keel-cache/orphan-old"), "cache pruning removes orphan package directories");

    const auto clean = tidy_project(app, {.check_only = true}, err);
    check(err.empty() && !clean.changed() && clean.added_deps.empty() && clean.removed_deps.empty() &&
          clean.pruned_cache.empty() && clean.unresolved_imports.empty() &&
          !clean.manifest_changed && !clean.lockfile_changed,
          "--check is strictly idempotent after tidy");
    {
        const auto [code, output, cli_error] = invoke({"tidy", app.string(), "--check", "--format=json"});
        check(code == 0 && cli_error.empty(), "--check exits 0 after tidy");
        check(output.find("\"changed\":false") != std::string::npos, "clean JSON report has no changes");
    }
    const auto second = tidy_project(app, {}, err);
    check(err.empty() && !second.changed() && read_file(app / "keel.mod") == manifest_text,
          "a second tidy write is a no-op");

    const auto broken = tmp.path / "broken";
    write_file(broken / "keel.mod", R"({
    name: "broken",
    version: "0.1.0",
    keel: "0.1.0",
    paths: ["src"],
    capabilities: [],
}
)");
    write_file(broken / "src/main.keel", "package broken\nimport ghost\n");
    const auto unresolved = tidy_project(broken, {}, err);
    check(err.empty() && unresolved.unresolved_imports.size() == 1 &&
          unresolved.unresolved_imports.front() == "ghost" && !unresolved.changed(),
          "unresolved imports are reported without inventing dependencies");
    {
        const auto [code, output, cli_error] = invoke({"tidy", broken.string(), "--json"});
        check(code == 1 && cli_error.empty(), "unresolved imports exit 1");
        check(output.find("\"unresolved_imports\":[\"ghost\"]") != std::string::npos,
              "unresolved imports appear in the JSON report");
    }

    {
        const auto [missing_code, missing_output, missing_error] =
            invoke({"tidy", (tmp.path / "no-project").string()});
        check(missing_code == 2 && missing_output.empty() &&
              missing_error.find("cannot find keel.mod") != std::string::npos,
              "missing keel.mod exits 2 with a clear error");
    }
    {
        const auto [code, output, cli_error] = invoke({"tidy", "--bogus"});
        check(code == 2 && output.empty() && cli_error.find("invalid argument") != std::string::npos,
              "invalid tidy arguments exit 2");
    }
}

HostBmeta make_bmeta_fixture(std::string_view artifact,
                             std::string_view map_body = "generic-body-v1",
                             std::string_view crc_body = "comptime-closure-v1",
                             bool change_rare = false,
                             bool add_added = false,
                             bool change_sum = false,
                             bool add_secret = false) {
    HostBmeta meta;
    meta.pkg_name = "lib";
    meta.symbols.push_back(make_exported_symbol(
        ExportKind::Function, "sum", change_sum ? "pub fn sum(i64, i64) i64" : "pub fn sum(i64) i64",
        false, false));
    meta.symbols.push_back(make_exported_symbol(
        ExportKind::Function, "rare", change_rare ? "pub fn rare(i64, i64) i64" : "pub fn rare(i64) i64",
        false, false));
    meta.symbols.push_back(make_exported_symbol(ExportKind::Function, "map",
                                                "pub fn map[T](T) T", true, false, map_body));
    meta.symbols.push_back(make_exported_symbol(ExportKind::Function, "crc",
                                                "comptime fn crc([256]u32) u32", false, true,
                                                crc_body));
    if (add_added)
        meta.symbols.push_back(
            make_exported_symbol(ExportKind::Function, "added", "pub fn added(i64) i64", false, false));
    if (add_secret)
        meta.symbols.push_back(
            make_exported_symbol(ExportKind::Function, "secret", "pub fn secret() i64", false, false));
    return finalize_bmeta(std::move(meta), artifact);
}

std::string struct_layout_bmeta_json(bool wide_field) {
    std::ostringstream json;
    const std::string_view field_type = wide_field ? "i64" : "i32";
    json << R"({"version":1,"summary":{"package":"lib","fns":[],"methods":[],)"
         << R"("structs":[{"name":"Point","repr_c":false,"owner":"lib","unique":false,)"
         << R"("view":false,"type_params":[],"has_private_fields":false,"layout_fingerprint":")"
         << blake3_hex(std::string("[") + std::string(field_type) + "]")
         << R"(","pub_fields":[{"name":"x","type":")" << field_type << R"("}]}],)"
         << R"("enums":[],"traits":[],"aliases":[],"keys":[],"impls":[]}})";
    return json.str();
}

void test_struct_layout_early_cutoff() {
    TempDir tmp;
    ActionCache cache(tmp.path);
    const std::string bmeta_path = "lib::lib.bmeta";
    BuildStep consumer;
    consumer.name = "compile:app";
    consumer.output_path = "out/app.o";
    consumer.inputs.push_back({kInvalidStep, "src/app.keel", false});
    int consumer_compiles = 0;
    const HostBmeta* active = nullptr;

    std::string err;
    HostBmeta narrow;
    HostBmeta wide;
    check(parse_bmeta_json(struct_layout_bmeta_json(false), narrow, err), err);
    check(parse_bmeta_json(struct_layout_bmeta_json(true), wide, err), err);
    const auto* narrow_symbol = narrow.find_symbol("Point");
    const auto* wide_symbol = wide.find_symbol("Point");
    check(narrow_symbol && wide_symbol &&
              narrow_symbol->signature == wide_symbol->signature,
          "exported struct keeps its nominal signature across a field type change");
    check(narrow_symbol && wide_symbol &&
              narrow_symbol->symbol_digest != wide_symbol->symbol_digest,
          "a field type change feeds canonical layout into the per-symbol digest");
    check(narrow.semantic_fingerprint != wide.semantic_fingerprint,
          "a field type change moves the semantic fingerprint");
    if (!narrow_symbol || !wide_symbol) return;

    const auto run = [&](const HostBmeta& meta) {
        std::string bytes;
        check(encode_bmeta_bin(meta, bytes, err), err);
        active = &meta;
        ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug",
                        {{"src/app.keel", blake3_hex("app-source-v1")},
                         {bmeta_path, blake3_hex(bytes)}}};
        spec.upstreams[bmeta_path] = meta;
        CachedActionResult result;
        check(cache.run(consumer, spec, [&](ActionOutputs& out, std::string&) {
            ++consumer_compiles;
            out.artifacts[consumer.output_path] =
                "app-object-" + std::to_string(consumer_compiles);
            const auto* symbol = active->find_symbol("Point");
            check(symbol != nullptr, "consumer observes the exported struct symbol");
            UsedSymbols used;
            used.upstream_package = "lib";
            if (symbol) used.referenced.push_back({symbol->name, symbol->symbol_digest});
            used.normalize();
            out.used_symbols["lib"] = std::move(used);
            return true;
        }, result, err), err);
    };

    run(narrow);
    check(consumer_compiles == 1, "cold consumer compiles once");
    run(narrow);
    check(consumer_compiles == 1, "unchanged struct layout stays an exact cache hit");

    const auto invalidations = cache.early_cutoff_stats().invalidations;
    run(wide);
    check(consumer_compiles == 2,
          "changing an exported struct field from i32 to i64 misses Level-2 Early Cutoff");
    check(cache.early_cutoff_stats().invalidations == invalidations + 1,
          "the struct layout change is counted as an Early Cutoff invalidation");
}

void test_specialization_cache() {
    TempDir root;
    ActionCache consumer_a(root.path / "global", root.path / "worktree-a" / ".keel-cache");
    ActionCache consumer_b(root.path / "global", root.path / "worktree-b" / ".keel-cache");
    const SpecializationSpec original{
        .fn_id = blake3_hex("collections.map:fn[T,U](Slice[T],fn(T)->U)->Vec[U]:body-v1"),
        .concrete_type_args = {"i64", "String"},
        .target_abi_fingerprint = "aarch64-darwin-v1",
        .bmeta_deps = {{"collections", blake3_hex("collections contracts v1")}},
    };
    std::atomic<int> compilations{0};
    const std::string artifact("object\0bytes", 12);
    const auto compile = [&](std::string& out, std::string&) {
        ++compilations;
        out = artifact;
        return true;
    };
    const auto request = [&](ActionCache& cache, const SpecializationSpec& spec) {
        std::string digest, error;
        check(cache.run_specialization(spec, compile, digest, error), error);
        return digest;
    };
    auto first = std::async(std::launch::async, [&] { return request(consumer_a, original); });
    auto second = std::async(std::launch::async, [&] { return request(consumer_b, original); });
    const auto digest = first.get();
    check(digest == second.get() && compilations == 1,
          "worktrees sharing a specialization key execute one compile");
    check(digest == request(consumer_b, original) && compilations == 1,
          "a second package can load an existing specialization");
    std::string bytes;
    check(consumer_b.read_blob(digest, bytes) && bytes == artifact,
          "the matching specialization restores the compiled bytes from the global CAS");

    auto changed = original;
    changed.fn_id = blake3_hex("collections.map:fn[T,U](Slice[T],fn(T)->U)->Option[Vec[U]]:body-v1");
    check(specialization_key(changed) != specialization_key(original), "signature changes invalidate the key");
    (void)request(consumer_b, changed);
    changed = original;
    changed.fn_id = blake3_hex("collections.map:fn[T,U](Slice[T],fn(T)->U)->Vec[U]:body-v2");
    (void)request(consumer_b, changed);
    changed = original;
    changed.target_abi_fingerprint = "x86_64-linux-v1";
    (void)request(consumer_b, changed);
    changed = original;
    ++changed.spec_abi_rev;
    (void)request(consumer_b, changed);
    changed = original;
    changed.bmeta_deps["collections"] = blake3_hex("collections contracts v2");
    (void)request(consumer_b, changed);
    changed = original;
    std::swap(changed.concrete_type_args[0], changed.concrete_type_args[1]);
    (void)request(consumer_b, changed);
    check(compilations == 7, "function implementation, ABI, headers and ordered types invalidate the artifact");

    changed.concrete_type_args = {"i", "64String"};
    const auto failed = [](std::string&, std::string& error) {
        error = "compiler failed";
        return false;
    };
    std::string unpublished, error;
    check(!consumer_a.run_specialization(changed, failed, unpublished, error) &&
              unpublished.empty() && error == "compiler failed",
          "an unsuccessful compile publishes no specialization");
    (void)request(consumer_a, changed);
    check(compilations == 8, "a failed specialization can be retried from a new request");
}

void test_bmeta_binary_codec() {
    const auto meta = make_bmeta_fixture("obj-archive-v1");
    check(meta.semantic_fingerprint.size() == 64 && meta.link_fingerprint.size() == 64,
          "level fingerprints are 64-hex BLAKE3 digests");
    check(meta.find_symbol("map") && meta.find_symbol("map")->is_template &&
              meta.find_symbol("crc") && meta.find_symbol("crc")->is_comptime,
          "template and comptime flags survive finalization");
    const auto map_digest = meta.find_symbol("map")->symbol_digest;
    const auto changed_map = make_bmeta_fixture("obj-archive-v1", "generic-body-v2");
    check(changed_map.semantic_fingerprint != meta.semantic_fingerprint &&
              changed_map.find_symbol("map")->symbol_digest != map_digest,
          "generic template body feeds the symbol digest and semantic fingerprint");
    const auto changed_crc = make_bmeta_fixture("obj-archive-v1", "generic-body-v1", "closure-v2");
    check(changed_crc.find_symbol("crc")->symbol_digest != meta.find_symbol("crc")->symbol_digest,
          "private comptime closure body feeds the symbol digest");
    const auto link_only = make_bmeta_fixture("obj-archive-v2");
    check(link_only.semantic_fingerprint == meta.semantic_fingerprint &&
              link_only.link_fingerprint != meta.link_fingerprint,
          "private runtime body edits change only link_fingerprint");

    std::string bytes;
    std::string err;
    check(encode_bmeta_bin(meta, bytes, err), err);
    check(is_bmeta_bin(bytes) && bytes.size() > 84, "binary bmeta carries the KBM2 envelope");

    HostBmeta decoded;
    check(decode_bmeta_bin(bytes, decoded, err), err);
    check(decoded.pkg_name == meta.pkg_name && decoded.semantic_fingerprint == meta.semantic_fingerprint &&
              decoded.link_fingerprint == meta.link_fingerprint && decoded.symbols.size() == meta.symbols.size(),
          "binary bmeta round-trips header fields");
    for (size_t i = 0; i < meta.symbols.size(); ++i) {
        check(decoded.symbols[i].name == meta.symbols[i].name &&
                  decoded.symbols[i].signature == meta.symbols[i].signature &&
                  decoded.symbols[i].symbol_digest == meta.symbols[i].symbol_digest &&
                  decoded.symbols[i].is_template == meta.symbols[i].is_template &&
                  decoded.symbols[i].is_comptime == meta.symbols[i].is_comptime,
              "binary bmeta round-trips the sorted symbol table");
    }
    check(decoded.json_payload == meta.json_payload, "binary bmeta round-trips the canonical JSON payload");
    std::string reencoded;
    check(encode_bmeta_bin(decoded, reencoded, err) && reencoded == bytes,
          "binary bmeta encoding is byte-stable across decode/encode");

    BmetaEncoding encoding = BmetaEncoding::LegacyJson;
    HostBmeta via_decode;
    check(decode_bmeta(bytes, via_decode, &encoding, err) && encoding == BmetaEncoding::Binary,
          "transparent reader detects KBM2 binaries");

    auto corrupt = bytes;
    corrupt[corrupt.size() / 2] ^= 0x40;
    check(!decode_bmeta_bin(corrupt, decoded, err) && err.find("checksum") != std::string::npos,
          "bit-flipped payload is rejected by the checksum");
    check(!decode_bmeta_bin(bytes.substr(0, bytes.size() - 1), decoded, err), "truncated binary is rejected");
    check(!decode_bmeta_bin(bytes.substr(0, 40), decoded, err), "short binary is rejected");
    auto bad_magic = bytes;
    bad_magic[0] = 'X';
    check(!decode_bmeta_bin(bad_magic, decoded, err) && err.find("magic") != std::string::npos,
          "bad magic is rejected");
    auto bad_version = bytes;
    bad_version[4] = 9;
    bad_version[5] = 0;
    check(!decode_bmeta_bin(bad_version, decoded, err) && err.find("version") != std::string::npos,
          "unknown binary version is rejected");
    auto bad_checksum = bytes;
    bad_checksum.back() ^= 0x01;
    check(!decode_bmeta_bin(bad_checksum, decoded, err), "corrupted checksum is rejected");

    // Legacy stage-0 JSON envelope remains readable and convertible.
    const std::string legacy =
        R"({"version":1,"fingerprint":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",)"
        R"("semantic_fingerprint":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",)"
        R"("summary":{"package":"legacy","fns":[{"name":"ping","pure":true,"params":["i64"],"ret":"i64"},)"
        R"({"name":"table","comptime":true,"comptime_body":"fn table() [4]u32 { [1,2,3,4] }",)"
        R"("params":[],"ret":"[4]u32","type_params":[]}],"structs":[],"enums":[],"traits":[],)"
        R"("methods":[],"aliases":[],"keys":[],"impls":[]}})";
    HostBmeta legacy_meta;
    check(parse_bmeta_json(legacy, legacy_meta, err), err);
    check(legacy_meta.pkg_name == "legacy" && legacy_meta.find_symbol("ping") &&
              legacy_meta.find_symbol("table") && legacy_meta.find_symbol("table")->is_comptime,
          "legacy JSON bmeta is converted into a symbol table");
    const auto legacy_table_digest = legacy_meta.find_symbol("table")->symbol_digest;
    std::string legacy_bin;
    check(encode_bmeta_bin(legacy_meta, legacy_bin, err), err);
    HostBmeta legacy_decoded;
    check(decode_bmeta_bin(legacy_bin, legacy_decoded, err) &&
              legacy_decoded.find_symbol("table")->symbol_digest == legacy_table_digest &&
              legacy_decoded.json_payload.find("\"summary\"") != std::string::npos,
          "legacy summary payload survives a binary round-trip losslessly");
    HostBmeta legacy_via_reader;
    check(decode_bmeta(legacy, legacy_via_reader, &encoding, err) &&
              encoding == BmetaEncoding::LegacyJson,
          "transparent reader accepts legacy JSON bmeta");

    // Bulk C ABI: encode, decode to JSON, and fetch digests in a single call each.
    size_t encoded_len = 0;
    const char* encoded = keel_host_bmeta_encode_bin(meta.json_payload.data(), meta.json_payload.size(),
                                                     &encoded_len);
    check(encoded && encoded_len == bytes.size() && std::memcmp(encoded, bytes.data(), bytes.size()) == 0,
          "C ABI encoder produces the same envelope");
    size_t json_len = 0;
    const char* json_out = keel_host_bmeta_decode_json(encoded, encoded_len, &json_len);
    check(json_out && std::string_view(json_out, json_len) == meta.json_payload,
          "C ABI decoder exposes the canonical JSON payload");
    size_t digest_len = 0;
    const char* digests = keel_host_bmeta_symbol_digests(encoded, encoded_len, &digest_len);
    check(digests && std::string_view(digests, digest_len).find(meta.find_symbol("crc")->symbol_digest) !=
                         std::string_view::npos,
          "C ABI bulk symbol digest call reports per-symbol digests");
    keel_host_bmeta_free(digests);
    keel_host_bmeta_free(json_out);
    keel_host_bmeta_free(encoded);
    check(keel_host_bmeta_decode_json("XX", 2, &json_len) == nullptr &&
              keel_host_bmeta_last_error_code() != 0,
          "C ABI reports corrupt input without throwing");

    // Decode a batch of 50 binary .bmeta packages from disk.
    TempDir tmp;
    for (int package = 0; package < 50; ++package) {
        HostBmeta bulk;
        bulk.pkg_name = "pkg" + std::to_string(package);
        for (int symbol = 0; symbol < 200; ++symbol) {
            const auto name = "fn_" + std::to_string(package) + "_" + std::to_string(symbol);
            bulk.symbols.push_back(make_exported_symbol(ExportKind::Function, name,
                                                        "pub fn " + name + "(i64) i64", false, false));
        }
        const auto finalized = finalize_bmeta(std::move(bulk), "obj-" + std::to_string(package));
        std::string encoded_package;
        check(encode_bmeta_bin(finalized, encoded_package, err), err);
        write_file(tmp.path / (finalized.pkg_name + ".bmeta"), encoded_package);
    }
    size_t loaded_symbols = 0;
    for (int package = 0; package < 50; ++package) {
        const auto raw = read_file(tmp.path / ("pkg" + std::to_string(package) + ".bmeta"));
        HostBmeta loaded;
        check(decode_bmeta_bin(raw, loaded, err), err);
        loaded_symbols += loaded.symbols.size();
    }
    check(loaded_symbols == 10'000, "50-package binary load decodes every symbol");
}

void test_per_symbol_early_cutoff() {
    TempDir tmp;
    ActionCache cache(tmp.path);
    const std::string bmeta_path = "lib::lib.bmeta";
    BuildStep consumer;
    consumer.name = "compile:app";
    consumer.output_path = "out/app.o";
    consumer.inputs.push_back({kInvalidStep, "src/app.keel", false});
    int consumer_compiles = 0;
    const HostBmeta* active = nullptr;
    bool probe_secret = false;

    const auto usage = [&] {
        UsedSymbols used;
        used.upstream_package = "lib";
        for (const std::string_view name : {"sum", "map", "crc"}) {
            const auto* symbol = active->find_symbol(name);
            check(symbol != nullptr, "fixture exposes a referenced symbol");
            used.referenced.push_back({symbol->name, symbol->symbol_digest});
        }
        if (probe_secret) used.negative.push_back("secret");
        used.normalize();
        return used;
    };
    const auto compile = [&](ActionOutputs& out, std::string&) {
        ++consumer_compiles;
        out.artifacts[consumer.output_path] = "app-object-" + std::to_string(consumer_compiles);
        out.used_symbols["lib"] = usage();
        return true;
    };
    const auto run = [&](const HostBmeta& meta) {
        std::string bytes;
        std::string err;
        check(encode_bmeta_bin(meta, bytes, err), err);
        active = &meta;
        ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug",
                        {{"src/app.keel", blake3_hex("app-source-v1")},
                         {bmeta_path, blake3_hex(bytes)}}};
        spec.upstreams[bmeta_path] = meta;
        CachedActionResult result;
        check(cache.run(consumer, spec, compile, result, err), err);
        return result;
    };

    const auto v1 = make_bmeta_fixture("obj-v1");
    probe_secret = true;
    run(v1);
    check(consumer_compiles == 1, "cold consumer compiles once");
    const auto cold_hits = cache.early_cutoff_stats().hits();

    // Level 1: private runtime body edit -> link fingerprint only.
    const auto v2 = make_bmeta_fixture("obj-v2");
    run(v2);
    check(consumer_compiles == 1, "Level-1 link-only upstream rebuild does not recompile the consumer");
    check(cache.early_cutoff_stats().level1_hits == cold_hits + 1,
          "Level-1 cutoff is reported separately");
    run(v2);
    check(consumer_compiles == 1, "the published Level-1 mapping becomes an exact cache hit");

    // Level 2: unreferenced signature change.
    const auto v3 = make_bmeta_fixture("obj-v2", "generic-body-v1", "comptime-closure-v1", true);
    check(v3.semantic_fingerprint != v2.semantic_fingerprint,
          "unreferenced signature change moves the semantic fingerprint");
    run(v3);
    check(consumer_compiles == 1, "unreferenced pub fn change is cut off per symbol");
    check(cache.early_cutoff_stats().level2_hits >= 1, "Level-2 cutoff is reported separately");

    // Level 2: new non-conflicting export.
    const auto v4 = make_bmeta_fixture("obj-v2", "generic-body-v1", "comptime-closure-v1", true, true);
    run(v4);
    check(consumer_compiles == 1, "non-conflicting pub fn addition is cut off");

    // Referenced contract change -> rebuild.
    const auto v5 = make_bmeta_fixture("obj-v2", "generic-body-v1", "comptime-closure-v1", true, true, true);
    run(v5);
    check(consumer_compiles == 2, "referenced pub fn change invalidates the consumer");
    check(cache.early_cutoff_stats().invalidations >= 1, "invalidating change is counted");
    const auto result_after_rebuild = run(v5);
    check(consumer_compiles == 2, "rebuilt consumer is served from the exact cache afterwards");

    // Referenced generic template body change -> rebuild.
    const auto v6 = make_bmeta_fixture("obj-v2", "generic-body-v2", "comptime-closure-v1", true, true, true);
    run(v6);
    check(consumer_compiles == 3, "generic template body edit invalidates the consumer");

    // Reachable private comptime closure change -> rebuild.
    const auto v7 = make_bmeta_fixture("obj-v2", "generic-body-v2", "comptime-closure-v2", true, true, true);
    run(v7);
    check(consumer_compiles == 4, "comptime closure edit invalidates the consumer");

    // Negative lookup shadowing -> rebuild even though used symbols are unchanged.
    const auto v8 = make_bmeta_fixture("obj-v2", "generic-body-v2", "comptime-closure-v2", true, true, true, true);
    run(v8);
    check(consumer_compiles == 5, "shadowed negative lookup forces a rebuild");
    run(v8);
    check(consumer_compiles == 5, "post-shadowing rebuild is cached");
    check(result_after_rebuild.artifacts.size() == 1, "cached consumer result exposes its artifact");

    // Multi-worktree parity: identical interfaces yield identical envelopes,
    // symbol digests, and virtualized action keys at two distinct paths.
    TempDir worktree_a;
    TempDir worktree_b;
    std::string first_bytes, second_bytes, err;
    check(encode_bmeta_bin(make_bmeta_fixture("obj-v1"), first_bytes, err), err);
    check(encode_bmeta_bin(make_bmeta_fixture("obj-v1"), second_bytes, err), err);
    write_file(worktree_a.path / "pkg/lib.bmeta", first_bytes);
    write_file(worktree_b.path / "pkg/lib.bmeta", second_bytes);
    HostBmeta loaded_a, loaded_b;
    check(decode_bmeta_bin(read_file(worktree_a.path / "pkg/lib.bmeta"), loaded_a, err), err);
    check(decode_bmeta_bin(read_file(worktree_b.path / "pkg/lib.bmeta"), loaded_b, err), err);
    check(read_file(worktree_a.path / "pkg/lib.bmeta") ==
              read_file(worktree_b.path / "pkg/lib.bmeta") &&
              loaded_a.semantic_fingerprint == loaded_b.semantic_fingerprint &&
              loaded_a.link_fingerprint == loaded_b.link_fingerprint,
          "binary bmeta and fingerprints are identical across workspace roots");
    for (const auto& symbol : loaded_a.symbols) {
        const auto* mirror = loaded_b.find_symbol(symbol.name);
        check(mirror && mirror->symbol_digest == symbol.symbol_digest,
              "per-symbol digests are workspace-path independent");
    }
    PathVirtualizer virtual_a;
    PathVirtualizer virtual_b;
    virtual_a.add_mapping(worktree_a.path.generic_string(), "/keel-ws");
    virtual_b.add_mapping(worktree_b.path.generic_string(), "/keel-ws");
    const ActionSpec parity_a{"keelc@1", "aarch64-macos-none", "debug",
                              {{(worktree_a.path / "src/app.keel").generic_string(),
                                blake3_hex("same")}}};
    const ActionSpec parity_b{"keelc@1", "aarch64-macos-none", "debug",
                              {{(worktree_b.path / "src/app.keel").generic_string(),
                                blake3_hex("same")}}};
    check(ActionCache::action_key(consumer, parity_a, virtual_a) ==
              ActionCache::action_key(consumer, parity_b, virtual_b),
          "virtualized action keys match across two worktree roots");
    check(ActionCache::action_key(consumer, parity_a, virtual_a) !=
              ActionCache::action_key(consumer, parity_a, PathVirtualizer{}),
          "parity check actually virtualizes the workspace path");
}

void test_legacy_json_early_cutoff() {
    constexpr std::string_view compact =
        R"({"version":1,"fingerprint":"0123456789abcdef","summary":{"package":"lib",)"
        R"("fns":[{"name":"ping","pure":true,"params":["i64"],"ret":"i64"}]}})";
    constexpr std::string_view formatted = R"({
        "version": 1,
        "fingerprint": "0123456789abcdef",
        "summary": {
            "package": "lib",
            "fns": [ { "name": "ping", "pure": true, "params": [ "i64" ], "ret": "i64" } ]
        }
    })";
    constexpr std::string_view changed =
        R"({"version":1,"fingerprint":"0123456789abcdef","summary":{"package":"lib",)"
        R"("fns":[{"name":"ping","pure":false,"params":["i64"],"ret":"i64"}]}})";

    TempDir tmp;
    ActionCache cache(tmp.path);
    const std::string bmeta_path = "lib::lib.bmeta";
    BuildStep consumer;
    consumer.name = "compile:app";
    consumer.output_path = "out/app.o";
    consumer.inputs.push_back({kInvalidStep, "src/app.keel", false});
    int consumer_compiles = 0;

    const auto run = [&](std::string_view json) {
        std::string err;
        HostBmeta meta;
        check(decode_bmeta(json, meta, nullptr, err), err);
        const auto* ping = meta.find_symbol("ping");
        check(ping != nullptr, "legacy summary exposes the referenced function");
        ActionSpec spec{"keelc@1", "aarch64-macos-none", "debug",
                        {{"src/app.keel", blake3_hex("app-source-v1")},
                         {bmeta_path, blake3_hex(json)}}};
        spec.upstreams[bmeta_path] = meta;
        CachedActionResult result;
        check(cache.run(consumer, spec, [&](ActionOutputs& out, std::string&) {
            ++consumer_compiles;
            out.artifacts[consumer.output_path] = "app-object-" + std::to_string(consumer_compiles);
            out.used_symbols[meta.pkg_name] = {meta.pkg_name, {{ping->name, ping->symbol_digest}}, {}};
            return true;
        }, result, err), err);
        return meta;
    };

    const auto before = run(compact);
    check(consumer_compiles == 1, "cold consumer compiles once");
    const auto after_format = run(formatted);
    check(after_format.semantic_fingerprint == before.semantic_fingerprint &&
              after_format.find_symbol("ping")->symbol_digest == before.find_symbol("ping")->symbol_digest,
          "v1 JSON whitespace preserves both semantic and symbol digests");
    check(consumer_compiles == 1 && cache.early_cutoff_stats().level1_hits == 1,
          "whitespace-only v1 metadata change hits Level-1 Early Cutoff");

    const auto after_change = run(changed);
    check(after_change.semantic_fingerprint != before.semantic_fingerprint &&
              after_change.find_symbol("ping")->symbol_digest != before.find_symbol("ping")->symbol_digest,
          "v1 function purity changes both semantic and symbol digests");
    check(consumer_compiles == 2 && cache.early_cutoff_stats().invalidations == 1,
          "changing the referenced function's purity recompiles the consumer");
}

void test_wasm_chunks() {
    TempDir shared_cache;
    TempDir project_a;
    TempDir project_b;
    const auto abi = blake3_hex("wasm32-unknown-unknown:keel-wasm-v1");
    const auto packages = [&](const fs::path& root, std::string entry_name, bool changed_json) {
        const auto package = [&](std::string name, std::string content,
                                 std::vector<std::string> eager = {}, std::vector<std::string> lazy = {}) {
            const auto filename = name + ".keel";
            write_file(root / filename, content);
            HostBmeta contract;
            contract.pkg_name = name;
            contract.symbols.push_back(make_exported_symbol(ExportKind::Function, "api", "fn api() -> i64", false, false));
            contract = finalize_bmeta(std::move(contract), blake3_hex(content));
            return WasmPackage{std::move(name), std::move(contract.semantic_fingerprint),
                {{filename, read_file(root / filename)}}, std::move(eager), std::move(lazy)};
        };
        return std::vector{
            package("keel_rt_core", "toolchain runtime"),
            package("std_core", "toolchain std"),
            package("std.json", changed_json ? "fn private_fn() -> i64 { return 2 }" :
                                              "fn private_fn() -> i64 { return 1 }"),
            package("domain_order", "pub struct Order {}", {"std.json"}),
            package("ui_kit", "pub fn draw() -> void {}", {"domain_order", "std.json"}),
            package("editor", "pub fn editor() -> void {}", {"ui_kit"}),
            package("reports", "pub fn reports() -> void {}", {"domain_order"}),
            package(entry_name, "package " + entry_name, {"std.json"}, {"reports", "editor"}),
        };
    };

    const auto sources_a = packages(project_a.path, "app_a", false);
    auto sources_b = packages(project_b.path, "app_b", false);
    const auto first = WasmChunkPlanner::plan("app_a", abi, 3, sources_a);
    const auto second = WasmChunkPlanner::plan("app_b", abi, 3, sources_b);
    std::ranges::reverse(sources_b);
    const auto reordered = WasmChunkPlanner::plan("app_b", abi, 3, sources_b);
    check(second.order == reordered.order && second.importmap_json() == reordered.importmap_json(),
          "WASM plan is independent of package enumeration order");
    check(first.chunks.at("keel_rt_core").url == "keel_rt_core." + abi.substr(0, 16) + ".wasm" &&
          first.chunks.at("std_core").url == "std_core." +
              first.chunks.at("std_core").package.semantic_fingerprint.substr(0, 16) + ".wasm" &&
          first.chunks.at("app_a").url.starts_with("entry.") &&
          first.chunks.at("editor").url.starts_with("chunk_editor."),
          "WASM plan pins both L0 URLs and names entry and route chunks");
    const auto& editor = first.chunks.at("editor");
    std::vector<std::string> closure;
    for (const auto* name : {"keel_rt_core", "std_core", "std.json", "domain_order", "ui_kit"})
        closure.push_back(first.chunks.at(name).logical_id);
    check(editor.layer == WasmLayer::L2 && editor.preload == closure &&
          first.importmap_json().find(editor.logical_id) != std::string::npos,
          "lazy route import map pre-expands a dependency-first transitive closure");
    check(first.chunks.at("app_a").preload.size() == 3 &&
          first.chunks.at("app_a").preload.back() == first.chunks.at("std.json").logical_id,
          "entry chunk leaves lazy routes out of its eager closure");
    check(first.order.front() == "keel_rt_core" && first.order[1] == "std_core", "L0 builds first");

    auto escaped = first;
    auto& escaped_entry = escaped.chunks.at(escaped.entry);
    escaped_entry.logical_id = "keel:\"\\";
    escaped_entry.url = "path\nfile";
    escaped_entry.preload = {"keel:\t\x01"};
    const auto json = escaped.importmap_json();
    check(json.starts_with(R"({"entry":"keel:\"\\","imports":{"keel:\"\\":"path\u000afile")") &&
          json.find(R"("keel:\"\\":["keel:\u0009\u0001"])") != std::string::npos,
          "WASM import map escapes entry, keys, URLs and preload IDs");


    ActionCache writer(shared_cache.path, project_a.path);
    ActionCache reader(shared_cache.path, project_b.path);
    int compiles = 0;
    const auto compile = [&](const WasmChunk& chunk, std::string& wasm, std::string&) {
        ++compiles;
        wasm.assign("\0asm\1\0\0\0", 8);
        // A valid empty module carrying a key-valued custom section.
        wasm.append("\0\x42\1k", 4);
        wasm += chunk.key;
        return true;
    };
    std::string error;
    for (const auto* name : {"std.json", "ui_kit", "keel_rt_core", "std_core"}) {
        const auto& a = first.chunks.at(name);
        const auto& b = second.chunks.at(name);
        check(a.key == b.key && a.url == b.url, "shared chunk key and URL are cross-project stable");
        std::string digest_a, digest_b, bytes;
        check(writer.run_wasm_chunk(a, compile, digest_a, error), error);
        check(reader.run_wasm_chunk(b, {}, digest_b, error), error);
        check(digest_a == digest_b && reader.read_blob(digest_b, bytes) && blake3_hex(bytes) == digest_a &&
              fs::is_regular_file(GlobalCacheLayout(shared_cache.path).action_path(a.key)),
              "second project reads byte-identical WASM from the global CAS without a compiler");
    }
    check(compiles == 4 && reader.metrics().hits == 4, "second project skips all four stable chunks");

    const auto edited = WasmChunkPlanner::plan("app_a", abi, 3, packages(project_a.path, "app_a", true));
    for (const auto& [name, before] : first.chunks) {
        const auto& after = edited.chunks.at(name);
        check(before.logical_id == after.logical_id, "private implementation preserves semantic identity");
        check((before.key != after.key) == (name == "std.json") &&
              (before.url != after.url) == (name == "std.json"), "private edit only invalidates std.json");
    }
    std::string digest;
    check(writer.run_wasm_chunk(edited.chunks.at("std.json"), compile, digest, error), error);
    check(writer.run_wasm_chunk(edited.chunks.at("ui_kit"), {}, digest, error), error);
    check(compiles == 5, "private edit recompiles only the changed shared chunk");

    const auto string_home = WasmChunkPlanner::assign_mono_home(first, "std_core",
        {{"std_core", WasmTypeVisibility::Standard}}, "editor");
    const auto order_home = WasmChunkPlanner::assign_mono_home(first, "std_core",
        {{"domain_order", WasmTypeVisibility::Public}}, "editor");
    const auto private_home = WasmChunkPlanner::assign_mono_home(first, "std_core",
        {{"editor", WasmTypeVisibility::Private}}, "editor");
    check(string_home.package == "std_core" && string_home.linkage_from("std_core") == WasmMonoLinkage::Export &&
          string_home.linkage_from("editor") == WasmMonoLinkage::Extern, "Vec[String] shares the std_core home");
    check(order_home.package == "domain_order" && order_home.linkage_from("editor") == WasmMonoLinkage::Extern,
          "Vec[Order] is exported by the public type owner");
    check(private_home.package == "editor" && private_home.linkage_from("editor") == WasmMonoLinkage::Internal,
          "Vec[PrivateRow] stays internal to its leaf");
    const auto topmost = WasmChunkPlanner::assign_mono_home(first, "std_core",
        {{"domain_order", WasmTypeVisibility::Public}, {"ui_kit", WasmTypeVisibility::Public}}, "editor");
    check(topmost.package == "ui_kit", "topmost public owner can see both type arguments");
}

void test_wasm_static_manifest() {
    const auto abi = blake3_hex("wasm32 test runtime ABI");
    const auto package = [&](std::string name) {
        const auto fingerprint = blake3_hex(name);
        return WasmPackage{name, fingerprint, {{"source", name}}, {}, {}};
    };
    auto app = package("app");
    app.eager_imports = {"std.json", "keel_rt_gc"};
    const std::vector packages{package("keel_rt_core"), package("keel_rt_gc"),
        package("std_core"), package("std.json"), app};
    auto plan = WasmChunkPlanner::plan("app", abi, 0, packages);
    const auto release = WasmChunkPlanner::plan("app", abi, 3, packages);
    check(plan.chunks.at("keel_rt_gc").layer == WasmLayer::L0 &&
          plan.chunks.at("std_core").layer == WasmLayer::L0Std &&
          plan.chunks.at("std.json").layer == WasmLayer::L0Std, "runtime and standard packages have distinct layers");

    WasmStaticManifest manifest{"wasm32-unknown-unknown", abi, "https://static.example/keel", {}};
    const std::string hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    const auto sri = WasmStaticManifest::sri(hash);
    check(sri == "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=", "standard SHA-256 SRI encoding");
    for (const auto& [name, chunk] : plan.chunks) {
        check((chunk.key == release.chunks.at(name).key) == chunk.is_base(),
              "base keys ignore application optimization");
        if (chunk.is_base()) manifest.packages.emplace(name, WasmStaticPackage{
            chunk.logical_id, chunk.package.semantic_fingerprint, chunk.key, chunk.url, hash, sri, chunk.preload});
    }
    const auto text = manifest.json();
    const auto round_trip = WasmStaticManifest::parse(text);
    check(round_trip.json() == text, "WASM static manifest canonical round trip");
    auto mismatched = manifest;
    mismatched.abi_fingerprint = blake3_hex("different ABI");
    bool rejected = false;
    try {
        plan.apply_static_manifest(mismatched, manifest.target);
    } catch (const std::invalid_argument&) {
        rejected = true;
    }
    check(rejected, "mismatched ABI is rejected before changing the plan");

    const auto original_json = plan.importmap_json();
    check(original_json.find("\"integrity\"") == std::string::npos, "import map omits empty integrity");
    const auto reject_mismatch = [&] {
        try {
            plan.apply_static_manifest(mismatched, manifest.target);
        } catch (const std::invalid_argument& error) {
            check(std::string_view(error.what()) == "WASM static manifest mismatch for `std.json`",
                  "mismatched package diagnostic identifies the package");
            check(plan.importmap_json() == original_json, "mismatched package leaves the plan unchanged");
            return;
        }
        check(false, "mismatched package is rejected");
    };
    for (const auto field : {&WasmStaticPackage::key, &WasmStaticPackage::logical_id,
                             &WasmStaticPackage::semantic_fingerprint}) {
        mismatched = manifest;
        mismatched.packages.at("std.json").*field = blake3_hex("different package");
        reject_mismatch();
    }
    mismatched = manifest;
    mismatched.packages.at("std.json").preload.clear();
    reject_mismatch();

    auto absolute_url = manifest;
    for (const auto url : {"https://elsewhere.example/std_json.wasm", " //elsewhere.example/std_json.wasm"}) {
        absolute_url.packages.at("std.json").url = url;
        rejected = false;
        try {
            (void)WasmStaticManifest::parse(absolute_url.json());
        } catch (const std::invalid_argument&) {
            rejected = true;
        }
        check(rejected, "absolute package URL is rejected");
    }

    auto selective = round_trip;
    selective.packages.erase("std.json");
    auto selective_plan = plan;
    selective_plan.apply_static_manifest(selective, manifest.target);
    check(!selective_plan.chunks.at("std.json").external && selective_plan.chunks.at("std_core").external,
          "selective manifests leave omitted chunks local");

    plan.apply_static_manifest(round_trip, manifest.target, "https://mirror.example/base/");
    for (const auto& [name, chunk] : plan.chunks) {
        check(chunk.external == chunk.is_base(), "only matching base chunks become external");
        if (chunk.external) {
            check(chunk.url == "https://mirror.example/base/" + manifest.packages.at(name).url &&
                  chunk.integrity == sri, "external pack URL and integrity");
        }
    }
    const auto json = plan.importmap_json();
    check(json.find("\"integrity\":{") != std::string::npos &&
          json.find("\"" + plan.chunks.at("std.json").logical_id + "\":\"" + sri + "\"") != std::string::npos,
          "import map binds the SRI value to the logical ID");

    TempDir output;
    for (const auto& name : plan.materialized_order()) {
        const auto& chunk = plan.chunks.at(name);
        check(!chunk.external && name == "app", "external chunks never reach the compiler and file emitter");
        write_file(output.path / chunk.url, "app bytes");
    }
    check(std::distance(fs::directory_iterator(output.path), fs::directory_iterator{}) == 1,
          "only the application gets a materialized artifact");
}

}  // namespace

int main(int argc, char** argv) {
    try {
        if (argc == 2 && std::string_view(argv[1]) == "--native-runtime-search") {
            test_native_runtime_search();
            return 0;
        }
#ifndef _WIN32
        if (argc == 8 && std::string_view(argv[1]) == "--relocated-crypto") {
            test_relocated_crypto(argv + 2);
            return 0;
        }
#endif
        check(argc == 1, "unexpected build system test arguments");
        test_manifests();
        test_options();
        test_phase0_option_values();
        test_resolution();
        test_registry_and_lockfile();
        test_fetch_path_dependencies();
        test_fetch_git_dependencies();
        test_fetch_global_package_cache();
        test_tidy_transitive_lock_hygiene();
        test_tidy_x_dependency();
        test_build_graph();
        test_action_cache();
        test_global_cache_layout_and_sealing();
        test_cache_root_resolution();
        test_stat_only_hit_and_integrity_audit();
        test_workspace_hash_index();
        test_cross_project_virtualized_cache();
        test_singleflight_lock();
        test_cache_cli();
        test_keelc_tidy();
        test_bmeta_binary_codec();
        test_specialization_cache();
        test_wasm_chunks();
        test_wasm_static_manifest();
        test_struct_layout_early_cutoff();
        test_per_symbol_early_cutoff();
        test_legacy_json_early_cutoff();
        std::cout << "Build system tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << "FAIL: " << error.what() << '\n';
        return 1;
    }
}
