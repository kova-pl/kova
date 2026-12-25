"""CLI coverage for native `kova dev` maintenance subcommands."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class NativeKovaDevOpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"KOVA_BIN does not exist: {KOVA_BIN}")

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        self.cache = self.work / "dev-cache"
        self.cache.mkdir()

    def run_dev(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(KOVA_BIN), "dev", *args],
            cwd=self.work,
            env={**os.environ, "KOVA_DEV_CACHE_DIR": str(self.cache), "KOVA_CACHE_DIR": str(self.cache / "cas")},
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )

    def test_status_text_and_json(self) -> None:
        res = self.run_dev("status", "--root", str(self.work), "--cache-dir", str(self.cache), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["cache_dir"], str(self.cache))
        self.assertEqual(doc["compiler"]["state"], "MISS")
        text = self.run_dev("status", "--root", str(self.work), "--cache-dir", str(self.cache))
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("preset ", text.stdout)

    def test_cache_gc_dry_run_and_clean(self) -> None:
        (self.cache / "compiler" / "slot-1").mkdir(parents=True)
        (self.cache / "compiler" / "slot-2").mkdir(parents=True)
        (self.cache / "compiler" / "slot-3").mkdir(parents=True)
        gc = self.run_dev("cache-gc", "--cache-dir", str(self.cache), "--dry-run", "--json")
        self.assertEqual(gc.returncode, 0, gc.stderr)
        self.assertEqual(json.loads(gc.stdout)["status"], "dry-run")

        pruned = self.run_dev("clean", "--cache-dir", str(self.cache), "--keep", "1")
        self.assertEqual(pruned.returncode, 0, pruned.stderr)
        self.assertEqual(len(list((self.cache / "compiler").iterdir())), 1)

        removed = self.run_dev("clean", "--cache-dir", str(self.cache), "--all")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.cache.exists())

    def test_build_dry_run_json(self) -> None:
        res = self.run_dev("build", "--root", str(self.work), "--dry-run", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        doc = json.loads(res.stdout)
        self.assertTrue(doc["dry_run"])
        self.assertTrue(doc["configure"])

    def test_clean_does_not_follow_symlink_dirs(self) -> None:
        outside = self.work / "outside"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("safe", encoding="utf-8")
        link = self.cache / "escape"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unsupported: {exc}")
        removed = self.run_dev("clean", "--cache-dir", str(self.cache), "--all")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.cache.exists())
        self.assertTrue(sentinel.is_file())

    def test_cache_gc_evicts_unreferenced_blob_and_respects_active_lock(self) -> None:
        cas = self.cache / "cas"
        blob = cas / "cas" / "ab" / ("ab" + "0" * 62)
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"x" * 256)
        if os.name != "nt":
            import fcntl
            active = cas / "gc.active"
            active.touch()
            with open(active, "r+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                busy = self.run_dev("cache-gc", "--cache-dir", str(self.cache), "--max-mib", "0", "--json")
                self.assertEqual(busy.returncode, 75, (busy.stdout, busy.stderr))
                self.assertEqual(json.loads(busy.stdout), {"status": "busy", "lock": "gc.active"})
                self.assertTrue(blob.is_file())
        evicted = self.run_dev("cache-gc", "--cache-dir", str(self.cache), "--max-mib", "0", "--json")
        self.assertEqual(evicted.returncode, 0, evicted.stderr)
        payload = json.loads(evicted.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertGreaterEqual(payload["removed_files"], 1)
        self.assertFalse(blob.exists())

    def test_clean_removes_case_variant_path_and_preserves_project_subcommand(self) -> None:
        nested = self.work / "mycache" / "sub"
        nested.mkdir(parents=True)
        (nested / "file.txt").write_text("data", encoding="utf-8")
        target = self.work / ("MyCache" if (self.work / "MyCache").exists() else "mycache")
        removed = self.run_dev("clean", "--cache-dir", str(target), "--all")
        self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
        self.assertFalse((self.work / "mycache").exists())

        # Local kova.toml project named `status` must route to watch mode, not `dev status`.
        proj = self.work / "status"
        proj.mkdir()
        (proj / "kova.toml").write_text("[package]\nname = \"status\"\n", encoding="utf-8")
        res = self.run_dev("status", "--help")
        self.assertIn("Usage: kova dev <entry.kova|project>", res.stdout)

    def test_dev_test_invoked_via_bare_path_binary(self) -> None:
        proj = self.work / "proj"
        (proj / "tests" / "conformance").mkdir(parents=True)
        (proj / "tests" / "conformance" / "ok_test.kova").write_text(
            "@test\nfn ok() -> void {}\n", encoding="utf-8",
        )
        env = {
            **os.environ,
            "PATH": str(KOVA_BIN.parent) + os.pathsep + os.environ.get("PATH", ""),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
        }
        res = subprocess.run(
            ["kova", "dev", "test", "--no-build", "--suite", "kova", "--root", str(proj), "--parallel", "1"],
            cwd=proj,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("1 passed, 0 failed", res.stdout)

        # Also verify invocation through a symlinked `kova` binary on PATH (e.g. Homebrew).
        sym_dir = self.work / "symbin"
        sym_dir.mkdir()
        sym_kova = sym_dir / KOVA_BIN.name
        try:
            os.symlink(KOVA_BIN, sym_kova)
        except OSError:
            return
        sym_env = {**env, "PATH": str(sym_dir) + os.pathsep + os.environ.get("PATH", "")}
        sym_res = subprocess.run(
            ["kova", "dev", "test", "--no-build", "--suite", "kova", "--root", str(proj), "--parallel", "1"],
            cwd=proj,
            env=sym_env,
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(sym_res.returncode, 0, sym_res.stdout + sym_res.stderr)
        self.assertIn("1 passed, 0 failed", sym_res.stdout)


if __name__ == "__main__":
    unittest.main()
