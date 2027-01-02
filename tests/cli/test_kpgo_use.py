"""Exercise v2 site matching through the native object and IR dump paths."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
FIXTURE = ROOT / "tests/pgo/use.kova"


def function(ir, name):
    match = re.search(rf"^define .*?@kova_fn_{name}\(.*? #(\d+).*?\n([\s\S]*?)^}}", ir, re.M)
    attrs = re.search(rf"^attributes #{match[1]} = (.*)$", ir, re.M)
    return match[2], attrs[1].split(), match.start()


class KpgoUse(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kpgo use ")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "input.kova"
        self.source.write_text(FIXTURE.read_text())
        self.profile = self.root / "input.kpgo"
        self.use = f"--pgo-use={self.profile}"
        self.env = dict(os.environ, KOVA_CGU_COUNT="1")

    def invoke(self, *args, ok=True):
        result = subprocess.run(args, cwd=ROOT, env=self.env, timeout=240,
                                capture_output=True, text=True)
        if ok:
            self.assertEqual(result.returncode, 0, (args, result.stderr[-2000:]))
        else:
            self.assertGreater(result.returncode, 0, (args, result.stderr[-2000:]))
            self.assertIn("--pgo-use", result.stderr)

    def build(self, *flags, cache="cache", ok=True):
        output = self.root / ("dump.ll" if "--emit-llvm" in flags else "app")
        self.invoke(KOVA, "build", self.source, *flags, "-o", output,
                    "--global-cache-dir", self.root / cache, ok=ok)
        return output

    def train(self):
        self.invoke(self.build("--obs=train", f"--pgo-profile={self.profile}", cache="train"))
        self.assertTrue(self.profile.is_file())

    def test_ir(self):
        self.train()
        ir = self.build("--emit-llvm", self.use).read_text()
        body, attrs, choose = function(ir, "choose")
        self.assertIn("hot", attrs)
        edges = re.findall(r"br i1 .*?!prof !(\d+)", body)
        self.assertTrue(any(f'!{edge} = !{{!"branch_weights", i32 94, i32 6}}' in ir
                            for edge in edges))
        self.assertIn('!"ProfileSummary"', ir)
        self.assertIn('!{!"ProfileFormat", !"InstrProf"}', ir)
        entry = re.match(r"define .* !prof !(\d+)", ir[choose:])[1]
        self.assertIn(f'!{entry} = !{{!"function_entry_count", i64 100}}', ir)
        self.assertNotIn("@kpgo_", ir)
        self.assertNotIn("!kova.pgo", ir)
        self.assertNotIn("kova_train_hit", ir)
        _, attrs, mix = function(ir, "mix")
        self.assertIn("hot", attrs)
        _, attrs, refill = function(ir, "refill")
        self.assertFalse({"hot", "cold"}.intersection(attrs))
        _, attrs, report = function(ir, "Report")
        self.assertIn("cold", attrs)
        # Placement happens at link time. Lowering preserves CBPIR definitions.
        self.assertLess(refill, choose)
        self.assertLess(choose, report)
        self.assertLess(report, mix)

        # Existing static trap hints and runtime declarations may be cold.
        plain = self.build("--emit-llvm").read_text()
        self.assertNotIn("!prof", function(plain, "choose")[0])
        for name in ("choose", "mix", "refill", "Report"):
            self.assertFalse({"hot", "cold"}.intersection(function(plain, name)[1]))
        self.assertLess(function(plain, "refill")[2], function(plain, "choose")[2])

    def test_temperature_uses_matching_counts_only(self):
        source = self.source.read_text().replace("mix", "refillReport_Err")
        self.source.write_text(source)
        self.train()
        ir = self.build("--emit-llvm", self.use).read_text()
        self.assertIn("hot", function(ir, "refillReport_Err")[1])

        # Keep the symbol but invalidate its structural anchor.
        self.source.write_text(source.replace("x ^ 7", "x ^ 8"))
        ir = self.build("--emit-llvm", self.use).read_text()
        self.assertIn("hot", function(ir, "choose")[1])
        self.assertFalse({"hot", "cold"}.intersection(function(ir, "refillReport_Err")[1]))

    @unittest.skipIf(os.name == "nt", "requires a Unix daemon socket")
    def test_relative_profile_uses_client_directory(self):
        self.train()
        with tempfile.TemporaryDirectory(dir="/tmp") as server:
            sock = str(Path(server) / "daemon.sock")
            (Path(server) / self.profile.name).write_bytes(b"invalid daemon-local profile")
            subprocess.run([KOVA, "daemon", "start", "--socket", sock, "--idle-secs", "60"],
                           cwd=server, env=self.env, check=True, capture_output=True, timeout=240)
            try:
                env = dict(self.env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1", KOVA_DAEMON_SOCK=sock)
                result = subprocess.run(
                    [KOVA, "build", self.source.name, "--emit-llvm", f"--pgo-use={self.profile.name}",
                     "-o", "client.ll", "--global-cache-dir", self.root / "cache"],
                    cwd=self.root, env=env, capture_output=True, text=True, timeout=240)
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])
                self.assertIn("hot", function((self.root / "client.ll").read_text(), "choose")[1])
            finally:
                subprocess.run([KOVA, "daemon", "stop", "--socket", sock], cwd=server,
                               env=self.env, check=True, capture_output=True, timeout=240)

    def test_rejects_bad_profiles_even_on_cache_hits(self):
        self.build(self.use, ok=False)
        self.build("--pgo-use=wrong.txt", ok=False)
        self.build("--obs=train", self.use, ok=False)
        self.train()
        self.invoke(self.build(self.use))
        data = self.profile.read_bytes()
        v1 = b"KPGO\x01\x00\x40\x00" + data[8:]
        for invalid in (b"", b"KPGO", v1, data[:-1], data[:-1] + bytes([data[-1] ^ 1])):
            self.profile.write_bytes(invalid)
            self.build(self.use, ok=False)

    def test_cache_by_content(self):
        def objects():
            return set((self.root / "cache/m22-obj").rglob("*.o"))

        self.train()
        self.invoke(self.build())
        before = objects()
        self.invoke(self.build(self.use))
        after = objects()
        self.assertTrue(after - before)
        self.invoke(self.build(self.use))
        self.assertEqual(objects(), after)
        # Reuse the path with a different valid profile and identical build input.
        source = self.source.read_text()
        self.source.write_text(source.replace("0..100", "0..200"))
        self.train()
        self.source.write_text(source)
        self.invoke(self.build(self.use))
        self.assertTrue(objects() - after)

    @unittest.skipUnless(shutil.which("nm"), "requires nm to inspect CGU definitions")
    def test_hot_definitions_share_one_object(self):
        self.env["KOVA_CGU_COUNT"] = "4"
        functions = "".join(f"@inline(.never)\nfn step{i}(x: i64) -> i64 {{ return x ^ {i} }}\n"
                            for i in range(20))
        calls = "".join(f"    assert(step{i}(0) == {i})\n" for i in range(20))
        hot = " && ".join(f"step{i}(i) >= 0" for i in range(1, 5))
        self.source.write_text(functions + "fn main() {\n" + calls +
                               "    for i in 0..100 { assert(" + hot + ") }\n}\n")
        self.train()
        self.invoke(self.build(self.use))
        ir = self.build("--emit-llvm", self.use).read_text()
        for i in range(1, 5):
            self.assertIn("hot", function(ir, f"step{i}")[1])
        objects = list((self.root / "cache/m22-obj").rglob("*.o"))
        self.assertGreater(len(objects), 1)
        groups = []
        for obj in objects:
            symbols = subprocess.check_output(["nm", obj], text=True, timeout=240)
            groups.append(set(re.findall(r" [Tt] _?kova_fn_step([1-4])$", symbols, re.M)))
        self.assertIn(set("1234"), groups)


if __name__ == "__main__":
    unittest.main()
