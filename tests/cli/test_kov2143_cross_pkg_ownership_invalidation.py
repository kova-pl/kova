import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class Ownership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "mod.kova").write_text('Mod { name: "ownership", paths: ["src"] }\n')
        self.lib = self.root / "src" / "tokens" / "tokens.kova"
        self.lib.parent.mkdir(parents=True)
        self.main = self.root / "src" / "main.kova"
        self.main.write_text("package main\nimport tokens.{Token}\n"
                             "fn duplicate(t: Token) -> Token { return t }\nfn main() {}\n")

    def check(self, path, *args, error=None):
        cmd = [os.environ["KOVA_BIN"], "check", str(path), *args]
        p = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True)
        details = p.stderr + p.stdout
        if error:
            self.assertNotEqual(p.returncode, 0, details)
            self.assertIn(error, details)
        else:
            self.assertEqual(p.returncode, 0, details)
        return p.stdout

    def emit(self, body):
        self.lib.write_text("package tokens\n" + body + "\n")
        return json.loads(self.check(self.lib, "--emit-bmeta"))

    def test_layout_and_capabilities(self):
        a, b = [self.emit(f"pub struct Token {{ data: [{n}]u8 }}")["summary"]
                for n in (16, 256)]
        self.assertIn("facts_v5", a)
        x, y = [s["ownership"]["types"][0] for s in (a, b)]
        self.assertEqual((x["copy_cap"], x["passing_mode"]), (1, 1))
        self.assertEqual(x["semantic_digest"], y["semantic_digest"])
        self.assertNotEqual(x["layout_digest"], y["layout_digest"])
        c = self.emit("@derive(Clone)\npub struct Token { pub n: i64 }")
        self.assertGreater(c["summary"]["ownership"]["types"][0]["clone_kind"], 0)

    def test_drop_and_sorted_rows(self):
        data = self.emit("pub struct Token { pub fd: i64 }\n"
                         "impl Drop for Token { fn drop(mut self) -> void { let _ = self.fd } }\n"
                         "pub struct First { pub x: i64 }")
        rows = data["summary"]["ownership"]["types"]
        self.assertEqual([r["defining_symbol"] for r in rows], ["First", "Token"])
        self.assertTrue(rows[1]["has_top_level_drop"])
        self.assertEqual(rows[1]["copy_cap"], 2)

    def test_warm_dependency_and_bodyless(self):
        cache = "--global-cache-dir=" + str(self.root / "cache")
        self.emit("pub struct Token { data: i64 }")
        self.check(self.main, cache)
        data = self.emit("@unique\nstruct Handle { n: i64 }\npub struct Token { data: Handle }")
        row = data["summary"]["ownership"]["types"][0]
        self.assertEqual((row["copy_cap"], row["passing_mode"]), (2, 2))
        self.assertTrue(row["has_hidden_non_copy"])
        self.check(self.main, cache, error="E0713")
        meta = self.main.with_name("tokens.bmeta")
        self.lib.unlink()
        meta.write_text(json.dumps(data))
        self.check(self.main, error="E0713")
        data["summary"]["ownership"]["semantic_fingerprint"] = "stale"
        meta.write_text(json.dumps(data))
        self.check(self.main, error="KFCT0005")
        del data["summary"]["ownership"]
        meta.write_text(json.dumps(data))
        self.check(self.main, error="KFCT0005")


if __name__ == "__main__":
    unittest.main()
