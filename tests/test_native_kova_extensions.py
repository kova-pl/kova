"""Exercise native Kova project filenames through the public compiler."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from migrated_l3.compiler_sidecar import stage_distribution_compiler
from migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[1]
WASM_TARGET = "--target=wasm32-unknown-unknown"


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # Dependency digests cover the exact fixture bytes on disk.
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read(path):
    return path.read_text(encoding="utf-8")


def stage_distribution(work):
    distribution = work / "distribution"
    for source in sorted((ROOT / "std").rglob("*.kova")):
        write(distribution / "std", source.relative_to(ROOT / "std"), read(source))
    for loader in (ROOT / "runtime/wasm/loader").glob("*.mjs"):
        write(distribution / "runtime/wasm/loader", loader.name, read(loader))
    write(distribution, "compiler/cutover_compiler.kova",
          "package stage1.cutover_compiler\npub fn compiler_value() -> i64 { 11 }\n")
    write(distribution, "std/cutover_std/cutover_std.kova",
          "package std.cutover_std\nimport core.cutover_core.{core_value}\npub fn std_value() -> i64 { 19 }\npub fn bundled_core_value() -> i64 { core_value() }\n")
    write(distribution, "core/cutover_core.kova",
          "package core.cutover_core\npub fn core_value() -> i64 { 3 }\n")
    write(distribution, "x/cutover_x.kova",
          "package x.cutover_x\npub fn extension_value() -> i64 { 5 }\n")
    write(distribution, "runtime/cutover_runtime.kova",
          "package rt.cutover_runtime\npub fn runtime_value() -> i64 { 7 }\n")
    return {
        **{key: value for key, value in os.environ.items()
           if key not in {"KEEL_LOCAL_CACHE_DIR", "KOVA_LOCAL_CACHE_DIR"}},
        "KEEL_SOURCE_ROOT": str(distribution),
        "KEEL_INSTALLED_ROOT": str(distribution),
        "KOVA_STD_DIR": str(distribution / "std"),
        "KEEL_STD_DIR": str(distribution / "std"),
        "KOVA_GLOBAL_CACHE_DIR": str(work / "global-cache"),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "global-cache"),
    }


def invoke(compiler, env, project, *args, status=0, stdin=None, diagnostic=None, timeout=360):
    command = [compiler, *args]
    result = subprocess.run(command, cwd=project, env=env, input=stdin,
                            capture_output=True, timeout=timeout)
    success = result.returncode != 0 if status is None else result.returncode == status
    assert success, (command, result.returncode, result.stdout.decode(), result.stderr.decode())
    if diagnostic is not None:
        assert diagnostic in result.stderr.decode(), (command, result.stderr.decode())
    return result.stdout


def assert_pure(root):
    legacy = {".keel-cache", "keel-out", "keel.mod", "keel.lock", "keel.work"}
    assert not [path for path in root.rglob("*") if path.suffix == ".keel" or path.name in legacy]


def check_lsp(compiler, env, app, main, definition=None):
    text = read(main)
    document = {"uri": main.as_uri()}
    session = (
        lsp_frame("initialize", request_id=1, params={})
        + lsp_frame("initialized", params={})
        + lsp_frame("textDocument/didOpen", params={"textDocument": {
            **document, "version": 1, "languageId": "kova", "text": text,
        }})
    )
    if definition:
        symbol, _ = definition
        line = max(index for index, line in enumerate(text.splitlines()) if symbol in line)
        character = text.splitlines()[line].index(symbol)
        session += lsp_frame("textDocument/definition", request_id=2, params={
            "textDocument": document, "position": {"line": line, "character": character},
        })
    session += lsp_frame("shutdown", request_id=3) + lsp_frame("exit")
    messages = list(lsp_responses(invoke(compiler, env, app, "lsp", stdin=session)))
    notifications = [m for m in messages if m.get("method") == "textDocument/publishDiagnostics"]
    assert len(notifications) == 1, notifications
    diagnostics = notifications[0]["params"]["diagnostics"]
    assert not [item for item in diagnostics if item.get("severity") == 1], diagnostics
    if definition:
        symbol, backing = definition
        response = next(message for message in messages if message.get("id") == 2)
        assert response.get("result") == {
            "uri": backing.as_uri(),
            "range": {
                "start": {"line": 1, "character": 7},
                "end": {"line": 1, "character": 7 + len(symbol)},
            },
        }, response


def rejects_legacy_lsp(compiler, env, work, legacy):
    document = {"uri": legacy.as_uri()}
    session = (
        lsp_frame("initialize", request_id=1, params={})
        + lsp_frame("initialized", params={})
        + lsp_frame("textDocument/didOpen", params={"textDocument": {
            **document, "version": 1, "languageId": "kova", "text": read(legacy),
        }})
        + lsp_frame("textDocument/formatting", request_id=2, params={
            "textDocument": document, "options": {"tabSize": 4, "insertSpaces": True},
        })
        + lsp_frame("workspace/symbol", request_id=3, params={"query": "main"})
        + lsp_frame("shutdown", request_id=4)
        + lsp_frame("exit")
    )
    messages = list(lsp_responses(invoke(compiler, env, work, "lsp", stdin=session)))
    published, = [m["params"] for m in messages if m.get("method") == "textDocument/publishDiagnostics"]
    assert published["uri"] == document["uri"] and published["version"] == 1, published
    diagnostic, = published["diagnostics"]
    expected = "unsupported file extension: expected .kova source"
    assert diagnostic["severity"] == 1 and expected in diagnostic["message"], diagnostic
    responses = {m["id"]: m for m in messages if "id" in m}
    assert responses[2]["error"]["code"] == -32602 and expected in responses[2]["error"]["message"], responses[2]
    assert responses[3]["result"] == [], responses[3]


def tidy_workspace_options(compiler, env, work):
    workspace = work / "tidy-workspace"
    app = workspace / "app"
    write(workspace, "kova.work", """Workspace {
    members: ["app"],
    deps: {answer: {path: "answer", options: {enabled: false}}},
}
""")
    package = write(app, "mod.kova", """Mod {
    name: "tidy_app",
    deps: {
        answer: {workspace: true, package: "answer", lazy: true, options: {enabled: true}},
        unused: {path: "../unused"},
    },
}
""")
    write(app, "src/main.kova", "package tidy_app\nimport answer.lib\nfn main() -> i64 { 0 }\n")
    write(workspace, "answer/mod.kova", 'Mod { name: "answer" }\n')
    report = json.loads(invoke(compiler, env, app, "tidy", "--json"))
    assert report["removed_deps"] == ["unused"], report
    retained = read(package)
    for field in ('workspace: true', 'package: "answer"', 'lazy: true', 'enabled: true'):
        assert field in retained, retained
    invoke(compiler, env, app, "tidy", "--check", "--json")


def tidy_mod_dependency(compiler, env, work):
    app = work / "tidy-mod-alias"
    package = write(app, "mod.kova", 'Mod { name: "mod_user", deps: {mod: {path: "../mod-dep"}} }\n')
    write(work, "mod-dep/mod.kova", 'Mod { name: "mod" }\n')
    write(work, "mod-dep/src/lib.kova", "package mod.lib\n")
    write(app, "src/main.kova", "package mod_user\nimport mod.lib\nfn main() -> i64 { 0 }\n")
    original = read(package)
    report = json.loads(invoke(compiler, env, app, "tidy", "--json"))
    assert report["removed_deps"] == [], report
    assert read(package) == original
    assert [entry["name"] for entry in json.loads(read(app / "kova.lock"))["packages"]] == ["mod"]


def native(compiler, env, work):
    tidy_mod_dependency(compiler, env, work)
    tidy_workspace_options(compiler, env, work)
    check_workspace_root(compiler, env, work)
    app = work / "app"
    package = write(app, "mod.kova", """import std.build.{Build}
