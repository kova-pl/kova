"""Exercise trusted source and metadata through a private SDK installation."""
import json
import os
from pathlib import Path
from bundled_sdk import stage_distribution_compiler
import subprocess

import pytest


@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    root = tmp_path_factory.mktemp("experimental-sdk")
    binary = Path(os.environ["KOVA_BIN"]).resolve()
    staged = stage_distribution_compiler(binary, root)
    for tree in ("std", "x"):
        (root / tree / "probe").mkdir(parents=True)
    return root, staged


@pytest.fixture
def consumer(sdk, tmp_path):
    root, binary = sdk
    env = dict(os.environ, KEEL_INSTALLED_ROOT=str(root), KOVA_STD_DIR=str(root / "std"),
               KEEL_NO_CACHE="1")
    library = root / "std/probe/probe.kova"
    library.write_text('package std.probe\n@experimental(reason: "changes soon")\n'
                       'pub fn unstable() -> i64 { return 1 }\npub fn steady() -> i64 { return 0 }\n')

    def run(source, command="check"):
        (tmp_path / "client.kova").write_text(source)
        result = subprocess.run([binary, command, "--format=json", "client.kova"],
                                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
        assert result.returncode in (0, 1), result
        data = json.loads(result.stdout)
        return data["targets"][0]["diagnostics"] if command == "check" else data["warnings"] + data["errors"]

    return library, run


CALL = "import std.probe.{{unstable}}\n{}fn main() -> i64 {{ return unstable() }}\n"


def codes(items):
    return [item["code"] for item in items]


def test_inventory_and_spoof(consumer):
    _, run = consumer
    source = (Path(__file__).resolve().parents[2] / "compiler/annotations.kova").read_text()
    inventory = source.split("const PUBLIC_ANNOTATIONS: [18]String = [")[1].split("]")[0]
    assert inventory.count('"') == 36 and "experimental" not in inventory
    assert "E0920" in codes(run('package std.probe\n@experimental(reason: "fake")\nfn main() {}'))


def test_item_policy(consumer):
    _, run = consumer
    assert codes(run(CALL.format(""))) == ["W0113"]
    assert "W0113" in codes(run(CALL.format(""), "lint"))
    assert not run(CALL.format('@allow(experimental, reason: "migration")\n'))
    assert "E0809" in codes(run(CALL.format("@deny(experimental)\n")))
    missing = CALL.format("@allow(experimental)\n")
    assert sorted(codes(run(missing))) == ["W0113", "W1205"]
    assert "W1205" in codes(run(missing, "lint"))
    assert not run(CALL.format("").replace("unstable", "steady"))


@pytest.mark.parametrize("tree", ["std", "x"])
def test_package_opt_in(consumer, tmp_path, sdk, tree):
    library, run = consumer
    module = f"{tree}.probe"
    path = sdk[0] / tree / "probe/probe.kova"
    path.write_text('@experimental(reason: "new API")\n' + library.read_text().replace("std.probe", module))
    source = CALL.format("").replace("std.probe", module)
    assert codes(run(source)) == ["W0113"]
    manifest = tmp_path / "mod.kova"
    manifest.write_text('Mod {name: "consumer", allow_experimental: ["std.other"]}')
    assert codes(run(source)) == ["W0113"]
    manifest.write_text(f'Mod {{name: "consumer"}}\nallow_experimental = ["{module}"]')
    assert not run(source)


def test_invalid_reason(consumer):
    library, run = consumer
    library.write_text(library.read_text().replace("changes soon", "  "))
    assert "E0803" in codes(run(CALL.format("")))


def test_bmeta(consumer, sdk):
    library, run = consumer
    meta = library.with_suffix(".bmeta")
    result = subprocess.run([sdk[1], "check", library, "--emit-bmeta"],
                            capture_output=True, check=True, timeout=90)
    assert b'"experimental":"changes soon"' in result.stdout
    meta.write_bytes(result.stdout)
    library.unlink()
    try:
        assert codes(run(CALL.format(""))) == ["W0113"]
    finally:
        meta.unlink()


@pytest.mark.parametrize("declaration, use", [
    ("pub const EARLY: i64 = 7", "return EARLY"),
    ("pub struct Early { pub n: i64 }", "let e = Early { n: 0 }; return e.n"),
    ("pub fn identity[T](value: T) -> T { return value }", "return identity[i64](0)"),
])
def test_other_items(consumer, declaration, use):
    library, run = consumer
    library.write_text('package std.probe\n@experimental(reason: "preview")\n' + declaration + "\n")
    source = "import std.probe\nfn main() -> i64 { " + use + " }\n"
    items = run(source)
    assert codes(items) == ["W0113"], json.dumps(items)


def test_package_allow_and_deny(consumer):
    library, run = consumer
    library.write_text('@experimental(reason: "preview")\n' + library.read_text())
    source = "package app\n" + CALL.format("")
    assert not run('@allow(experimental, reason: "migration")\n' + source)
    assert "E0809" in codes(run("@deny(experimental)\n" + source))


def test_direct_submodule_inherits_package_stability(consumer, sdk):
    library, run = consumer
    library.write_text('@experimental(reason: "package preview")\n' + library.read_text())
    leaf = library.with_name("term.kova")
    meta = leaf.with_suffix(".bmeta")
    leaf.write_text("package std.probe\npub fn color() -> i64 { return 1 }\n")
    source = "import std.probe.term.{color}\nfn main() -> i64 { return color() }\n"
    try:
        assert codes(run(source)) == ["W0113"]
        result = subprocess.run([sdk[1], "check", leaf, "--emit-bmeta"],
                                capture_output=True, check=True, timeout=90)
        assert b'"experimental":"package preview"' in result.stdout
        meta.write_bytes(result.stdout)
        leaf.unlink()
        library.unlink()
        assert codes(run(source)) == ["W0113"]
    finally:
        leaf.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)


