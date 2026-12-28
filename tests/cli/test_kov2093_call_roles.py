"""KOV-2093 checked argument roles, advisory lint and read-only editor output."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses

BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
SOURCE = """package main
import api.{send as ship}
fn max(a: i64, b: i64) -> i64 { return a }
fn flags(active: bool, enabled: bool) {}
fn timer(delay_ms: i64, delay_ns: i64) {}
fn pair(source: String, socket: String) {}
fn set(mut x: i64, snapshot: i64) { x = snapshot }
fn take(move text: String) {}
fn apply(f: fn(i64, i64) -> i64) -> i64 { return f(10, 20) }
fn read(view: []i64) {}
fn forward(view: []i64) { read(view) }
fn main() {
    let mut x = max(1, 2)
    set(mut x, x)
    let socket = "a"
    let source = "b"
    pair(socket, source)
    pair("a", "b")
    timer(10, 20)
    ship("😀", "header", 80)
    flags(true, false)
    take(socket)
}
"""


class CallRoles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kov2093-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.kova"
        self.main.write_text(SOURCE, encoding="utf-8", newline="\n")
        self.api = self.root / "api/api.kova"
        self.api.parent.mkdir()
        self.api.write_text("package api\npub fn send(host: String, header: String, port: u16) {}\n", encoding="utf-8", newline="\n")

    def cli(self, *args, session=None):
        result = subprocess.run([str(BIN), *args], cwd=self.root, input=session,
                                capture_output=True, timeout=120,
                                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                                         KOVA_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1"))
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-1500:])
        return result.stdout

    def rows(self, path="main.kova"):
        data = json.loads(self.cli("query", "--calls", "--file", path, "--json"))
        self.assertEqual(data["schema"], "kova.query.calls.v1")
        grouped = {}
        for row in data["results"]:
            grouped.setdefault(row["api_contract"]["callee"], []).append(row)
        return grouped

    def test_http_vs_symmetric_and_erased(self):
        http = ROOT / "std/http/client.kova"
        rows = self.rows(http)["connect_addr"]
        self.assertEqual([(r["slot"], r["api_contract"]["parameter_name"]["value"],
                           r["api_contract"]["parameter_type"]) for r in rows],
                         [(0, "connect_host", "String"), (1, "host_header", "String"), (2, "port", "u16")])
        self.assertIn("distinct roles", str(rows[0]["heuristic_advice"]))
        self.assertIn("client.kova:", rows[1]["api_contract"]["declaration_origin"])
        groups = self.rows()
        for callee in ("unknown", "max"):
            self.assertEqual(len(groups[callee]), 2)
            for row in groups[callee]:
                self.assertEqual(row["heuristic_advice"], [])
                self.assertEqual(row["api_contract"]["parameter_type"], "i64")
        for row in groups["unknown"]:
            self.assertEqual(row["api_contract"]["parameter_name"],
                             {"value": "unknown", "evidence_source": "unknown"})

    def test_contract_and_risk(self):
        groups = self.rows()
        text = self.cli("query", "--calls", "--file", "main.kova").decode()
        self.assertIn("send #0", text)
        self.assertNotIn("borrow", text)
        self.assertIn("swapped roles", str(groups["pair"][0]["heuristic_advice"]))
        self.assertIn("similar parameter names", str(groups["pair"][2]["heuristic_advice"]))
        self.assertIn("boolean flags", str(groups["flags"][0]["heuristic_advice"]))
        self.assertIn("units or dimensions", str(groups["timer"][0]["heuristic_advice"]))
        for row, expected in zip(groups["set"], (b"mut x", b"x")):
            span = row["argument_span"]
            self.assertEqual(self.main.read_bytes()[span["start"]:span["end"]], expected)
        write, snapshot = [r["api_contract"] for r in groups["set"]]
        self.assertEqual(write["passing_mode"], "mut")
        self.assertIn("caller place", write["writeback_site"])
        self.assertEqual(snapshot["passing_mode"], "value")
        self.assertIn("argument evaluation", snapshot["snapshot_point"])
        self.assertEqual(snapshot["writeback_site"], "none")
        self.assertEqual(snapshot["source_usable_after_call"], "yes")
        moved = groups["take"][0]
        self.assertEqual(moved["api_contract"]["passing_mode"], "move")
        self.assertEqual(moved["api_contract"]["source_usable_after_call"], "no")
        self.assertIn("explicit named function", str(moved["heuristic_advice"]))
        self.assertIn("backing storage", groups["read"][0]["api_contract"]["view_invalidation_witness"])
        self.assertIn("api.kova:2", groups["send"][0]["api_contract"]["declaration_origin"])
        self.api.write_text(self.api.read_text().replace("host:", "endpoint:"))
        self.assertEqual(self.rows()["send"][0]["api_contract"]["parameter_name"]["value"], "endpoint")

    def test_captured_string_transfer(self):
        self.main.write_text("""package main
fn take(move text: String) {}
fn main() {
    let shared = "shared"
    let owned = "owned"
    let run = move || {
        take(shared)
        take(shared)
        take(move owned)
        let local = "local"
        take(local)
    }
    run()
}
""")
        self.cli("check", self.main)
        rows = self.rows()["take"]
        self.assertEqual([r["api_contract"]["source_usable_after_call"] for r in rows],
                         ["yes", "yes", "no", "no"])
        for i, row in enumerate(rows):
            contract = row["api_contract"]
            self.assertEqual(contract["passing_mode"], "move")
            self.assertEqual("transfer at" in contract["view_invalidation_witness"], i >= 2)
            self.assertEqual("explicit named function" in str(row["heuristic_advice"]), i >= 2)

    def test_large_value_snapshot_is_not_a_source_borrow(self):
        self.main.write_text("""package main
