"""Live HIR construction evidence and compiler diagnostics, including failed checks."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


BIN = Path(os.environ["KOVA_BIN"]).resolve()
DOMAIN = """package app.domain
pub struct Item {
    pub z: i64,
    hidden: i64 = 634192,
    pub a: i64,
    pub b: i64 = 17,
}
impl Item {
    pub fn new(n: i64) -> Item { return Item { z: n, a: n } }
}
"""
MAIN = """package app.main
import domain.{Item}
fn probe() {
    let _ = Item { typo: 1 }
    let _ = Item { z: 2, hidden: 3, a: 1 }
    let _ = Item { z: 4, ..Item.new(1) }
}
"""


class Project(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n', encoding="utf-8")
        self.provider = self.root / "src/domain/lib.kova"
        self.provider.parent.mkdir(parents=True)
        self.provider.write_text(DOMAIN, encoding="utf-8")
        self.source = self.root / "src/main.kova"
        self.source.write_text(MAIN, encoding="utf-8")

    def invoke(self, *args, status=0, cold=False, hints=True, redact=False):
        result = subprocess.run(
            [BIN, *args], cwd=self.root, text=True, capture_output=True, timeout=120,
            env=dict(os.environ, KOVA_NO_CACHE="1" if cold else "0",
                     KEEL_FRONTEND_CACHE="0" if cold else "1", KOVA_SUGGESTIONS="1" if hints else "0"), encoding="utf-8",
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        self.assertNotIn("634192", result.stdout + result.stderr)
        if redact:
            self.assertNotIn("hidden", result.stdout + result.stderr)
        return result.stdout

    def query(self, name, **opts):
        data = json.loads(self.invoke("query", name, "--file", self.source, "--json", **opts))
        row, = data["results"]
        return row

    def check(self, **opts):
        data = json.loads(self.invoke("check", self.source, "--format=json", status=1, **opts))
        return [d for t in data["targets"] for d in t["diagnostics"] if d["severity"] == "error"]


class Origins(Project):
    def test_nested_same_type_issues_have_one_owner(self):
        self.source.write_text("""package app.main
struct Foo { a: i64, b: i64 }
fn helper(x: Foo) -> i64 { return x.a }
fn probe() { let _ = Foo { a: helper(Foo { b: 2 }), b: 1 } }
""", encoding="utf-8")
        sites = self.query("Foo")["construction"]["sites"]
        outer, inner = sorted(sites, key=lambda s: len(s["missing_fields"]))
        self.assertEqual(outer["missing_fields"], [])
        self.assertEqual(outer["issues"], [])
        self.assertEqual(inner["missing_fields"], ["a"])
        self.assertEqual(inner["issues"], [{"operation": "a", "reason": "missing_field"}])

    def test_typed_sites_and_text(self):
        self.source.write_text("""package app.main