enum Mod { local, remote }
Mod {
    name: "cutover",
    deps: .{ answer: .{ path: "../answer" }, unused: .{ path: "../unused" } },
}

pub fn build(mut b: Build) -> void {
    let exe = b.add_exe("cutover", b.path("src/main.kova"))
    b.install_artifact(exe)
}
""")
    write(work, "answer/mod.kova", 'Mod { name: "answer" }\n')
    answer = write(work, "answer/src/lib.kova", "package answer.lib\npub fn dependency_value() -> i64 { 11 }\n")
    write(work, "unused/mod.kova", 'Mod { name: "unused" }\n')
    main = write(app, "src/main.kova", """package cutover
import helper.{total}
import answer.lib.{dependency_value}
import std.text.{starts_with}
import std.unicode.text.{default_nfc_limits}

fn main() -> i64 {
    if starts_with("kova", "ko") && total() + dependency_value() == 56 &&
        default_nfc_limits().max_input_bytes > 0 { return 0 }
    return 1
}
""")
    write(app, "src/helper.kova", """package helper
import stage1.cutover_compiler.{compiler_value}
import std.cutover_std.{std_value, bundled_core_value}
import x.cutover_x.{extension_value}
import rt.cutover_runtime.{runtime_value}

pub fn total() -> i64 {
    return compiler_value() + std_value() + bundled_core_value() + extension_value() + runtime_value()
}
""")
    # Tidy must preserve manifest declarations outside the package record.
    prelude, declarations = read(package).split("\nMod {", 1)
    build_fn = declarations.split("pub fn build", 1)[1]
    tidy = json.loads(invoke(compiler, env, app, "tidy", "--json"))
    assert tidy["removed_deps"] == ["unused"], tidy
    assert tidy["unresolved_imports"] == [], tidy
    assert read(package).startswith(prelude + "\nMod {")
    assert read(package).endswith("pub fn build" + build_fn)
    lock = app / "kova.lock"
    assert [entry["name"] for entry in json.loads(read(lock))["packages"]] == ["answer"]
    invoke(compiler, env, app, "fetch", "--offline")
    invoke(compiler, env, app, "fetch")
    assert json.loads(read(lock))["packages"][0]["url"] == "path:../answer"
    invoke(compiler, env, app, "tidy", "--check", "--json")

    # The first build compiles the manifest runner and app with cold caches.
    invoke(compiler, env, app, "build", timeout=360)
    exe = app / "kova-out" / "bin" / ("cutover.exe" if os.name == "nt" else "cutover")
    assert exe.is_file(), exe
    subprocess.run([exe], cwd=app, check=True, timeout=30, capture_output=True)
    invoke(compiler, env, app, "run")
    assert (app / ".kova-cache" / "build_cfg.kova").is_file()
    for area in (".kova-cache", "kova-out"):
        write(app, f"{area}/excluded.kova", "invalid source that should never be checked\n")
    invoke(compiler, env, app, "check", main)
    targets = json.loads(invoke(compiler, env, app, "check", "--all-targets", "--format=json"))
    assert targets["checked"] == 2 and targets["failed"] == 0, targets
    recursive = json.loads(invoke(compiler, env, app, "check", "./...", "--format=json"))
    assert recursive["checked"] == 2 and recursive["failed"] == 0, recursive
    check_lsp(compiler, env, app, main, ("dependency_value", answer))

    workspace = write(work, "kova.work", 'Workspace { members: ["app"] }\n')
    invoke(compiler, env, work, "fetch", workspace.parent)
    assert (work / "kova.lock").is_file()
    assert_pure(work)

    legacy_helper = write(app, "src/helper.keel", "invalid legacy source\n")
    invoke(compiler, env, app, "check", main)
    (app / "src/helper.kova").unlink()
    invoke(compiler, env, app, "check", main, status=None, diagnostic="helper")
    invoke(compiler, env, app, "build", legacy_helper, status=None,
           diagnostic="unsupported file extension: expected .kova source")

    with TemporaryDirectory(prefix="kova-unpacked-") as directory:
        rejects_legacy_paths(compiler, env, Path(directory).resolve())
    declared_x_precedence(compiler, env, work)
    implicit_build_entry(compiler, env, work)
    rejects_legacy_build_roots(compiler, env, work)
    rejects_nested_legacy_manifest(compiler, env, work)


def rejects_legacy_paths(compiler, env, work):
    unpacked = work
    source = 'fn main() -> i64 { println("cutover"); return 0 }\n'
    modern = write(unpacked, "main.kova", source)
    legacy = write(unpacked, "main.keel", source)
    output = invoke(compiler, env, unpacked, "run", modern)
    assert output.replace(b"\r\n", b"\n") == b"cutover\n"
    for command in (("build", legacy), ("run", legacy), ("check", legacy), (legacy,)):
        invoke(compiler, env, unpacked, *command, status=None,
               diagnostic="unsupported file extension: expected .kova source")

    unformatted = b"fn main()->i64{0}\n"
    legacy.write_bytes(unformatted)
    invoke(compiler, env, unpacked, "fmt", legacy.name, status=2,
           diagnostic="unsupported file extension: expected .kova source")
    assert legacy.read_bytes() == unformatted
    output = invoke(compiler, env, unpacked, "fmt", "--stdin", stdin=unformatted)
    assert output.replace(b"\r\n", b"\n") == b"fn main() -> i64 { 0 }\n"
    rejects_legacy_lsp(compiler, env, unpacked, legacy)

    write(unpacked, "keel.mod", '.{ name: "legacy" }\n')
    invoke(compiler, env, unpacked, "build", status=None, diagnostic="no mod.kova found")
    invoke(compiler, env, unpacked, "fetch", status=None, diagnostic="no mod.kova found")


def declared_x_precedence(compiler, env, work):
    root = work / "declared-x"
    app = root / "app"
    write(Path(env["KEEL_INSTALLED_ROOT"]), "x/foo.kova",
          "package x.foo\npub fn bundled_value() -> i64 { 1 }\n")
    write(app, "mod.kova", 'Mod { name: "x_user", deps: { x: { path: "../local-x" } } }\n')
    write(root, "local-x/mod.kova", 'Mod { name: "x" }\n')
    write(root, "local-x/src/foo.kova", "package x.foo\npub fn declared_value() -> i64 { 17 }\n")
    main = write(app, "src/main.kova", """package x_user