struct Wide { a: i64, b: i64, c: i64 }
fn update(mut dst: Wide, snapshot: Wide) -> i64 { dst.a = 99; return snapshot.a }
fn main() {
    let mut x = Wide { a: 7, b: 0, c: 0 }
    assert(update(mut x, x) == 7)
    assert(x.a == 99)
}
""")
        self.cli("run", self.main)
        write, value = [row["api_contract"] for row in self.rows()["update"]]
        self.assertEqual(write["passing_mode"], "mut")
        self.assertEqual(value["passing_mode"], "value")
        self.assertIn("argument evaluation", value["snapshot_point"])
        self.assertEqual(value["writeback_site"], "none")
        self.assertEqual(value["source_usable_after_call"], "yes")
        self.assertNotIn("borrow", str(value))

    def test_conflict_and_trait_receiver(self):
        self.main.write_text("""package main
trait Op { fn put(self, count: i64) }
fn test[T: Op](x: T) { x.put(1) }
fn clash(a: []u8, mut owner: String) { owner = "changed" }
fn bug() -> u8 {
    let mut s = "heap_allocated_string_longer_than_23_bytes"
    let b = s.as_bytes()
    clash(b, mut s)
    return b[0]
}
""")
        groups = self.rows()
        self.assertIn("E0712 in enclosing scope", groups["clash"][0]["api_contract"]["view_invalidation_witness"])
        param, = groups["put"]
        self.assertEqual(param["slot"], 0)
        self.assertEqual(param["api_contract"]["parameter_name"]["value"], "count")

    def hints(self):
        uri = {"uri": self.main.as_uri()}
        overlay = SOURCE.replace("active:", "visible:")
        full = {"textDocument": uri, "range": {"start": {"line": 0, "character": 0},
                                              "end": {"line": len(overlay.splitlines()), "character": 0}}}
        session = b"".join([
            lsp_frame("initialize", request_id=1, params={}), lsp_frame("initialized", params={}),
            lsp_frame("textDocument/didOpen", params={"textDocument": dict(uri, version=1, text=overlay,
                                                                          languageId="kova")}),
            lsp_frame("textDocument/inlayHint", request_id=2, params=full),
            lsp_frame("textDocument/inlayHint", request_id=3, params=dict(full, kovaParameterHints="off")),
            lsp_frame("shutdown", request_id=4), lsp_frame("exit")])
        replies = {m["id"]: m["result"] for m in lsp_responses(self.cli("lsp", session=session))
                   if m.get("id") in (2, 3)}
        self.assertFalse(any(h["kind"] == 2 for h in replies[3]))
        hints = {h["label"]: h for h in replies[2] if h["kind"] == 2}
        self.assertIn("boolean flags", hints["#0 visible"]["tooltip"])
        self.assertIn("#0 unknown", hints)
        self.assertTrue(all("textEdits" not in h for h in hints.values()))
        prefix = '    ship("😀", '
        self.assertEqual(hints["#1 header"]["position"],
                         {"line": 19, "character": len(prefix.encode("utf-16-le")) // 2})

    def test_same_package_sibling_lint_parity(self):
        (self.root / "flags.kova").write_text(
            "package main\nfn flags(active: bool, enabled: bool) {}\n", encoding="utf-8", newline="\n")
        self.main.write_text("package main\nfn main() { flags(true, false) }\n", encoding="utf-8", newline="\n")
        rows = self.rows()["flags"]
        expected = []
        for row in rows:
            contract = row["api_contract"]
            self.assertIn("flags.kova:2", contract["declaration_origin"])
            name = contract["parameter_name"]["value"]
            for advice in row["heuristic_advice"]:
                self.assertIn("consecutive boolean flags", advice)
                expected.append((row["argument_span"]["start"], f"flags #{row['slot']} {name}{advice}"))
        self.assertEqual(len(expected), 2)
        result = json.loads(self.cli("lint", self.main, "--preset=agent", "--format=json"))
        actual = [(w["offset"], w["message"]) for w in result["warnings"] if w["code"] == "W1109"]
        self.assertCountEqual(actual, expected)

    def test_editor_lint_and_emission(self):
        def compile_artifact():
            check = self.cli("check", self.main, "--format=json")
            artifact = self.root / "out.cbpir"
            self.cli("build", self.main, "-o", self.root / "app", "--emit-cbpir=" + str(artifact))
            data = artifact.read_bytes()
            artifact.unlink()
            self.assertTrue(data)
            return check, data

        before = compile_artifact()
        self.hints()
        for preset in ("agent", "minimal"):
            result = json.loads(self.cli("lint", self.main, "--preset=" + preset, "--format=json"))
            risks = [w for w in result["warnings"] if w["code"] == "W1109"]
            self.assertEqual(bool(risks), preset == "agent")
            self.assertTrue(all("heuristic" in r["message"] and not r["fixable"] for r in risks))
        self.assertEqual(self.main.read_bytes(), SOURCE.encode())
        self.assertEqual(compile_artifact(), before)


if __name__ == "__main__":
    unittest.main()
