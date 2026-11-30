#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/tidy.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

namespace fs = std::filesystem;
using namespace keel::build;

void check(bool cond, std::string_view msg) {
    if (!cond) {
        throw std::runtime_error("ASSERTION FAILED: " + std::string(msg));
    }
}

class TempDir {
public:
    TempDir() {
        do {
            path = fs::temp_directory_path() /
                   ("kova-ws-test-" + std::to_string(std::random_device{}()));
        } while (!fs::create_directory(path));
    }
    ~TempDir() {
        std::error_code ec;
        fs::remove_all(path, ec);
    }
    fs::path path;
};

void write_file(const fs::path& path, std::string_view contents) {
    fs::create_directories(path.parent_path());
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    out.write(contents.data(), static_cast<std::streamsize>(contents.size()));
    out.close();
    check(static_cast<bool>(out), "write_file: " + path.string());
}

std::string read_file(const fs::path& path) {
    std::ifstream in(path, std::ios::binary);
    check(static_cast<bool>(in), "read_file: " + path.string());
    std::ostringstream ss;
    ss << in.rdbuf();
    return ss.str();
}

std::string pad2(int idx) {
    std::ostringstream ss;
    ss << std::setw(2) << std::setfill('0') << idx;
    return ss.str();
}

// 1. Single-file `mod.kova` static extraction + strict non-literal rejection
void test_mod_kova_static_parser_and_literal_purity() {
    const uint64_t gw_fp = generate_fingerprint("order_gateway");
    std::string gw_hex = format_fingerprint_hex(gw_fp);
    gw_hex.insert(6, "_");

    const std::string single_src =
        "// Single-file mod.kova with static Mod + programmable build()\n"
        "pub const mod_info = Mod {\n"
        "    name: \"order_gateway\",\n"
        "    fingerprint: " + gw_hex + ",\n"
        "    version: \"0.2.0\",\n"
        "    kova: \"0.3.0\",\n"
        "    capabilities: [.net, .fs],\n"
        "    deps: .{\n"
        "        http_core: .workspace,\n"
        "        tracer: .{ workspace: true, lazy: true, options: .{ trace: true, level: .info } },\n"
        "        pg_wire: .{ version: \"2.0.4\", options: .{ tls: true, pool_size: 16 } },\n"
        "    },\n"
        "}\n\n"
        "pub fn build(mut b: Build) -> void {\n"
        "    let target = b.standard_target()\n"
        "    let optimize = b.standard_optimize()\n"
        "    let exe = b.add_exe(name: \"order_gateway\", root: b.path(\"src/main.kova\"), target: target, optimize: optimize)\n"
        "    b.install_artifact(exe)\n"
        "}\n";

    ModKovaDocument doc;
    std::string err;
    check(parse_mod_kova(single_src, doc, err), err);
    check(doc.mod_info.has_value() && !doc.workspace.has_value(), "single package mod_info parsed");
    check(doc.has_build_fn && doc.build_fn_source.find("pub fn build") != std::string::npos,
          "optional pub fn build extracted cleanly");
    check(doc.mod_info->name == "order_gateway" && doc.mod_info->fingerprint == gw_fp &&
          doc.mod_info->has_explicit_version && doc.mod_info->version == "0.2.0",
          "mod_info identity fields");
    check(doc.mod_info->deps.at("http_core").workspace &&
          doc.mod_info->deps.at("tracer").workspace &&
          doc.mod_info->deps.at("tracer").lazy &&
          std::get<bool>(doc.mod_info->deps.at("tracer").options.at("trace")),
          ".workspace shorthand and table inheritance parsed");

    // Verify extracted `build_fn_source` evaluates cleanly in BuildEvalDomain.
    StepDag eval_dag;
    BuildOptions eval_opts;
    BuildEvalResult eval_res;
    BuildEvalDomain domain{.target_triple = "x86_64-unknown-linux-gnu", .host_triple = "x86_64-unknown-linux-gnu", .flags = {}};
    check(domain.evaluate(doc.build_fn_source, *doc.mod_info, eval_dag, eval_opts, eval_res, err), err);
    check(!eval_dag.steps().empty(), "extracted build() script populates StepDag");

    // Hybrid Workspace + Root Mod in a single `mod.kova`
    const std::string hybrid_src = R"(
pub const workspace = Workspace {
    kova: "0.3.0",
    members: ["crates/*", "services/*"],
    default_members: ["services/*"],
    exclude: ["examples/experimental-*"],
    deps: .{
        http_core: .{ version: "1.3.0", options: .{ keep_alive: true } },
        zstd_sys: .{ path: "crates/zstd_sys" },
    },
    overrides: .{},
    registries: .{ corp: "sparse+https://pkg.kova.example/index/" },
    only_host_build_deps: ["zstd_sys"],
}

pub const mod_info = Mod {
    name: "monorepo_root",
    version: "0.1.0",
    deps: .{
        http_core: .workspace,
    },
}
)";
    ModKovaDocument hybrid_doc;
    check(parse_mod_kova(hybrid_src, hybrid_doc, err), err);
    check(hybrid_doc.workspace.has_value() && hybrid_doc.mod_info.has_value(), "hybrid workspace + mod_info");
    check(!hybrid_doc.has_build_fn, "zero-boilerplate package omits build()");
    check(hybrid_doc.workspace->members.size() == 2 &&
          hybrid_doc.workspace->default_members.size() == 1 &&
          hybrid_doc.workspace->exclude == std::vector<std::string>{"examples/experimental-*"} &&
          hybrid_doc.workspace->only_host_build_deps == std::vector<std::string>{"zstd_sys"},
          "workspace metadata extracted");
    check(is_workspace_path_excluded(*hybrid_doc.workspace, "examples/experimental-v2") &&
          is_workspace_path_excluded(*hybrid_doc.workspace, "examples/experimental-v2/nested") &&
          !is_workspace_path_excluded(*hybrid_doc.workspace, "examples/stable"),
          "exclude glob pattern matching");

    // Round-trip `render_mod_kova` -> `parse_mod_kova`
    const std::string rendered = render_mod_kova(*hybrid_doc.mod_info, &*hybrid_doc.workspace);
    ModKovaDocument round_trip;
    check(parse_mod_kova(rendered, round_trip, err), "round-trip parse_mod_kova: " + err);
    check(round_trip.workspace.has_value() && round_trip.mod_info.has_value() &&
          round_trip.mod_info->deps.at("http_core").workspace,
          "round-trip preserves .workspace inheritance");

    // Strict rejection of non-literal expressions and invalid constructs
    const std::vector<std::string> invalid_cases = {
        // Function call inside mod_info
        R"(pub const mod_info = Mod { name: "svc", version: env_version() })",
        // String concatenation inside mod_info
        R"(pub const mod_info = Mod { name: "svc", version: "0.1" + ".0" })",
        // Arithmetic expression in integer option
        R"(pub const mod_info = Mod { name: "svc", deps: .{ a: .{ version: "1.0.0", options: .{ n: 2 + 2 } } } })",
        // Template interpolation inside mod_info
        "pub const mod_info = Mod { name: f\"svc_{x}\", version: \"0.1.0\" }",
        // Non-literal call in workspace.members
        R"(pub const workspace = Workspace { members: discover_crates() })",
        // Variable reference in workspace.deps
        R"(pub const workspace = Workspace { members: ["a/*"], deps: .{ x: .{ version: COMMON_VER } } })",
        // Arbitrary top-level runtime constant or let binding
        R"(pub const secret = 42; pub const mod_info = Mod { name: "svc" })",
        R"(let x = 1; pub const mod_info = Mod { name: "svc" })",
        // Non-pub build function
        R"(pub const mod_info = Mod { name: "svc" } fn build(mut b: Build) -> void {})",
        // Workspace inheritance overriding version/source
        R"(pub const mod_info = Mod { name: "svc", deps: .{ http: .{ workspace: true, version: "2.0.0" } } })",
        // Self-inheritance inside root workspace.deps
        R"(pub const workspace = Workspace { members: ["a/*"], deps: .{ http: .workspace } })",
        // Empty mod.kova with neither mod_info nor workspace
        R"(pub fn build(mut b: Build) -> void {})",
    };
    for (const auto& bad : invalid_cases) {
        ModKovaDocument rejected;
        std::string bad_err;
        check(!parse_mod_kova(bad, rejected, bad_err) && bad_err.starts_with("mod.kova:"),
              "expected parse_mod_kova to reject: " + bad);
    }
}

// 2. `.workspace` dependency inheritance + `publish --dry-run` rewriting & unpublishable guard
void test_workspace_inheritance_and_publish_dry_run() {
    TempDir tmp;
    const fs::path ws = tmp.path / "mono";
    const uint64_t zstd_fp = generate_fingerprint("zstd_sys");
    const uint64_t proto_fp = generate_fingerprint("order_proto");

    write_file(ws / "mod.kova", R"(
pub const workspace = Workspace {
    members: ["crates/*", "services/*"],
    deps: .{
        http_core: .{ version: "1.3.0", options: .{ keep_alive: true, workers: 4 } },
        zstd_sys: .{ path: "crates/zstd_sys", options: .{ simd: true } },
    },
}
)");

    write_file(ws / "crates/zstd_sys/mod.kova",
        "pub const mod_info = Mod {\n"
        "    name: \"zstd_sys\",\n"
        "    version: \"0.4.2\",\n"
        "    fingerprint: " + format_fingerprint_hex(zstd_fp) + ",\n"
        "    paths: [\"src\", \"mod.kova\"],\n"
        "}\n");
    write_file(ws / "crates/zstd_sys/src/lib.kova", "package zstd_sys\npub fn level() -> i64 { 3 }\n");

    write_file(ws / "crates/order_proto/mod.kova",
        "pub const mod_info = Mod {\n"
        "    name: \"order_proto\",\n"
        "    version: \"0.5.1\",\n"
        "    fingerprint: " + format_fingerprint_hex(proto_fp) + ",\n"
        "    paths: [\"src\", \"mod.kova\"],\n"
        "}\n");
    write_file(ws / "crates/order_proto/src/lib.kova", "package order_proto\npub struct Order {}\n");

    // Sibling member bumps compatible `http_core` requirement to 1.3.4 across the workspace!
    write_file(ws / "services/admin_api/mod.kova", R"(
pub const mod_info = Mod {
    name: "admin_api",
    version: "0.1.0",
    deps: .{
        http_core: .{ version: "1.3.4" },
    },
}
)");
    write_file(ws / "services/admin_api/src/lib.kova", "package admin_api\n");

    write_file(ws / "services/order_gateway/mod.kova", R"(
pub const mod_info = Mod {
    name: "order_gateway",
    version: "0.2.0",
    paths: ["src", "mod.kova"],
    deps: .{
        http_core: .{ workspace: true, options: .{ trace: true, workers: 8 } },
        zstd_sys: .workspace,
        proto: .{ package: "order_proto", path: "../../crates/order_proto" },
    },
}
)");
    write_file(ws / "services/order_gateway/src/main.kova",
               "package order_gateway\npub fn main() -> i64 { 0 }\n");

    std::string err;
    check(fetch_dependencies(ws, {}, err), err);
    check(fs::is_regular_file(ws / "kova.lock"), "root kova.lock created");

    PublishPlan plan;
    check(publish_kova_package(ws, {.package_spec = "order_gateway", .dry_run = true}, plan, err), err);
    check(plan.package_name == "order_gateway" && !plan.tree_hash.empty(), "publish plan metadata");

    const auto& deps = plan.rewritten_manifest.deps;
    // 1) `.workspace` registry dep rewritten to workspace-resolved `1.3.4` + merged options
    const auto& http = deps.at("http_core");
    check(!http.workspace && http.path.empty() && http.version == "1.3.4",
          "http_core rewritten to workspace MinVer 1.3.4");
    check(std::get<bool>(http.options.at("keep_alive")) &&
          std::get<bool>(http.options.at("trace")) &&
          std::get<int64_t>(http.options.at("workers")) == 8,
          "http_core merges workspace default options with member overrides");

    // 2) `.workspace` local path dep (`zstd_sys`) rewritten to registry version + fingerprint
    const auto& zstd = deps.at("zstd_sys");
    check(!zstd.workspace && zstd.path.empty() && zstd.version == "0.4.2" && zstd.fingerprint == zstd_fp,
          "workspace path dep zstd_sys rewritten to version + fingerprint");

    // 3) Direct intra-workspace path dep (`../../crates/order_proto`) rewritten to version + fingerprint
    const auto& proto = deps.at("proto");
    check(!proto.workspace && proto.path.empty() && proto.package == "order_proto" &&
          proto.version == "0.5.1" && proto.fingerprint == proto_fp,
          "direct path dep order_proto rewritten to version + fingerprint");

    // 4) Rendered archive `mod.kova` parses standalone outside any workspace
    ModKovaDocument standalone;
    check(parse_mod_kova(plan.rendered_mod_kova, standalone, err) && standalone.mod_info.has_value(), err);
    check(plan.rendered_mod_kova.find(".workspace") == std::string::npos &&
          plan.rendered_mod_kova.find("path:") == std::string::npos,
          "archive mod.kova has zero .workspace or local path remnants");

    // 5) Negative gate: local path dependency without publishable version MUST block `publish --dry-run`
    write_file(ws / "crates/internal_draft/mod.kova", R"(
pub const mod_info = Mod {
    name: "internal_draft",
    publish: false,
}
)");
    write_file(ws / "crates/internal_draft/src/lib.kova", "package internal_draft\n");
    write_file(ws / "services/leaky_svc/mod.kova", R"(
pub const mod_info = Mod {
    name: "leaky_svc",
    version: "0.1.0",
    deps: .{
        internal_draft: .{ path: "../../crates/internal_draft" },
    },
}
)");
    write_file(ws / "services/leaky_svc/src/lib.kova", "package leaky_svc\n");

    PublishPlan blocked_plan;
    check(!publish_kova_package(ws, {.package_spec = "leaky_svc", .dry_run = true}, blocked_plan, err) &&
          err.find("internal_draft") != std::string::npos,
          "publish --dry-run blocks unpublishable local dependency");
}

// 3. Upward root discovery, `exclude` isolation, Cargo-aligned scoping, and single root lockfile/cache
void test_workspace_discovery_scoping_and_single_lockfile() {
    TempDir tmp;
    const fs::path ws = tmp.path / "repo";
    const fs::path global_cas = tmp.path / "global-cas";

    write_file(ws / "mod.kova", R"(
pub const workspace = Workspace {
    members: ["crates/*", "services/*", "examples/*"],
    default_members: ["services/*"],
    exclude: ["examples/experimental-*"],
    deps: .{
        metrics_sdk: .{ version: "1.2.0" },
    },
    only_host_build_deps: ["codegen_sys"],
}
)");

    write_file(ws / "crates/core_types/mod.kova", R"(
pub const mod_info = Mod {
    name: "core_types",
    version: "0.1.0",
    deps: .{ metrics_sdk: .workspace },
}
)");
    write_file(ws / "crates/core_types/src/lib.kova", "package core_types\npub fn id() -> i64 { 1 }\n");

    write_file(ws / "crates/unused_cli/mod.kova", R"(
pub const mod_info = Mod {
    name: "unused_cli",
    version: "0.1.0",
}
)");
    write_file(ws / "crates/unused_cli/src/main.kova", "package unused_cli\npub fn main() -> i64 { 0 }\n");

    write_file(ws / "services/gateway/mod.kova", R"(
pub const mod_info = Mod {
    name: "gateway",
    version: "0.2.0",
    deps: .{
        core_types: .{ path: "../../crates/core_types" },
        metrics_sdk: .workspace,
    },
}
)");
    write_file(ws / "services/gateway/src/main.kova",
               "package gateway\nimport core_types\npub fn main() -> i64 { core_types.id() }\n");
    write_file(ws / "services/gateway/tests/gw_test.kova",
               "test \"gw\" { assert_eq(1, 1) }\n");

    write_file(ws / "examples/demo/mod.kova", R"(
pub const mod_info = Mod {
    name: "demo",
    version: "0.1.0",
}
)");
    write_file(ws / "examples/demo/src/main.kova", "package demo\npub fn main() -> i64 { 0 }\n");

    // Excluded experimental package inside `examples/experimental-alpha`
    write_file(ws / "examples/experimental-alpha/mod.kova", R"(
pub const mod_info = Mod {
    name: "experimental_alpha",
    version: "0.0.1",
}
)");
    write_file(ws / "examples/experimental-alpha/src/main.kova",
               "package experimental_alpha\npub fn main() -> i64 { 0 }\n");

    std::string err;

    // A) Run `fetch` from deep inside `services/gateway/src`: must write ONLY `<ws>/kova.lock`!
    WorkspaceRunResult fetch_res;
    check(run_kova_workspace_command(
              ws / "services/gateway/src",
              WorkspaceRunOptions{WorkspaceCommand::Fetch, {}, "x86_64-unknown-linux-gnu", {}, global_cas, {}},
              fetch_res, err),
          err);
    check(fetch_res.workspace_root == fs::weakly_canonical(ws) &&
          fs::is_regular_file(ws / "kova.lock") &&
          !fs::exists(ws / "services/gateway/kova.lock") &&
          !fs::exists(ws / "crates/core_types/kova.lock"),
          "fetch from member subdir writes only root kova.lock");
    const std::string lock_from_subdir = read_file(ws / "kova.lock");

    // Running `fetch` from workspace root produces byte-identical `kova.lock`.
    check(fetch_dependencies(ws, {}, err), err);
    check(read_file(ws / "kova.lock") == lock_from_subdir,
          "kova.lock is byte-identical from root and member subdir");

    // B) Default build at virtual workspace root uses `default_members` (`services/*` -> `gateway` + dep `core_types`, NOT `unused_cli` or `demo`)!
    WorkspaceRunResult root_build;
    check(run_kova_workspace_command(
              ws,
              WorkspaceRunOptions{WorkspaceCommand::Build, {}, "x86_64-unknown-linux-gnu", {}, global_cas, {}},
              root_build, err),
          err);
    check(root_build.selected_packages == std::vector<std::string>{"gateway"},
          "virtual root honors default_members");
    check(root_build.executed_packages == std::vector<std::string>({"core_types", "gateway"}),
          "DAG pruning schedules core_types before gateway and skips unused_cli/demo");
    check(fs::is_regular_file(ws / ".kova-cache/graph.bin") &&
          !fs::exists(ws / "services/gateway/.kova-cache") &&
          !fs::exists(ws / "crates/core_types/.kova-cache"),
          "single root .kova-cache shared across workspace");

    // C) Running `check` inside `crates/unused_cli` defaults to current member (`unused_cli` only)
    WorkspaceRunResult member_check;
    check(run_kova_workspace_command(
              ws / "crates/unused_cli",
              WorkspaceRunOptions{WorkspaceCommand::Check, {}, "x86_64-unknown-linux-gnu", {}, global_cas, {}},
              member_check, err),
          err);
    check(member_check.selected_packages == std::vector<std::string>{"unused_cli"} &&
          member_check.executed_packages == std::vector<std::string>{"unused_cli"} &&
          member_check.graph_stats.cache_hit,
          "member subdir check scopes to current member and hits root graph.bin");

    // D) Running `test -p *gateway*` from `crates/core_types`
    WorkspaceRunResult pkg_test;
    check(run_kova_workspace_command(
              ws / "crates/core_types",
              WorkspaceRunOptions{WorkspaceCommand::Test, WorkspaceScopeOptions{false, {"*gateway*"}}, "x86_64-unknown-linux-gnu", {}, global_cas, {}},
              pkg_test, err),
          err);
    check(pkg_test.selected_packages == std::vector<std::string>{"gateway"} &&
          pkg_test.executed_packages == std::vector<std::string>({"core_types", "gateway"}),
          "-p wildcard selects gateway from sibling member directory");

    // E) Running `build --workspace` builds all 4 non-excluded members (and NEVER `experimental_alpha`)
    WorkspaceRunResult all_ws;
    check(run_kova_workspace_command(
              ws / "services/gateway",
              WorkspaceRunOptions{WorkspaceCommand::Build, WorkspaceScopeOptions{true, {}}, "x86_64-unknown-linux-gnu", {}, global_cas, {}},
              all_ws, err),
          err);
    check(all_ws.selected_packages.size() == 4 &&
          std::ranges::find(all_ws.selected_packages, "experimental_alpha") == all_ws.selected_packages.end(),
          "--workspace includes all 4 members and excludes experimental-alpha");

    // F) Running inside excluded `examples/experimental-alpha` treats it as an independent workspace!
    KovaWorkspaceLayout excluded_layout;
    check(discover_kova_workspace(ws / "examples/experimental-alpha", excluded_layout, err), err);
    check(!excluded_layout.in_workspace && excluded_layout.excluded_from_parent_workspace &&
          excluded_layout.lockfile_path == fs::weakly_canonical(ws / "examples/experimental-alpha") / "kova.lock",
          "excluded directory is isolated as an independent external workspace");

    // G) Verify `only_host_build_deps` blocks unauthorized `add_system_cmd` in non-allowlisted member
    write_file(ws / "crates/rogue_gen/mod.kova", R"(
pub const mod_info = Mod {
    name: "rogue_gen",
    version: "0.1.0",
    capabilities: [.proc],
}

pub fn build(mut b: Build) -> void {
    let cmd = b.add_system_cmd(["echo", "hi"])
    b.step("install", "run").depend_on(cmd)
}
)");
    write_file(ws / "crates/rogue_gen/src/lib.kova", "package rogue_gen\n");
    WorkspaceGraphSnapshot blocked_snap;
    GraphSnapshotStats blocked_stats;
    check(!load_or_build_workspace_graph(ws, "x86_64-unknown-linux-gnu", {}, blocked_snap, blocked_stats, err) &&
          err.find("only_host_build_deps") != std::string::npos,
          "only_host_build_deps blocks unauthorized host system command");
}

// 4. 50-Member Synthetic Monorepo Benchmark (B10-aligned):
//    - Unmodified `mod.kova` warm `graph.bin` `mmap` load < 1ms (`< 1000 us`)
//    - Second Git Worktree first cold build achieves 100% Global CAS hit rate (50 hits, 0 misses)
void test_50_member_monorepo_graph_bin_under_1ms_and_worktree_cas() {
    TempDir tmp;
    const fs::path wt1 = tmp.path / "worktree-alpha";
    const fs::path wt2 = tmp.path / "worktree-beta";
    const fs::path global_cas = tmp.path / "shared-global-cas";

    write_file(wt1 / "mod.kova", R"(
pub const workspace = Workspace {
    kova: "0.3.0",
    members: ["packages/*"],
    deps: .{
        std_wire: .{ version: "1.4.0", options: .{ zero_copy: true } },
    },
}
)");

    // Build 50 layered/diamond packages (`pkg00` .. `pkg49`), with custom `pub fn build` + `-D` options on every 5th package.
    for (int i = 0; i < 50; ++i) {
        const std::string name = "pkg" + pad2(i);
        const fs::path pdir = wt1 / "packages" / name;
        std::ostringstream mod;
        mod << "pub const mod_info = Mod {\n"
            << "    name: \"" << name << "\",\n"
            << "    version: \"0.1.0\",\n"
            << "    deps: .{\n"
            << "        std_wire: .workspace,\n";
        if (i >= 1) {
            const std::string d1 = "pkg" + pad2(i - 1);
            mod << "        " << d1 << ": .{ path: \"../" << d1 << "\" },\n";
        }
        if (i >= 4) {
            const std::string d2 = "pkg" + pad2(i / 2);
            if (d2 != "pkg" + pad2(i - 1)) {
                mod << "        " << d2 << ": .{ path: \"../" << d2 << "\" },\n";
            }
        }
        mod << "    },\n"
            << "}\n";

        if (i % 5 == 0) {
            mod << "\npub fn build(mut b: Build) -> void {\n"
                << "    let fast = b.option[bool](\"fast_math\", \"Enable fast math\", true)\n"
                << "    let lib = b.add_lib(name: \"" << name << "\", root: b.path(\"src/lib.kova\"))\n"
                << "    if fast {\n"
                << "        b.install_artifact(lib)\n"
                << "    } else {\n"
                << "        b.install_artifact(lib)\n"
                << "    }\n"
                << "}\n";
        }
        write_file(pdir / "mod.kova", mod.str());

        std::ostringstream src;
        src << "package " << name << "\n";
        if (i >= 1) src << "import pkg" << pad2(i - 1) << "\n";
        src << "pub fn compute() -> i64 { return " << (i * 7 + 3) << " }\n";
        write_file(pdir / "src/lib.kova", src.str());
    }

    const std::map<std::string, std::string> flags{{"fast_math", "true"}};
    std::string err;

    // 1) Cold build in Worktree 1: evaluates all 10 custom `build()` scripts + 40 default DAGs, writes `graph.bin`, populates CAS
    WorkspaceRunResult cold_wt1;
    check(run_kova_workspace_command(
              wt1,
              WorkspaceRunOptions{WorkspaceCommand::Build, WorkspaceScopeOptions{true, {}}, "x86_64-unknown-linux-gnu", flags, global_cas, {}},
              cold_wt1, err),
          err);
    check(!cold_wt1.graph_stats.cache_hit &&
          cold_wt1.graph_stats.evaluated_build_scripts == 10 &&
          cold_wt1.graph_stats.total_members == 50,
          "cold build evaluates 10 build() scripts across 50 members");
    check(cold_wt1.cache_metrics.misses == 50 && cold_wt1.cache_metrics.hits == 0,
          "cold build populates 50 CAS entries");

    // 2) Copy pristine 50-member source tree (before leaf edit) to independent Git Worktree 2 (`wt2`)!
    fs::create_directories(wt2);
    fs::copy_file(wt1 / "mod.kova", wt2 / "mod.kova");
    fs::copy_file(wt1 / "kova.lock", wt2 / "kova.lock");
    fs::copy(wt1 / "packages", wt2 / "packages", fs::copy_options::recursive);

    WorkspaceRunResult cold_wt2;
    check(run_kova_workspace_command(
              wt2,
              WorkspaceRunOptions{WorkspaceCommand::Build, WorkspaceScopeOptions{true, {}}, "x86_64-unknown-linux-gnu", flags, global_cas, {}},
              cold_wt2, err),
          err);
    check(cold_wt2.cache_metrics.hits == 50 && cold_wt2.cache_metrics.misses == 0,
          "Worktree 2 first build achieves 100% Global CAS hit rate (50/50 hits, 0 misses)");

    // 3) Daily 99% scenario in Worktree 1: edit `packages/pkg49/src/lib.kova` WITHOUT changing any `mod.kova`!
    write_file(wt1 / "packages/pkg49/src/lib.kova",
               "package pkg49\nimport pkg48\npub fn compute() -> i64 { return 9999 }\n");

    // Warm page cache once + measure median of 3 `mmap` graph.bin loads on the 50-member workspace
    std::vector<uint64_t> samples_us;
    for (int round = 0; round < 3; ++round) {
        WorkspaceGraphSnapshot warm_snap;
        GraphSnapshotStats warm_stats;
        check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", flags,
                                            warm_snap, warm_stats, err),
              err);
        check(warm_stats.cache_hit && warm_stats.used_mmap &&
              warm_stats.evaluated_build_scripts == 0 &&
              warm_snap.member_targets.size() == 50,
              "warm graph.bin hit via mmap without waking build script evaluator");
        samples_us.push_back(warm_stats.elapsed_us);
    }
    std::ranges::sort(samples_us);
    const uint64_t median_us = samples_us[1];
    std::cout << "[KOV-18 50-pkg monorepo] graph.bin mmap hit median = " << median_us
              << " us (" << std::fixed << std::setprecision(3) << (median_us / 1000.0)
              << " ms), size = " << cold_wt1.graph_stats.snapshot_bytes << " bytes\n";
    check(median_us < 1000, "50-member graph.bin mmap cache hit must complete in < 1ms (< 1000 us)");

    // Run incremental build after leaf `pkg49/src/lib.kova` edit: 49 CAS hits + 1 leaf rebuild!
    WorkspaceRunResult leaf_edit_res;
    check(run_kova_workspace_command(
              wt1,
              WorkspaceRunOptions{WorkspaceCommand::Build, WorkspaceScopeOptions{true, {}}, "x86_64-unknown-linux-gnu", flags, global_cas, {}},
              leaf_edit_res, err),
          err);
    check(leaf_edit_res.graph_stats.cache_hit && leaf_edit_res.graph_stats.used_mmap &&
          leaf_edit_res.cache_metrics.hits == 49 && leaf_edit_res.cache_metrics.misses == 1,
          "leaf edit in 50-member monorepo hits graph.bin and reuses 49/50 CAS artifacts");

    // 4) Changing `-Dfast_math=false` invalidates `graph.bin` (`cache_hit == false`), then warms again
    const std::map<std::string, std::string> alt_flags{{"fast_math", "false"}};
    WorkspaceGraphSnapshot invalidated_snap;
    GraphSnapshotStats invalidated_stats;
    check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", alt_flags,
                                        invalidated_snap, invalidated_stats, err),
          err);
    check(!invalidated_stats.cache_hit && invalidated_stats.evaluated_build_scripts == 10,
          "-D flag change invalidates graph.bin");

    // 5) Touching `mod.kova` with identical content hits `graph.bin` via BLAKE3 fallback,
    //    whereas editing `mod.kova` or adding a new test file invalidates `graph.bin`!
    {
        WorkspaceGraphSnapshot rewarm_snap;
        GraphSnapshotStats rewarm_stats;
        check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", flags,
                                            rewarm_snap, rewarm_stats, err), err);

        const auto p05_mod = wt1 / "packages/pkg05/mod.kova";
        const std::string same_bytes = read_file(p05_mod);
        write_file(p05_mod, same_bytes);
        WorkspaceGraphSnapshot touched_snap;
        GraphSnapshotStats touched_stats;
        check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", flags,
                                            touched_snap, touched_stats, err), err);
        check(touched_stats.cache_hit && touched_stats.evaluated_build_scripts == 0,
              "mtime bump with identical mod.kova bytes still hits graph.bin via BLAKE3 fallback");

        write_file(wt1 / "packages/pkg10/tests/extra_test.kova",
                   "test \"extra\" { assert_eq(2, 2) }\n");
        WorkspaceGraphSnapshot dir_inv_snap;
        GraphSnapshotStats dir_inv_stats;
        check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", flags,
                                            dir_inv_snap, dir_inv_stats, err), err);
        check(!dir_inv_stats.cache_hit,
              "adding new test file in tests/ invalidates graph.bin directory snapshot");

        std::string bumped = same_bytes;
        const auto ver_pos = bumped.find("0.1.0");
        check(ver_pos != std::string::npos, "find version in pkg05/mod.kova");
        bumped.replace(ver_pos, 5, "0.1.1");
        write_file(p05_mod, bumped);
        WorkspaceGraphSnapshot mod_inv_snap;
        GraphSnapshotStats mod_inv_stats;
        check(load_or_build_workspace_graph(wt1, "x86_64-unknown-linux-gnu", flags,
                                            mod_inv_snap, mod_inv_stats, err), err);
        check(!mod_inv_stats.cache_hit,
              "modifying mod.kova content invalidates graph.bin");
    }
}

// 5. `tidy_project` on unified `mod.kova` workspace member (inserts `.workspace` & syncs root `kova.lock`)
void test_tidy_on_mod_kova_workspace_member() {
    TempDir tmp;
    const fs::path ws = tmp.path / "tidy-ws";
    write_file(ws / "mod.kova", R"(
pub const workspace = Workspace {
    members: ["crates/*", "services/*"],
    deps: .{
        http_core: .{ version: "1.3.0", url: "https://pkg.kova.dev/crates/http_core/1.3.0.tar.zst",
                      hash: "blake3-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" },
    },
}
)");
    write_file(ws / "crates/shared_util/mod.kova", R"(
pub const mod_info = Mod {
    name: "shared_util",
    version: "0.2.0",
}
)");
    write_file(ws / "crates/shared_util/src/lib.kova", "package shared_util\npub fn ping() -> i64 { 1 }\n");
    write_file(ws / "crates/dead_dep/mod.kova", R"(
pub const mod_info = Mod {
    name: "dead_dep",
    version: "0.1.0",
}
)");
    write_file(ws / "crates/dead_dep/src/lib.kova", "package dead_dep\n");

    write_file(ws / "services/api/mod.kova", R"(
pub const mod_info = Mod {
    name: "api",
    version: "0.1.0",
    deps: .{
        dead_dep: .{ path: "../../crates/dead_dep" },
    },
}

pub fn build(mut b: Build) -> void {
    let exe = b.add_exe(name: "api", root: b.path("src/main.kova"))
    b.install_artifact(exe)
}
)");
    write_file(ws / "services/api/src/main.kova",
               "package api\nimport http_core\nimport shared_util\npub fn main() -> i64 { 0 }\n");

    std::string err;
    const auto report = tidy_project(ws / "services/api", TidyOptions{false, false}, err);
    check(err.empty(), "tidy_project on mod.kova: " + err);
    check(report.removed_deps == std::vector<std::string>{"dead_dep"}, "tidy removes unused dead_dep");
    check(report.added_deps == std::vector<std::string>({"http_core", "shared_util"}),
          "tidy adds both workspace.deps (.workspace) and sibling member path dep");
    check(fs::is_regular_file(ws / "kova.lock") && !fs::exists(ws / "services/api/kova.lock"),
          "tidy writes only root kova.lock");

    const std::string updated_mod = read_file(ws / "services/api/mod.kova");
    ModKovaDocument parsed;
    check(parse_mod_kova(updated_mod, parsed, err), err);
    check(parsed.has_build_fn && parsed.mod_info->deps.at("http_core").workspace &&
          parsed.mod_info->deps.at("shared_util").path == "../../crates/shared_util",
          "tidied mod.kova preserves pub fn build and uses .workspace for workspace.deps");
}

}  // namespace

int main() {
    test_mod_kova_static_parser_and_literal_purity();
    test_workspace_inheritance_and_publish_dry_run();
    test_workspace_discovery_scoping_and_single_lockfile();
    test_50_member_monorepo_graph_bin_under_1ms_and_worktree_cas();
    test_tidy_on_mod_kova_workspace_member();
    std::cout << "All KOV-18 unified mod.kova & Workspace governance tests passed!\n";
    return 0;
}