import x.foo.{declared_value}
fn main() -> i64 { declared_value() - 17 }
""")
    invoke(compiler, env, app, "fetch")
    invoke(compiler, env, app, "check", main)
    check_lsp(compiler, env, app, main)


def check_workspace_root(compiler, env, work):
    workspace = work / "workspace-check"
    write(workspace, "kova.work", """Workspace {
    members: ["members/*"],
    default_members: ["included"],
    exclude: ["members/excluded"],
}
""")
    for name in ("included", "excluded", "nondefault"):
        write(workspace, f"members/{name}/mod.kova", f'Mod {{ name: "{name}" }}\n')
        source = "package included\nfn main() -> i64 { 0 }\n" if name == "included" else "invalid source\n"
        write(workspace, f"members/{name}/src/main.kova", source)
    write(workspace, "members/included/examples/example.kova",
          "package included_example\nfn main() -> i64 { 0 }\n")
    invoke(compiler, env, workspace, "check", ".")
    report = json.loads(invoke(compiler, env, workspace, "check", "--all-targets", "--format=json"))
    assert report["checked"] == 2 and report["failed"] == 0, report


def implicit_build_entry(compiler, env, work):
    app = work / "implicit-entry"
    write(app, "mod.kova", """Mod { name: "implicit_entry" }
