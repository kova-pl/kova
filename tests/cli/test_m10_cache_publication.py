"""Separate compiler processes must agree even when local records are torn."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Publication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-cache-publication-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.cache = self.work / "cache"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        self.env.update(KEEL_GLOBAL_CACHE_DIR=str(self.cache), KEEL_SOURCE_ROOT=str(ROOT),
                        KEEL_INSTALLED_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                        KEEL_STD_DIR=str(ROOT / "std"), KEEL_CGU_COUNT="4", KEEL_CGU_JOBS="1",
                        KEEL_CGU_CACHE="1", KEEL_FRONTEND_CACHE="1", KEEL_NOOP_FASTPATH="0",
                        KEEL_CORO_MODE="stackful", KOVA_CACHE_GC_INTERVAL_SECONDS="disabled")

    def project(self, name, value):
        root = self.work / name
        (root / "src").mkdir(parents=True, exist_ok=True)
        (root / "mod.kova").write_text('Mod { name: "sample", }\n')
        helpers = "".join(f"fn value{i}() -> i64 {{ return {i} }}\n" for i in range(32))
        (root / "src/main.kova").write_text(
            f"package sample\nfn main() -> i64 {{ return {value} + value0() }}\n" + helpers)
        return root

    def build(self, root, expected, *, disabled=False):
        env = self.env.copy()
        if disabled:
            env.update(KEEL_NO_CACHE="1", KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0")
        exe = root / ("program.exe" if os.name == "nt" else "program")
        exe.unlink(missing_ok=True)
        result = subprocess.run([KOVA, "build", root, "-o", exe, "--timings", "--format=json"],
                                cwd=root, env=env, text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        run = subprocess.run([exe], env=env, cwd=root, capture_output=True, timeout=15)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (expected, b"", b""), report)
        return report

    def manifest(self, path):
        header, body = path.read_bytes().split(b"\n", 1)
        rel = path.relative_to(self.cache).as_posix().encode()
        checksum = hashlib.sha256(rel + b"\n" + body).hexdigest().encode()
        self.assertEqual(header.split(b"\t"), [b"keel.cache.v2", str(len(body)).encode(), checksum])
        return json.loads(body)

    def test_concurrent_publish_repair_and_relocate(self):
        # Keep each local directory independent, sharing only the global CAS.
        roots = [self.project(f"worktree{i}", 42) for i in range(3)]
        cold = self.build(self.project("reference", 42), 42, disabled=True)
        self.assertEqual((cold["frontend_whole_hits"], cold["cgu_hits"]), (0, 0))
        with ThreadPoolExecutor(max_workers=len(roots)) as pool:
            reports = list(pool.map(self.build, roots, [42] * len(roots)))
            moved = self.project("mirror", 42)
            warm = self.build(moved, 42)
            total = warm["cgu_total"]
            self.assertGreater(total, 1, warm)
            self.assertEqual((warm["frontend_whole_hits"], warm["cgu_hits"]), (1, total))
            self.assertTrue(all(row["cgu_total"] == total for row in reports))
            [entry] = (self.cache / "frontend-v1/entries").glob("*/*.json")
            digest = self.manifest(entry)["kir"]
            snapshot = self.cache / "frontend-v1/kir" / digest[:2] / f"{digest}.kbir"
            original = snapshot.read_bytes()
            snapshot.chmod(0o600)
            snapshot.write_bytes(original[:10])
            # Corrupt just one payload but keep the index and object size.
            objects = sorted((self.cache / "cas").glob("*/cgu-*.o"))
            self.assertEqual(len(objects), total)
            obj = objects[0]
            data = obj.read_bytes()
            obj.chmod(0o600)
            obj.write_bytes(bytes([data[0] ^ 1]) + data[1:])
            repaired = list(pool.map(self.build, roots, [42] * len(roots)))
        self.assertTrue(any(r["frontend_invalidations"] for r in repaired), repaired)
        self.assertTrue(any(r["cgu_misses"] for r in repaired), repaired)
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertEqual(obj.read_bytes(), data)
        final = self.build(moved, 42)
        self.assertEqual((final["frontend_whole_hits"], final["cgu_hits"]), (1, total))

    def test_project_memo_binds_file_stamp_to_content(self):
        self.env["KEEL_CACHE_ACCEL"] = "1"
        root = self.project("memo", 41)
        self.build(root, 41)
        source = root / "src/main.kova"
        old = hashlib.sha256(source.read_bytes()).hexdigest().encode()
        self.project("memo", 42)
        self.build(root, 42)
        expected = hashlib.sha256(source.read_bytes()).hexdigest().encode()
        [memo] = [row for row in (root / ".kova-cache/input-digests-v1").glob("*")
                  if row.read_bytes().endswith(expected)]
        original = memo.read_bytes()
        memo.write_bytes(original[:-64] + old)
        self.assertEqual(self.build(root, 42)["frontend_whole_hits"], 1)
        self.assertEqual(memo.read_bytes(), original)

    def test_unframed_manifest_cannot_redirect_a_valid_snapshot(self):
        self.build(self.project("first", 41), 41)
        entries = self.cache / "frontend-v1/entries"
        [original] = entries.glob("*/*.json")
        previous = self.manifest(original)
        root = self.project("second", 42)
        self.build(root, 42, disabled=True)
        self.build(root, 42)
        [entry] = set(entries.glob("*/*.json")) - {original}
        current = self.manifest(entry)
        self.assertNotEqual(current["kir"], previous["kir"])
        wrong = json.dumps(dict(current, kir=previous["kir"])).encode()
        saved = entry.read_bytes()
        for damage in (wrong, saved.replace(b"cache.v2", b"cache.v9"), saved[:-1]):
            entry.chmod(0o600)
            entry.write_bytes(damage)
            report = self.build(root, 42)
            self.assertEqual((report["frontend_whole_hits"], report["frontend_invalidations"]), (0, 1))
            self.assertEqual(self.manifest(entry)["kir"], current["kir"])
            self.assertEqual(self.build(root, 42)["frontend_whole_hits"], 1)


if __name__ == "__main__":
    unittest.main()