import std.derive.{Default, Codec}
import std.io.{WriteBuf}
@derive(Default, Codec)
struct Record { pub z: i64, pub a: i64 = 8 }
fn probe(dst: []mut u8) {
    let base = Record { z: 1 }
    let _ = Record { a: 4, ..base }
    let _ = Record.default()
    let _ = Record.decode_json("{}")
    let _ = WriteBuf.scratch(dst)
}
""", encoding="utf-8")
        self.invoke("check", self.source)
        for name, expected in (
            ("Record", [["direct_literal", "field_default"], ["spread", "direct_literal"],
                        ["derive_default"] * 2, ["codec"] * 2]),
            ("WriteBuf", [["manager_constructor"]]),
        ):
            sites = self.query(name)["construction"]["sites"]
            text = self.invoke("query", name, "--file", self.source)
            self.assertEqual(len(sites), len(expected))
            for site, origins in zip(sites, expected):
                actual = [f["construction_origin"] for f in site["fields"]]
                if name == "WriteBuf":
                    self.assertTrue(actual)
                    self.assertEqual(set(actual), set(origins))
                else:
                    self.assertEqual(actual, origins)
                    self.assertEqual([f["location"]["line"] for f in site["fields"]], [5, 5])
                for value in origins:
                    self.assertIn(value, text)
            if name == "Record":
                self.assertEqual(sites[1]["spread"]["base"], "base")
                self.assertEqual(sites[1]["spread"]["location"]["line"], 8)
                self.assertIn("..base", text)

    def test_manager_operation_denials(self):
        for receiver, operation in (("dyn MemManager", "MemManager.reset"), ("PoolMgr", "PoolMgr.reset")):
            with self.subTest(receiver=receiver):
                self.source.write_text("package app.main\nimport std.mem.{MemManager, PoolMgr}\n"
                                       f"fn probe(m: {receiver}) -> void {{ m.reset() }}\n", encoding="utf-8")
                error, = [d for d in self.check() if d["code"] == "E0223"]
                rejection, = [d for d in self.query("probe")["construction_rejections"] if d["code"] == "E0223"]
                for d in (error, rejection):
                    self.assertEqual(d["operation"], operation)
                    self.assertEqual(d["reason"], "missing_protection")
                at = error["definition"]
                self.assertEqual(at, rejection["definition"]["location"])
                lines = Path(at["file"]).read_text(encoding="utf-8").splitlines()
                self.assertIn("fn reset(", lines[at["line"] - 1])
                self.assertIn(operation.split(".")[0], next(line for line in reversed(lines[:at["line"]])
                                                            if line.startswith(("impl ", "pub trait "))))

    def test_trust_and_lint_independence(self):
        src = """package app.main
import std.derive.{Default}
@invariant(self.n > 0)
@derive(Default)
struct Positive { n: i64 }
fn raw(x: MaybeUninit[i64]) -> i64 { return x.assume_init() }
"""
        self.source.write_text(src, encoding="utf-8")
        errors = self.check()
        expected = {"checked_constructor_required", "missing_protection", "restricted_operation"}
        self.assertEqual({d["reason"] for d in errors}, expected)
        for d in errors:
            self.assertIn("definition", d)
            self.assertNotIn("unsafe", d["hint"])
            self.assertNotIn("@manager", d["hint"])
        raw = self.query("raw")["construction_rejections"]
        self.assertEqual({d["reason"] for d in raw}, expected - {"checked_constructor_required"})
        self.assertEqual({d["operation"] for d in raw}, {"MaybeUninit.assume_init"})
        denied, = [d for d in raw if d["code"] == "E0223"]
        self.assertEqual(denied["definition"]["location"]["line"], 6)
        self.assertIn("restricted_operation", self.invoke("query", "raw", "--file", self.source))
        self.assertTrue(self.query("Positive")["construction"]["requires_checked_constructor"])
        self.source.write_text(src.replace("fn raw", "@allow(W0960, W0961)\nfn raw"), encoding="utf-8")
        quiet = self.check(hints=False)
        self.assertFalse(any(d.get("hint") for d in quiet))
        def core(items):
            return [(d["code"], d["reason"], d["operation"], d["message"]) for d in items]
        self.assertEqual(core(errors), core(quiet))


class Imported(Project):
    def test_cached_provider_field_definition(self):
        src = "package app.main\nimport domain.{Item}\nfn probe() { let _ = Item { z: 1, a: 2 } }\n"
        self.source.write_text(src, encoding="utf-8")
        self.invoke("check", self.source, "--format=json")
        self.source.write_text(src.replace(", a: 2", ""), encoding="utf-8")
        warm, = self.check()
        cold, = self.check(cold=True)
        self.assertEqual(warm["operation"], "a")
        self.assertEqual(warm["definition"], cold["definition"])
        self.assertEqual(Path(warm["definition"]["file"]).name, "lib.kova")
        self.assertEqual(warm["definition"]["line"], 5)
        self.assertGreater(warm["definition"]["col"], 0)

    def test_imported_function_definitions(self):
        expected = self.check(cold=True)
        actual = self.query("probe")["construction_rejections"]
        self.assertEqual([d["definition"]["location"] for d in actual],
                         [d["definition"] for d in expected])
        self.assertEqual([d["definition"]["location"]["line"] for d in actual
                          if d["reason"] == "missing_field"], [3, 5])

    def test_implicit_private_spread_is_redacted(self):
        self.source.write_text("""package app.main
