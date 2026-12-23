"""Exercise the native collector, warm caches and independent Kova reader."""
import json
import os
from pathlib import Path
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

    def test_train(self):
        verify = self.root / "verify"
        self.invoke(KOVA, "build", "tests/pgo/verify.kova", "-o", verify)
        self.build("--obs=train", f"--pgo-profile={self.profile}")
        self.invoke(self.app, cwd=self.root)
        self.assertFalse(self.fallback.exists())
        self.invoke(verify, cwd=self.root)
        data = self.profile.read_bytes()
        self.assertEqual(struct.unpack_from("<4sHHIIQ", data),
                         (b"KPGO", 1, 64, 0, 1, len(data) - 64))
        self.assertEqual(data[56:64], bytes(8))
        doc = json.loads(data[64:])
        self.assertEqual(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode(),
                         data[64:])
        self.assertNotIn(str(self.root).encode(), data)
        self.assertEqual(doc["split"], "train")
        rows = [(doc["sites"][r["site_index"]]["site_kind"], int(r["sampled_calls"]),
                 int(r["attributed_cost"])) for r in doc["generic_rows"]]
        self.assertIn(("function", 8, 8), rows)
        self.assertIn(("generic", 8, 4), rows)
        self.profile.unlink()
        self.invoke(self.app, cwd=self.root)
        self.assertEqual(data, self.profile.read_bytes())
        self.build("--obs=train")
        self.invoke(self.app, cwd=self.root)
        self.assertEqual(data, self.fallback.read_bytes())
        self.fallback.unlink()
        self.build("--obs=train", "-O3")
        self.invoke(self.app, cwd=self.root)
        self.fallback.replace(self.profile)
        self.invoke(verify, cwd=self.root)
        for mode in ("lite", "off"):
            self.build("--obs=" + mode)
            self.invoke(self.app, cwd=self.root)
            self.assertFalse(self.fallback.exists())
            self.assertNotIn(b"kova_train_hit", self.app.read_bytes())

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
        doc = json.loads(self.fallback.read_bytes()[64:])
        self.assertIn(("8", "4"), [(r["sampled_calls"], r["attributed_cost"])
                                   for r in doc["generic_rows"]])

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
            doc = json.loads(self.fallback.read_bytes()[64:])
            self.fallback.unlink()
            self.assertIn("helper", {s["anchor"]["pkg_path"] for s in doc["sites"]})
            return doc["build_id"]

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
                self.assertEqual(len(modules), 2)
                ir = "".join(modules)
                self.assertEqual("call i32 @kova_obs_caller_rva(" in ir, mode == "train")
                if mode == "train":
                    self.assertTrue(all("call void @kova_train_hit(" in m for m in modules))
                    self.assertEqual(ir.count("call void @kova_train_register("), 1)
                else:
                    self.assertNotIn("kova_train_", ir)
