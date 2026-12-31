"""Build Kova harnesses and exercise the compiler's real CBPIR producer."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Slice(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("KOVA_TEST_TMPDIR"))
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)

    def invoke(self, *args, cgus=1):
        result = subprocess.run(
            args, cwd=self.work, capture_output=True, timeout=270,
            env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_CGU_JOBS="2", KOVA_CGU_COUNT=str(cgus)),
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-4000:])
        return result.stdout.strip()

    def harness(self, name):
        exe = self.work / name
        self.invoke(KOVA, "build", "--opt=0", HERE / f"{name}.kova", "-o", exe)
        return exe

    def test_modules(self):
        for name in ("catalog", "codec", "merge", "clustering"):
            with self.subTest(name=name):
                output = self.invoke(self.harness(name))
                if name == "merge":
                    self.assertEqual(output, (HERE / "bridge.kpgo.hex").read_bytes().strip())

    def test_emitted(self):
        exe = self.harness("emitted")
        src = (ROOT / "tests/pgo/use.kova").read_text()
        self.assertIn("x ^ 7", src)

        def digest(text, n, *flags):
            (self.work / "input.kova").write_text(text)
            self.invoke(KOVA, "build", "input.kova", *flags, "--emit-cbpir", "input.pir", "-o", "app", cgus=n)
            return self.invoke(exe)

        reference = digest(src, 1)
        self.assertEqual(len(reference), 64)
        self.assertEqual(digest(src, 1, "--release-symbols=none"),
                         digest(src, 1, "--release-symbols=line-tables"))
        for n in (2, 8, 32):
            self.assertEqual(reference, digest("// shifted debug spans\n\n" + src, n))
        self.assertNotEqual(reference, digest(src.replace("x ^ 7", "x ^ 8"), 1))

        concat = src.replace("fn main() {", 'fn join(x: String) -> String { return x + "right" }\n'
                             'fn main() { println(join("left"))')
        self.assertNotEqual(digest(concat, 1), digest(concat.replace('"right"', '"other"'), 1))
        nested = concat.replace('x + "right"', 'x + (x + "right")')
        self.assertNotEqual(digest(nested, 1), digest(nested.replace('"right"', '"other"'), 1))

        globals_src = "@thread_local\nlet mut left: i64 = 0\n@thread_local\nlet mut right: i64 = 0\n" + src
        for op in ("=", "+="):
            write = globals_src.replace("fn main() {", f"fn main() {{ left {op} 1\n")
            self.assertNotEqual(digest(write, 1), digest(write.replace(f"left {op}", f"right {op}"), 1))


if __name__ == "__main__":
    unittest.main()
