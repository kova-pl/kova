import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Perf4Tests(unittest.TestCase):
    def run_probe(self, name, tmp, *args):
        exe = tmp / name
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_INSTALLED_ROOT=str(ROOT),
                   KOVA_NO_CACHE="1", KOVA_CGU_JOBS="2", KEEL_CGU_COUNT="4")
        for cmd in ([KOVA, "build", HERE / f"{name}.kova", "--self-link", "--opt=0", "-o", exe],
                    [exe, *args]):
            result = subprocess.run(cmd, cwd=ROOT, env=env, timeout=295,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout[-4000:])

    def test_cgu(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_probe("cgu", Path(tmp))

    def test_suspend(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_probe("suspend", Path(tmp))

    def test_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for entry, prefix, result in (("app", "leaf", "1"), ("bad", "fail", "undefined")):
                imports = []
                for i in range(8):
                    name = f"{prefix}{i}"
                    imports.append(f"import demo.{name}")
                    (root / f"{name}.kova").write_text(
                        f"package demo.{name}\npub fn value{i}() -> i64 {{ return {result} }}\n")
                (root / f"{entry}.kova").write_text(
                    f"package demo.{entry}\n" + "\n".join(imports) +
                    "\npub fn run() -> i64 { return value0() }\n")
            self.run_probe("daemon", root, root)


if __name__ == "__main__":
    unittest.main()