import domain.{Item}
fn probe() { let _ = Item { z: 4, ..Item.new(1) } }
""", encoding="utf-8")
        error, = self.check(redact=True)
        self.assertEqual(error["reason"], "inaccessible_field")
        self.invoke("check", self.source, status=1, redact=True)
        rejection, = self.query("probe", redact=True)["construction_rejections"]
        self.assertEqual(rejection["operation"], "spread")

    def test_visibility_and_order(self):
        row = self.query("Item")
        self.assertNotIn("hidden", json.dumps(row))
        first, private, update = row["construction"]["sites"]
        self.assertEqual(first["missing_fields"], ["z", "a"])
        self.assertEqual([d["reason"] for d in first["issues"]],
                         ["unknown_field", "missing_field", "missing_field"])
        self.assertEqual(first["suggestions"], ["call app.domain.Item.new"])
        for site in (private, update):
            self.assertEqual(site["issues"][0]["reason"], "inaccessible_field")
            self.assertEqual(site["suggestions"], first["suggestions"])
        self.assertFalse(any(s["suggestions"] for s in self.query("Item", hints=False)["construction"]["sites"]))
        errors = self.check()
        self.assertEqual([d["reason"] for d in errors],
                         ["unknown_field", "missing_field", "missing_field", "inaccessible_field", "inaccessible_field"])
        self.assertEqual([d["operation"] for d in errors[1:3]], ["z", "a"])
        self.assertEqual([d["definition"]["line"] for d in errors[1:3]], [3, 5])
        self.assertNotIn("hidden", self.invoke("query", "Item", "--file", self.source))

    def test_imported_default_invalidation(self):
        self.source.write_text(MAIN.split("    let _ = Item { z:")[0] + "}\n", encoding="utf-8")

        def workspace():
            data = json.loads(self.invoke("query", "Item", "--workspace", "--semantic", "--json"))
            self.assertNotIn("hidden", json.dumps(data["construction"]))
            fields = data["construction"]["public_fields"]
            self.assertEqual([f["field"] for f in fields], ["z", "a", "b"])
            self.assertEqual(fields[-1]["location"]["file"], "src/domain/lib.kova")
            return fields[-1]

        def snapshot(cold):
            site, = self.query("Item", cold=cold)["construction"]["sites"]
            return site, self.check(cold=cold)

        def stable():
            warm = snapshot(False)
            self.assertEqual(warm, snapshot(False))
            self.assertEqual(warm, snapshot(True))
            return warm

        initial, before = stable()
        self.assertEqual(workspace()["default_digest"], initial["fields"][-1]["default_digest"])
        self.provider.write_text(DOMAIN.replace("= 17", "= 19"), encoding="utf-8")
        changed, after = stable()
        self.assertEqual(workspace()["default_digest"], changed["fields"][-1]["default_digest"])
        self.assertNotEqual(initial["fields"][-1]["default_digest"], changed["fields"][-1]["default_digest"])
        self.assertEqual(before, after)
        self.provider.write_text(DOMAIN.replace(" = 17", "").replace("a: n }", "a: n, b: n }"), encoding="utf-8")
        removed, errors = stable()
        self.assertNotIn("default_digest", workspace())
        self.assertEqual(removed["missing_fields"], ["z", "a", "b"])
        self.assertEqual([d["operation"] for d in errors if d["reason"] == "missing_field"], ["z", "a", "b"])
        self.provider.write_text(DOMAIN, encoding="utf-8")
        self.assertEqual(stable(), (initial, before))


if __name__ == "__main__":
    unittest.main()
