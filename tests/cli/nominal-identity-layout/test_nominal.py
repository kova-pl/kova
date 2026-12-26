import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
KOVA = os.environ.get("KOVA_BIN", "kova")


class NominalIdentity(unittest.TestCase):
    def compile_fixture(self, fixture, command):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
            package = root / "src" / "ids"
            package.mkdir(parents=True)
            shutil.copyfile(HERE / "ids.kova", package / "ids.kova")
            shutil.copyfile(HERE / fixture, root / "src" / "main.kova")
            return subprocess.run(
                [KOVA, command, str(root)], capture_output=True, text=True,
                env={**os.environ, "KOVA_NO_CACHE": "1"}, timeout=60,
            )

    def test_identity(self):
        result = self.compile_fixture("positive.kova", "run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("nominal-ok", result.stdout)

    def test_layout(self):
        result = self.compile_fixture("layout.kova", "run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        values = list(map(int, result.stdout.split()))
        self.assertEqual(len(values), 8)
        layout = dict(zip(("i64", "UserId", "OrderId", "RegularId"), zip(values[::2], values[1::2])))
        print("Observed target (size, alignment), not an ABI guarantee:", layout)
        self.assertTrue(all(value > 0 for value in values))
        for name in ("UserId", "OrderId"):
            self.assertEqual(layout[name], layout["i64"], name)

    def test_rejections(self):
        user = "`app.ids.UserId`"
        order = "`app.ids.OrderId`"
        cases = {
            "arithmetic": f"binary operator operand type mismatch: {user} vs `i64`",
            "assignment": f"`let` initializer type mismatch: expected {user}, got {order}",
            "container": f"argument 1 of method `push` expects {user}, got {order}",
            "generic": f"argument 1 of `identity` expects {user}, got {order}",
            "parameter": f"argument 1 of `read_user` expects {user}, got {order}",
            "raw": f"argument 1 of `read_user` expects {user}, got `i64`",
            "return": f"return type mismatch: expected {user}, got {order}",
            "unwrap": f"return type mismatch: expected `i64`, got {user}",
        }
        for case, expected in cases.items():
            with self.subTest(case=case):
                result = self.compile_fixture(f"negative/{case}.kova", "check")
                diagnostics = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"[E0202] {expected}", diagnostics)
                print(case, diagnostics.strip())
