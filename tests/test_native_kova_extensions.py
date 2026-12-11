"""Exercise native Kova project filenames through the public compiler."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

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
    for relative in sorted({path.relative_to(ROOT / "std").with_suffix(".kova")
                            for path in (ROOT / "std").rglob("*")
                            if path.suffix in {".kova", ".kova"} and path.is_file()}):
        original = ROOT / "std" / relative
        legacy = original.with_suffix(".kova")
        if not original.is_file():
            original = legacy
        text = read(original)
        if legacy.is_file() and text.startswith(("// Reference-only ", "// Keel public API reference ")):
            text = read(legacy)
        write(distribution / "std", relative, text)
    for loader in (ROOT / "std/wasm/loader").glob("*.mjs"):
        write(distribution / "std/wasm/loader", loader.name, read(loader))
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


def invoke(compiler, env, project, *args, status=0, stdin=None, diagnostic=None):
    command = [compiler, *args]
    result = subprocess.run(command, cwd=project, env=env, input=stdin,
                            capture_output=True, timeout=180)
    assert result.returncode == status, (command, result.returncode,
                                         result.stdout.decode(), result.stderr.decode())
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

    invoke(compiler, env, app, "build")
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

    # In a mixed checkout the resolver must use the modern sibling.
    write(app, "src/helper.kova", "invalid legacy source\n")
    invoke(compiler, env, app, "check", main)

    # Existing std packages can have a reference beside the implementation.
    std = Path(env["KOVA_STD_DIR"])
    unicode_source = "unicode/text/text.kova"
    write(std, "unicode/text/text.kova", read(std / unicode_source))
    write(std, unicode_source, "// Reference-only Kova surface\ninvalid reference\n")
    invoke(compiler, env, app, "check", main)
    legacy_path_pin(compiler, env, work)
    legacy_mod_dependency(compiler, env, work)
    declared_x_precedence(compiler, env, work)
    implicit_build_entry(compiler, env, work)


def legacy_path_pin(compiler, env, work):
    app = work / "legacy-pin"
    dep = app / "src/physical"
    write(app, "mod.kova", '.{ name: "oldapp", deps: .{ olddep: .{ path: "src/physical" } } }\n')
    main = write(app, "src/main.kova", """package oldapp
import olddep.lib.{value}
fn main() -> i64 { value() - 7 }
""")
    write(dep, "mod.kova", '.{ name: "olddep" }\n')
    write(dep, "src/lib.kova", "package olddep.lib\npub fn value() -> i64 { 7 }\n")
    reference = write(dep, "src/lib.kova", "// Reference-only Kova surface\ninvalid reference\n")
    # The v1 legacy digest covers mod.kova and lib.kova.
    lock = write(app, "kova.lock", """{
  "lock_version": 1,
  "packages": [
    {"name":"olddep","vers":"0.1.0","hash":"blake3-8705ab000f082b1b7a8343d706bc0c608c4ec43a45b0d5bb829475de953fd29b","url":"path:src/physical","lazy":false,"capabilities":[],"options":{},"deps":{}}
  ]
}
""")
    original = read(lock)
    invoke(compiler, env, app, "fetch", "--offline")
    invoke(compiler, env, app, "build")
    # Resolving through the real dependency directory must also select lib.kova.
    write(main.parent, main.name, read(main).replace("import olddep.lib", "import physical.src.lib"))
    invoke(compiler, env, app, "build")
    assert read(lock) == original

    mismatch = "offline path dependency does not match kova.lock: olddep"
    inert = read(reference)
    write(reference.parent, reference.name, "package olddep.lib\npub fn value() -> i64 { 9 }\n")
    invoke(compiler, env, app, "fetch", "--offline", status=1, diagnostic=mismatch)
    invoke(compiler, env, app, "build", status=1, diagnostic=mismatch)
    write(reference.parent, reference.name, inert)

    added = write(dep, "src/.kova-cache/extra.kova",
                  "// Reference-only Kova surface\npackage olddep.extra\npub fn extra() -> i64 { 1 }\n")
    invoke(compiler, env, app, "fetch", "--offline", status=1, diagnostic=mismatch)
    invoke(compiler, env, app, "build", status=1, diagnostic=mismatch)

    # With only the excluded source present, both digest modes produce the same hash.
    reference.unlink()
    invoke(compiler, env, app, "fetch", "--offline", status=1, diagnostic=mismatch)
    invoke(compiler, env, app, "build", status=1, diagnostic=mismatch)
    assert read(lock) == original
    added.unlink()
    invoke(compiler, env, app, "fetch", "--offline")


def legacy_mod_dependency(compiler, env, work):
    root = work / "legacy-mod-dependency"
    app = root / "app"
    write(app, "mod.kova", '.{ name: "legacy_app", deps: .{ modern_dep: .{ path: "../modern" } } }\n')
    write(app, "src/main.kova", """package legacy_app
import modern_dep.lib.{value}
fn main() -> i64 { value() - 13 }
""")
    write(root, "modern/mod.kova", 'Mod { name: "modern_dep" }\n')
    write(root, "modern/src/lib.kova", "package modern_dep.lib\npub fn value() -> i64 { 13 }\n")
    invoke(compiler, env, app, "fetch")
    lock = json.loads(read(app / "kova.lock"))
    assert [entry["name"] for entry in lock["packages"]] == ["modern_dep"], lock
    invoke(compiler, env, app, "fetch", "--offline")
    invoke(compiler, env, app, "build")
    assert not (app / "kova.lock").exists()


def declared_x_precedence(compiler, env, work):
    root = work / "declared-x"
    app = root / "app"
    write(Path(env["KEEL_INSTALLED_ROOT"]), "x/foo.kova",
          "package x.foo\npub fn bundled_value() -> i64 { 1 }\n")
    write(app, "mod.kova", '.{ name: "x_user", deps: .{ x: .{ path: "../local-x" } } }\n')
    write(root, "local-x/mod.kova", '.{ name: "x" }\n')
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


def cold_legacy_wasm(compiler, env, work):
    app = work / "wasm-legacy"
    write(app, "mod.kova", '.{ name: "legacy_wasm" }\n')
    for source in (ROOT / "tests/wasm/fixtures/layered/src").glob("*.kova"):
        write(app / "src", source.name, read(source))
    assert not (app / ".kova-cache").exists()
    invoke(compiler, env, app, "build", WASM_TARGET, "--wasm-chunks=layered")
    assert (app / ".kova-cache/wasm").is_dir()
    assert (app / "kova-out/wasm/importmap.json").is_file()
    assert not (app / ".kova-cache").exists()


def wasm(compiler, env, work):
    app = work / "wasm"
    write(app, "mod.kova", 'Mod { name: "wasm_cutover" }\n')
    fixtures = ROOT / "tests/wasm/fixtures/layered/src"
    for path in fixtures.iterdir():
        if path.suffix in {".kova", ".kova"}:
            write(app / "src", path.with_suffix(".kova").name, read(path))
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
    cold_legacy_wasm(compiler, env, work)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="kova-native-extensions-") as directory:
        work = Path(directory).resolve()
        env = stage_distribution(work)
        {"native": native, "wasm": wasm}[sys.argv[2]](Path(sys.argv[1]).resolve(), env, work)