pub fn build(b: i64) -> void {}
""")
    write(app, "src/main.kova", "package implicit_entry\nfn main() -> i64 { 0 }\n")
    invoke(compiler, env, app, "build")
    executable = app / "kova-out/bin" / ("implicit_entry.exe" if os.name == "nt" else "implicit_entry")
    assert executable.is_file(), executable


def rejects_legacy_build_roots(compiler, env, work):
    app = work / "legacy-build-roots"
    manifest = 'Mod { name: "legacy_build_roots" }\n'
    write(app, "mod.kova", manifest)
    write(app, "src/main.keel", "package legacy_build_roots\nfn main() -> i64 { 0 }\n")
    write(app, "build.kova", """import std.build.{Build}
pub fn build(mut b: Build) -> void {
    let exe = b.add_exe("legacy_build_roots", b.path("src/main.keel"))
    b.install_artifact(exe)
}
""")
    expected = "unsupported compile root extension: expected .kova source:"
    invoke(compiler, env, app, "build", status=None, diagnostic=expected + " src/main.keel")

    write(app, "build.kova", """import std.build.{Build}
pub fn build(mut b: Build) -> void {
    let files = b.add_write_files()
    let generated = files.add("generated.keel", "fn main() -> i64 { 0 }")
    let exe = b.add_exe("legacy_build_roots", generated)
    b.install_artifact(exe)
}
""")
    invoke(compiler, env, app, "build", status=None, diagnostic=expected)


def rejects_nested_legacy_manifest(compiler, env, work):
    parent = work / "modern-parent"
    write(parent, "mod.kova", 'Mod { name: "modern_parent" }\n')
    write(parent, "src/main.kova", "package modern_parent\nfn main() -> i64 { 0 }\n")
    legacy = write(parent, "legacy-child/keel.mod", '.{ name: "legacy_child" }\n')
    expected = "no mod.kova found: migrate legacy manifest"
    invoke(compiler, env, legacy.parent, "build", status=None, diagnostic=expected)
    invoke(compiler, env, legacy.parent, "fetch", status=None, diagnostic=expected)
    assert not (parent / "kova-out").exists()
    assert not (parent / "kova.lock").exists()


def wasm(compiler, env, work):
    app = work / "wasm"
    write(app, "mod.kova", 'Mod { name: "wasm_cutover" }\n')
    fixtures = ROOT / "tests/wasm/fixtures/layered/src"
    for path in fixtures.glob("*.kova"):
        write(app / "src", path.name, read(path))
    flags = (WASM_TARGET, "--wasm-chunks=layered")
    mapping = json.loads(invoke(compiler, env, app, "check", *flags))
    assert mapping["entry"] in mapping["imports"], mapping
    invoke(compiler, env, app, "build", *flags)
    output = app / "kova-out" / "wasm"
    mapping = json.loads(read(output / "importmap.json"))
    entry = output / mapping["imports"][mapping["entry"]]
    assert entry.read_bytes().startswith(b"\x00asm"), entry
    assert (app / ".kova-cache" / "wasm").is_dir()
    report = json.loads(invoke(compiler, env, app, "wasm", "size", output, "--json"))
    assert report, report
    assert_pure(work)


if __name__ == "__main__":
    with TemporaryDirectory(
        prefix="kova-native-extensions-", ignore_cleanup_errors=(os.name == "nt")
    ) as directory:
        work = Path(directory).resolve()
        env = stage_distribution(work)
        compiler = stage_distribution_compiler(Path(sys.argv[1]).resolve(), work / "distribution")
        {"native": native, "wasm": wasm}[sys.argv[2]](compiler, env, work)
