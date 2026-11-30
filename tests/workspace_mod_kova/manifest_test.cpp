#include "keel/build/manifest.hpp"

#include <cstdlib>
#include <iostream>

using namespace keel::build;

namespace {

void check(bool condition, const std::string& message) {
    if (condition) return;
    std::cerr << message << '\n';
    std::exit(1);
}

void test_static_manifests() {
    ModKovaManifest manifest;
    std::string err = "stale error";
    check(parse_mod_kova(R"(const mod = Mod {name: "solo", capabilities: [.fs]})", manifest, err), err);
    check(err.empty() && manifest.package && !manifest.workspace &&
          manifest.package->name == "solo", "standalone package");

    check(parse_mod_kova(R"(Workspace {members: ["packages/*"], deps: .{lib: .{path: "lib"}}})",
                         manifest, err), err);
    check(!manifest.package && manifest.workspace && manifest.workspace->deps.at("lib").path == "lib",
          "workspace-only manifest replaces previous result");

    check(parse_mod_kova(R"(
        // Workspace and root package in one document.
        pub const workspace: Workspace = .{
            members: ["packages/*"],
            keel: "0.2.0",
            deps: .{shared: .{
                package: "library", path: "vendor/library", version: "1.0.0", lazy: true,
                options: .{backend: .fast, enabled: true, limit: 3},
            }},
        };
        pub const mod: Mod = .{
            name: "app",
            deps: .{local: .{path: "../local"}, api: .{
                workspace: "shared",
                options: .{enabled: false, limit: -9223372036854775808, label: "member"},
            }},
            build_deps: .{shared: .workspace},
            dev_deps: .{helper: .workspace("shared")},
        }
    )", manifest, err), err);
    check(manifest.package && manifest.workspace, "combined manifest");
    const auto& mod = *manifest.package;
    const auto& work = *manifest.workspace;
    check(work.min_keel_version == "0.2.0" && work.members.size() == 1 &&
          mod.deps.at("local").path == "../local", "workspace fields and direct package-relative path");
    const auto& reference = mod.deps.at("api");
    check(reference.workspace_alias == "shared" && reference.package.empty() && reference.path.empty() &&
          mod.build_deps.at("shared").workspace_alias == "shared" &&
          mod.dev_deps.at("helper").workspace_alias == "shared", "unresolved references in all scopes");

    ManifestDependency inherited;
    err = "stale error";
    check(inherit_workspace_dependency(reference, work, inherited, err), err);
    check(err.empty() && !inherited.workspace_alias && inherited.package == "library" &&
          inherited.path == "vendor/library" && inherited.version == "1.0.0" && inherited.lazy,
          "inherit source fields and preserve the workspace-relative path");
    check(inherited.options.at("backend") == OptionValue{EnumOptionValue{"fast"}} &&
          inherited.options.at("enabled") == OptionValue{false} &&
          inherited.options.at("limit") == OptionValue{INT64_MIN} &&
          inherited.options.at("label") == OptionValue{std::string("member")} &&
          work.deps.at("shared").options.at("enabled") == OptionValue{true},
          "merge options by key without changing workspace defaults");

    auto bad_ref = reference;
    bad_ref.workspace_alias = "missing";
    check(!inherit_workspace_dependency(bad_ref, work, inherited, err) && err.find("missing") != err.npos,
          "report missing pool alias");
    bad_ref = reference;
    bad_ref.path = "override";
    check(!inherit_workspace_dependency(bad_ref, work, inherited, err), "reject a mixed source and reference");
    auto bad_work = work;
    bad_work.deps.at("shared").workspace_alias = "cycle";
    check(!inherit_workspace_dependency(reference, bad_work, inherited, err), "reject inherited pool entries");
    check(inherited.path == "vendor/library" && inherited.options.at("enabled") == OptionValue{false},
          "inheritance failures preserve output");
}

void test_rejections_and_compatibility() {
    ModKovaManifest manifest;
    std::string err;
    check(parse_mod_kova(R"(Mod {name: "keep"})", manifest, err), err);
    for (const auto* input : {
             "",
             R"(Mod {name: "app"}; Mod {name: "duplicate"})",
             R"(Workspace {members: []}; Workspace {members: []})",
             R"(pub const mod: Mod = load_manifest())",
             R"(Mod {name: "prefix" + "suffix"})",
             R"(Mod {name: f"prefix{suffix}"})",
             R"(Mod {name: NAME})",
             R"(Mod {name: "app", deps: .{lib: .workspace(pool_alias)}})",
             R"(Mod {name: "app", deps: .{lib: .{workspace: "", options: .{}}}})",
             R"(Mod {name: "app", deps: .{lib: .{lazy: false, workspace: "common"}}})",
             R"(Mod {name: "app", deps: .{lib: .{workspace: "common", package: "lib"}}})",
             R"(Workspace {members: [], deps: .{lib: .workspace}})",
             R"(Workspace {members: [], deps: .{lib: .{path: "/abs"}}})",
             R"(Workspace {members: ["../outside"]})",
             R"(Mod {name: "app"}; fn other() {})",
         }) {
        check(!parse_mod_kova(input, manifest, err) && err.starts_with("mod.kova:1:"), input);
        check(manifest.package && manifest.package->name == "keep" && !manifest.workspace,
              "failed parse preserves the entire output");
    }
    check(!parse_mod_kova("Mod {\n  name: \"app\",\n  ?\n}", manifest, err) &&
          err.starts_with("mod.kova:3:3:"), err);

    Manifest legacy_mod;
    WorkspaceManifest legacy_work;
    check(parse_manifest(R"(.{name: "legacy", deps: .{local: .{path: "../lib"}}})", legacy_mod, err), err);
    check(legacy_mod.deps.at("local").path == "../lib" && !legacy_mod.deps.at("local").workspace_alias,
          "legacy path and concrete dependency");
    check(!parse_keel_mod(R"(.{name: "legacy", deps: .{lib: .{workspace: "common"}}})", legacy_mod, err) &&
          err.starts_with("keel.mod:"), "legacy package rejects workspace references");
    legacy_work.deps["stale"] = ManifestDependency{};
    check(parse_keel_work(R"(.{members: ["packages/*"]})", legacy_work, err), err);
    check(err.empty() && legacy_work.deps.empty(), "legacy workspace produces an empty pool");
    check(!parse_keel_work(R"(.{members: [], deps: .{}})", legacy_work, err) &&
          err.starts_with("keel.work:"), "legacy workspace rejects pool fields");
}

}  // namespace

int main() {
    test_static_manifests();
    test_rejections_and_compatibility();
}
