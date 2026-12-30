"""CLI regression tests for `kova dev` numeric bounds and clean --all path guards."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class DriverDevOpsBoundsAndRootsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"KOVA_BIN does not exist: {KOVA_BIN}")

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="kova-dev-ops-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()

    def run_dev(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(KOVA_BIN), "dev", *args],
            cwd=self.tmp,
            env=env or os.environ.copy(),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )

    def test_numeric_bounds_return_usage_error_without_trap(self) -> None:
        cases = [
            (("cache-gc", "--max-mib", "8796093022208", "--dry-run"), "kova dev cache-gc: invalid --max-mib value\n"),
            (("cache-gc", "--max-mib", "18446744073709551615", "--dry-run"), "kova dev cache-gc: invalid --max-mib value\n"),
            (("clean", "--cache-dir", str(self.tmp / "cache"), "--keep", "9223372036854775808"), "kova dev clean: invalid --keep value\n"),
            (("clean", "--cache-dir", str(self.tmp / "cache"), "--keep", "0"), "kova dev clean: invalid --keep value\n"),
            (("test", "--parallel", "9223372036854775808", "--no-build"), "kova dev test: invalid --parallel\n"),
            (("test", "--timeout", "9223372037", "--no-build"), "kova dev test: invalid --timeout\n"),
            (("test", "--timeout", "9223372036854775", "--no-build"), "kova dev test: invalid --timeout\n"),
            (("test", "--timeout", "9223372036854775808", "--no-build"), "kova dev test: invalid --timeout\n"),
        ]
        for args, expected_err in cases:
            with self.subTest(args=args):
                res = self.run_dev(*args)
                self.assertEqual(res.returncode, 2, f"args={args} rc={res.returncode} stderr={res.stderr!r}")
                self.assertEqual(res.stderr, expected_err)

    def test_max_mib_upper_boundary_succeeds_without_overflow(self) -> None:
        res = self.run_dev(
            "cache-gc", "--cache-dir", str(self.tmp / "empty-cas"),
            "--max-mib", "8796093022207", "--dry-run", "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["budget_bytes"], 9223372036853727232)

    def test_clean_all_refuses_home_with_trailing_slash_and_root(self) -> None:
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        sentinel = fake_home / "keep.txt"
        sentinel.write_text("do not delete", encoding="utf-8")

        env = os.environ.copy()
        env["HOME"] = str(fake_home) + "/"
        env.pop("USERPROFILE", None)

        res = self.run_dev("clean", "--all", "--cache-dir", str(fake_home), env=env)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("refusing to remove", res.stderr)
        self.assertTrue(sentinel.is_file(), "home directory sentinel must not be deleted")

        root_res = self.run_dev("clean", "--all", "--cache-dir", "/")
        self.assertEqual(root_res.returncode, 1, root_res.stdout + root_res.stderr)
        self.assertIn("refusing to remove", root_res.stderr)


    def test_verify_rejects_filesystem_root_wildcard(self) -> None:
        res = subprocess.run(
            [str(KOVA_BIN), "verify", "/..."],
            cwd=self.tmp,
            env=os.environ.copy(),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn(
            "cannot enumerate filesystem root with the current directory ABI",
            res.stderr,
        )

if __name__ == "__main__":
    unittest.main()
