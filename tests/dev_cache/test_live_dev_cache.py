"""Exercise dev-cache behavior through the public compiler commands."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KEELC_BIN", ROOT / "build/kova")).resolve()


class LiveDevCache(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.source = self.work / "main.keel"
        self.source.write_text("fn main() -> i64 { return 0 }\n")

    def invoke(self, *args, status=0, **overrides):
        env = {**os.environ, "KOVA_COMPILER_DEV": "", "KOVA_DEV_CACHE_MAX_BYTES": "",
               "KEEL_GLOBAL_CACHE_DIR": str(self.work / "global"),
               "KEEL_CACHE_DIR": str(self.work / "frontend"), **overrides}
        result = subprocess.run([str(COMPILER), *args], cwd=self.work, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_cli_mode_overrides_environment(self):
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="invalid")
        self.assertIn("invalid --compiler-dev mode", result.stderr)
        self.invoke("check", self.source.name, "--compiler-dev=off", KOVA_COMPILER_DEV="invalid")
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="canary",
                             KOVA_DEV_CACHE_MAX_BYTES="1")
        self.assertIn("below 64 MiB", result.stderr)
        self.invoke("build", self.source.name, "--compiler-dev=on", "--dev-cache-max-bytes=67108864")

    def test_compile_baseline_reports_measured_wall_time(self):
        result = self.invoke("build", self.source.name, "--timings", "--json")
        timing = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(timing["baseline"], {
            "schema_version": 1, "trajectory": "compile", "reason": "NOT_RECORDED",
            "wall_ns": timing["total_wall_us"] * 1000,
        })
        self.assertTrue(timing["spans"])

    def test_concurrent_wasm_builds_publish_each_chunk_once(self):
        app = self.work / "app"
        shutil.copytree(ROOT / "tests/wasm/fixtures/layered", app)

        def build(output):
            return self.invoke("build", str(app), "--release", "--target=wasm32-unknown-unknown",
                               "--wasm-chunks=layered", "-o", output, KEEL_DEBUG_WASM_CACHE="1",
                               KEEL_NOOP_FASTPATH="0").stderr.splitlines()

        with ThreadPoolExecutor(max_workers=2) as executor:
            logs = list(executor.map(build, ("out-a", "out-b")))
        for package in ("std.json", "scores"):
            self.assertEqual(sum(log.count(f"[wasm-cache] miss {package}") for log in logs), 1, logs)
            self.assertEqual(sum(log.count(f"[wasm-cache] hit {package}") for log in logs), 1, logs)

    def test_cache_verify_enforces_wire_ratchet(self):
        lock = ROOT / "contracts/wire_ratchet.lock"
        candidate = self.work / "wire-candidate.lock"
        original = lock.read_text()
        verify = ("cache", "verify", "--wire-ratchet-lock", str(lock),
                  "--wire-ratchet-candidate", str(candidate))
        candidate.write_text(original)
        self.invoke(*verify)
        candidate.write_text(original + "0x0107 mir_op NewOpcode 1007 core active\n")
        rejected = self.invoke(*verify, status=2)
        self.assertIn("wire ratchet violation 106", rejected.stderr)
        self.invoke(*verify, "--update-wire-ratchet")
        candidate.write_text(original.replace("ConstInt 1001", "ConstInt 1010"))
        rejected = self.invoke(*verify, "--update-wire-ratchet", status=2)
        self.assertIn("wire ratchet violation 103", rejected.stderr)

    def test_cache_gc_audits_retained_action_roots(self):
        def cached(area, digest, data):
            path = self.work / "global" / area / digest[:2] / digest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return path

        digest = "a" * 64
        blob = cached("cas", digest, b"data")
        orphan = cached("cas", "b" * 64, b"orphan")
        record = f"keel.action.v2\n-\t-\n{digest}\tartifact\t4\n".encode()
        cached("ac", "c" * 64, record)
        for old in (blob, orphan):
            os.utime(old, (1000000000, 1000000000))

        result = self.invoke("cache", "gc", "--max-age=1m", "--json")
        audit = json.loads(result.stdout)
        self.assertEqual(audit["total_bytes"], len(record) + 4)
        self.assertEqual(audit["pinned_inode_bytes"], 4)
        self.assertEqual(audit["cas_count"], 1)
        self.assertTrue(blob.is_file())
        self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
