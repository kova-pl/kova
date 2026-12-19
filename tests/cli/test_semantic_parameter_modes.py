"""Exercise the single signature source through CLI, Agent and editor clients."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lsp"))
from test_snapshot_lifecycle import frame, replies


SOURCE = """package demo
fn edit(mut left: i64, move right: i64, extra: i64) -> i64 {
    left = left + right
    return left + extra
}
fn take(move mut data: i64) -> i64 { data += 1; return data }
struct Counter { n: i64 }
impl Counter {
    fn read(self) -> i64 { return self.n }
    fn write(mut self, move n: i64) { self.n = n }
    fn retire(move self) -> i64 { return self.n }
}
fn main() -> i64 {
    let mut a = 10
    let b = 30
    let mut counter = Counter { n: 0 }
    counter.write(move b)
    let c = counter.read()
    return edit(mut a, move c, 2)
}
"""

EDIT = "fn edit(mut left: i64, move right: i64, extra: i64) -> i64"
WRITE = "fn write(mut self: Counter, move n: i64) -> void"


def test_parameter_modes_across_snapshot_and_agent(kova):
    file = kova.source("modes.kova", SOURCE)
    snapshot = json.loads(kova.run("check", file, "--emit-sema-json").stdout)
    functions = {s["name"]: s for s in snapshot["symbols"] if s["kind"] == "fn"}
    parameters = {s["name"]: s for s in snapshot["symbols"] if s["kind"] == "param"}
    assert parameters["left"]["signature"] == "mut left: i64"
    assert parameters["right"]["signature"] == "move right: i64"
    assert parameters["extra"]["signature"] == "extra: i64"
    assert functions["edit"]["type"] == "fn(i64, i64, i64) -> i64"
    for name, signature, ownership in (
        ("edit", EDIT, "left: mut, right: move"),
        ("take", "fn take(move mut data: i64) -> i64", "data: move mut"),
        ("read", "fn read(self: Counter) -> i64", "self: read-only"),
        ("write", WRITE, "self: mut, n: move"),
        ("retire", "fn retire(move self: Counter) -> i64", "self: move"),
    ):
        row = functions[name]
        assert row["signature"] == signature
        assert row.get("has_receiver", False) == (name in {"read", "write", "retire"})
        args = ("inspect", "ai-context", file, "--format=json", "--symbol", row["qualified_name"])
        slim = json.loads(kova.run(*args, "--slim").stdout)
        full = json.loads(kova.run(*args).stdout)
        assert slim["ownership"] == ownership
        assert slim["signature"] == full["symbols"][0]["signature"] == signature


def test_hover_and_signature_help_preserve_argument_positions(kova):
    path = kova.directory / "unsaved.kova"
    doc = {"uri": path.as_uri()}
    messages = [frame("initialize", {}, 1), frame("initialized", {}),
                frame("textDocument/didOpen", {"textDocument": {
                    **doc, "version": 1, "languageId": "kova", "text": SOURCE,
                }})]
    for request, method, text in ((2, "hover", "edit(mut"), (3, "signatureHelp", "move c"),
                                  (4, "signatureHelp", "move b"), (5, "hover", "write(move")):
        row, line = next((i, s) for i, s in enumerate(SOURCE.splitlines())
                         if text in s and not s.startswith("fn "))
        messages.append(frame("textDocument/" + method, {
            "textDocument": doc, "position": {"line": row, "character": line.index(text) + 1},
        }, request))
    messages += [frame("shutdown", request_id=6), frame("exit")]
    result = subprocess.run([kova.executable, "lsp"], cwd=kova.directory, input=b"".join(messages),
                            check=True, capture_output=True, timeout=90)
    responses = {item["id"]: item["result"] for item in replies(result.stdout) if "id" in item}
    assert not path.exists()
    for request, signature in ((2, EDIT), (5, WRITE)):
        assert signature in responses[request]["contents"]["value"]
    for request, signature, labels, index in (
        (3, EDIT, ["mut left: i64", "move right: i64", "extra: i64"], 1),
        (4, WRITE, ["move n: i64"], 0),
    ):
        help_ = responses[request]
        assert help_["activeParameter"] == index
        [item] = help_["signatures"]
        assert item["label"] == signature
        assert [p["label"] for p in item["parameters"]] == labels
