"""Exercise the native collector, warm caches and independent Kova reader."""
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

PROGRAM = """fn choose(x: i64) -> i64 {
    if x > 3 { return 9 }
    return 6
}
fn main() {
    for i in 0..8 { assert(choose(i) > 0) }
}
"""


class KpgoTrain(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kpgo train ")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "input.kova"
        self.source.write_text(PROGRAM)
        self.app = self.root / "app"
        self.profile = self.root / "profile.kpgo"
        self.fallback = self.root / "environment.kpgo"
        self.env = dict(os.environ, KOVA_PGO_OUT=str(self.fallback))

    def invoke(self, *args, cwd=ROOT, ok=True):
        result = subprocess.run(args, cwd=cwd, env=self.env, timeout=240,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, (args, result.stderr[-2000:]))
        return result

    def build(self, *args, ok=True):
        return self.invoke(KOVA, "build", self.source, *args, "-o", self.app,
                           "--global-cache-dir", self.root / "cache", ok=ok)

    def test_codec(self):
        self.invoke(KOVA, "build", "tests/pgo/codec.kova", "-o", self.app)
        self.invoke(self.app)

    def test_inline_branch_counters(self):
        self.build("--obs=train", "--emit-llvm")
        ir = self.app.read_text()
        body = re.search(r"^define .*@kova_fn_choose\(.*?\n([\s\S]*?)^}", ir, re.M)[1]
        self.assertIn("br i1", body)
        self.assertIn("load ptr, ptr @kpgo_tls", body)
        self.assertGreaterEqual(len(re.findall(r"add i64 %\w+, 1\b", body)), 2)
        self.assertNotRegex(body, r"call .*@(?:kpgo_|kova_train_)")

    def read_profile(self, path):
        doc = json.loads(self.invoke(KOVA, "pgo", "inspect", path, "--json").stdout)
        self.assertEqual(doc["schema"], "kova.kpgo-inspect.v2")
        self.assertEqual((doc["runs"], doc["dropped"]), (1, 0))
        data = path.read_bytes()
        self.assertEqual(struct.unpack_from("<4sHH", data), (b"KPGO", 2, 160))
        self.assertEqual(struct.unpack_from("<Q", data, 16)[0], len(data))
        nf, ns, runs = struct.unpack_from("<III", data, 24)
        self.assertEqual((nf, ns), (doc["functions"], doc["sites"]))
        pos = 160 + sum(struct.unpack_from("<HH", data, 40)) + runs * 112
        symbols = []
        for _ in range(nf):
            pkg, name = struct.unpack_from("<HH", data, pos + 104)
            pos += 108 + pkg
            symbols.append(data[pos:pos + name].decode())
            pos += name
        rows = []
        for _ in range(ns):
            owner, ordinal, kind, source, quality, size = struct.unpack_from("<IIBBHI", data, pos)
            pos += 48
            if kind in (1, 2, 5):
                counts = struct.unpack_from("<" + "Q" * (size // 8), data, pos)
                rows.append((symbols[owner], ordinal, kind, source, quality, counts))
            pos += size
        return data[112:144], rows

    def check_counts(self, path):
        build, rows = self.read_profile(path)
        choose = [(kind, counts) for sym, _, kind, src, _, counts in rows
                  if sym in ("kova_fn_choose", "kova_fn_app__choose") and src == 1]
        self.assertIn((1, (8,)), choose)
        self.assertIn((2, (4, 4)), choose)
        self.assertTrue(any(kind == 5 and counts == (1, 8, 1)
                            for _, _, kind, _, _, counts in rows))
        return build, rows

    def test_train(self):
        self.build("--obs=train", f"--pgo-profile={self.profile}")
        self.invoke(self.app, cwd=self.root)
        self.assertFalse(self.fallback.exists())
        self.assertNotIn(str(self.root).encode(), self.profile.read_bytes())
        expected = self.check_counts(self.profile)
        self.profile.unlink()
        self.invoke(self.app, cwd=self.root)
        # A new run has its own identity. Catalog, build and counts are stable.
        self.assertEqual(expected, self.check_counts(self.profile))
        self.build("--obs=train")
        self.invoke(self.app, cwd=self.root)
        self.assertEqual(expected, self.check_counts(self.fallback))
        self.fallback.unlink()
        self.build("--obs=train", "-O3")
        self.invoke(self.app, cwd=self.root)
        self.check_counts(self.fallback)
        self.fallback.unlink()
        for mode in ("lite", "off"):
            self.build("--obs=" + mode)
            self.invoke(self.app, cwd=self.root)
            self.assertFalse(self.fallback.exists())
            self.assertNotIn(b"kpgo_start", self.app.read_bytes())

    def test_options(self):
        self.build("--obs=train", "--pgo-profile=bad.txt", ok=False)
        self.build("--obs=lite", f"--pgo-profile={self.profile}", ok=False)
        self.invoke(KOVA, "run", self.source, "--obs=train", f"--pgo-profile={self.profile}")
        self.assertTrue(self.profile.is_file())

    def test_run_rejects_llvm_output(self):
        result = self.invoke(KOVA, "run", self.source, "--obs=train", "--emit-llvm", ok=False)
        self.assertIn("run does not support --emit-llvm", result.stderr)
        self.assertFalse(self.fallback.exists())

    def test_explicit_exit(self):
        self.env["KOVA_STD_DIR"] = str(ROOT / "std")
        self.source.write_text("package app\nimport std.process.{exit}\n" +
                               PROGRAM.rstrip()[:-1] + "    exit(0)\n}\n")
        self.build("--obs=train")
        self.invoke(self.app, cwd=self.root)
        self.check_counts(self.fallback)

    def make_project(self):
        src = self.root / "src"
        src.mkdir()
        (self.root / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        self.source = src / "main.kova"
        self.source.write_text("package app\nimport helper.{value}\n"
                               "fn main() { assert(value() > 0) }\n")
        helper = src / "helper.kova"
        helper.write_text("package helper\npub fn value() -> i64 { return 7 }\n")
        return helper

    def test_imported_body_changes_build_id(self):
        helper = self.make_project()

        def build_id():
            self.build("--obs=train")
            self.invoke(self.app, cwd=self.root)
            build, rows = self.read_profile(self.fallback)
            self.fallback.unlink()
            self.assertTrue(any("helper" in sym and counts == (1,) for sym, *_, counts in rows))
            return build

        original = build_id()
        helper.write_text(helper.read_text().replace("return 7", "return 8"))
        self.assertNotEqual(original, build_id())
        helper.write_text(helper.read_text().replace("return 8", "return 7"))
        self.assertEqual(original, build_id())

    def test_llvm_directory_modes(self):
        helper = self.make_project()
        helper.write_text('package helper\n@no_suspend\nextern "C" fn kova_obs_caller_rva() -> u32\n'
                          'pub fn value() -> i64 { let _ = unsafe { kova_obs_caller_rva() }; return 7 }\n')
        for mode in ("train", "off"):
            with self.subTest(mode=mode):
                directory = self.root / mode
                self.env["KOVA_EMIT_LLVM_DIR"] = str(directory)
                self.build("--emit-llvm", "--obs=" + mode)
                modules = [p.read_text() for p in directory.glob("pkg_*.ll")]
                self.assertGreaterEqual(len(modules), 2)
                ir = "".join(modules)
                self.assertEqual("call i32 @kova_obs_caller_rva(" in ir, mode == "train")
                if mode == "train":
                    self.assertGreaterEqual(sum("load ptr, ptr @kpgo_tls" in m for m in modules), 2)
                    self.assertEqual(ir.count("call i1 @kpgo_start("), 1)
                else:
                    self.assertNotIn("@kpgo_", ir)


if __name__ == "__main__":
    unittest.main()
