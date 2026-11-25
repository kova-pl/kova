#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/resolver.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string_view>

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
    keel::SourceFile file("build_cfg.keel", module);
    keel::DiagEngine diag;
    auto tokens = keel::Lexer(file, diag).tokenize();
    keel::AstContext ast;
    (void)keel::Parser(file, tokens, ast, diag).parse_file();
    check(!diag.has_errors(), "generated build_cfg parses as Keel");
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

}  // namespace

int main() {
    try {
        test_manifests();
        test_options();
        test_resolution();
        std::cout << "Build system tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << "FAIL: " << error.what() << '\n';
        return 1;
    }
}