@pytest.mark.parametrize("command", ["check", "lint"])
@pytest.mark.parametrize("reason", ['"migration" + "pending"', '"  "', '""', '42'])
def test_malformed_allow_cannot_acknowledge_experimental(consumer, command, reason):
    _, run = consumer
    items = run(CALL.format(f"@allow(experimental, reason: {reason})\n"), command)
    assert {"W0113", "W1205"} <= set(codes(items)), items
    assert all(item.get("ack_status") != "acked_inline" for item in items)


@pytest.mark.parametrize("module, expected", [("std.other", ["W0113"]), ("std.probe", [])])
def test_lsp_manifest_opt_in(consumer, sdk, tmp_path, module, expected):
    from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses

    library, _ = consumer
    library.write_text('@experimental(reason: "preview")\n' + library.read_text())
    (tmp_path / "mod.kova").write_text(f'Mod {{name: "client", allow_experimental: ["{module}"]}}')
    path = tmp_path / "client.kova"
    source = CALL.format("")
    path.write_text(source)
    session = (lsp_frame("initialize", request_id=1, params={})
               + lsp_frame("initialized", params={})
               + lsp_frame("textDocument/didOpen", params={"textDocument": {
                   "uri": path.as_uri(), "languageId": "kova", "version": 1, "text": source}})
               + lsp_frame("shutdown", request_id=2) + lsp_frame("exit"))
    result = subprocess.run([sdk[1], "lsp"], input=session, cwd=tmp_path, check=True,
                            env=dict(os.environ, KEEL_INSTALLED_ROOT=str(sdk[0]),
                                     KOVA_STD_DIR=str(sdk[0] / "std"), KEEL_NO_CACHE="1"),
                            capture_output=True, timeout=90)
    opened, = [r for r in lsp_responses(result.stdout)
               if r.get("method") == "textDocument/publishDiagnostics"]
    assert codes(opened["params"]["diagnostics"]) == expected
