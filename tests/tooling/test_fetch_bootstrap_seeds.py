import hashlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/fetch_bootstrap_seeds.py"


def metadata(prefix, name, data):
    return (f"{prefix}_file={name}\n{prefix}_bytes={len(data)}\n"
            f"{prefix}_sha256={hashlib.sha256(data).hexdigest()}\n")


class FetchSeedsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.manifest = self.root / "manifest" / "SEED_MANIFEST.txt"
        self.manifest.parent.mkdir()
        self.data = {"stage1_seed.kir": b"seed-kir", "stage1_seed.bc": b"seed-bc"}
        for name, data in self.data.items():
            (self.assets / name).write_bytes(data)
        self.manifest.write_text("seed_tag=test-v1\nseed_url_template=https://example.invalid/{tag}/{filename}\n" +
                                 metadata("seed", "stage1_seed.kir", self.data["stage1_seed.kir"]) +
                                 metadata("bitcode", "stage1_seed.bc", self.data["stage1_seed.bc"]))
        self.env = os.environ.copy()
        for key in ("KOVA_SEED_DIR", "KOVA_SEED_BASE_URL", "KEEL_GLOBAL_CACHE_DIR"):
            self.env.pop(key, None)
        self.env["KEEL_GLOBAL_CACHE_DIR"] = str(self.root / "cache")
        self.env["KOVA_SEED_BASE_URL"] = self.assets.as_uri()

    def run_fetch(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), "--manifest", str(self.manifest), *args],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def test_fetch_and_cache_hit(self):
        directory = Path(self.run_fetch().stdout.strip())
        self.assertEqual((directory / "stage1_seed.bc").read_bytes(), self.data["stage1_seed.bc"])
        self.env["KOVA_SEED_BASE_URL"] = "http://127.0.0.1:1"
        self.assertEqual(Path(self.run_fetch().stdout.strip()), directory)

    def test_corrupt_cached_seed_fails_without_redownload(self):
        directory = Path(self.run_fetch().stdout.strip())
        (directory / "stage1_seed.kir").write_bytes(b"corrupt")
        self.assertIn("verification failed", self.run_fetch(ok=False).stderr)
        self.assertEqual((directory / "stage1_seed.kir").read_bytes(), b"corrupt")

    def test_bad_digest_does_not_poison_cache(self):
        (self.assets / "stage1_seed.kir").write_bytes(b"x" * len(self.data["stage1_seed.kir"]))
        self.assertIn("verification failed", self.run_fetch(ok=False).stderr)
        self.assertEqual(list((self.root / "cache/seeds/test-v1").iterdir()), [])

    def test_bad_size_does_not_poison_cache(self):
        (self.assets / "stage1_seed.kir").write_bytes(b"wrong size")
        self.assertIn("verification failed", self.run_fetch(ok=False).stderr)
        self.assertEqual(list((self.root / "cache/seeds/test-v1").iterdir()), [])

    def test_offline_directory_makes_no_requests(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            requests = 0
            def do_GET(self):
                type(self).requests += 1
                self.send_error(500)
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env["KOVA_SEED_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        self.env["KOVA_SEED_DIR"] = str(self.assets)
        self.run_fetch()
        self.assertEqual(Handler.requests, 0)

    def test_optional_runtime_seed(self):
        data = b"runtime bitcode"
        (self.assets / "kova_rt_seed.bc").write_bytes(data)
        with self.manifest.open("a") as stream:
            stream.write(metadata("rt_bitcode", "kova_rt_seed.bc", data))
        paths = json.loads(self.run_fetch("--seed-dir", str(self.assets), "--verify-only", "--format", "json").stdout)
        self.assertEqual(paths["rt_bitcode"], str((self.assets / "kova_rt_seed.bc").resolve()))
        snapshot = self.root / "build" / "verified-rt.bc"
        self.run_fetch("--verify-file", str(self.assets / "kova_rt_seed.bc"), "--kind", "rt_bitcode", "--output", str(snapshot))
        self.assertEqual(snapshot.read_bytes(), data)
        (self.assets / "kova_rt_seed.bc").write_bytes(b"bad")
        self.run_fetch("--seed-dir", str(self.assets), "--verify-only", ok=False)
        self.run_fetch("--verify-file", str(self.assets / "kova_rt_seed.bc"), "--kind", "rt_bitcode", "--output", str(snapshot), ok=False)
        self.assertFalse(snapshot.exists())

    def test_renamed_manifest_assets_are_returned(self):
        for old, new in (("stage1_seed.kir", "renamed.kir"), ("stage1_seed.bc", "renamed.bc")):
            (self.assets / old).rename(self.assets / new)
            self.manifest.write_text(self.manifest.read_text().replace(old, new))
        (self.assets / "stage1_seed.bc").write_bytes(b"stale")
        paths = json.loads(self.run_fetch("--seed-dir", str(self.assets), "--format", "json").stdout)
        self.assertEqual(paths, {"bitcode": str((self.assets / "renamed.bc").resolve()),
                                 "kir": str((self.assets / "renamed.kir").resolve())})

    def test_verify_file_snapshot_rejects_tampering(self):
        source = self.assets / "stage1_seed.bc"
        snapshot = self.root / "build" / "verified.bc"
        self.run_fetch("--verify-file", str(source), "--output", str(snapshot))
        self.assertEqual(snapshot.read_bytes(), self.data["stage1_seed.bc"])
        source.write_bytes(b"x" * len(self.data["stage1_seed.bc"]))
        self.assertIn("verification failed", self.run_fetch(
            "--verify-file", str(source), "--output", str(snapshot), ok=False).stderr)
        self.assertFalse(snapshot.exists())
        self.run_fetch("--verify-file", str(source), ok=False)

    def test_candidate_manifest_pin_verifies_snapshot(self):
        candidate = self.root / "candidate.bc"
        data = b"new candidate bitcode"
        candidate.write_bytes(data)
        snapshot = self.root / "build" / "verified.bc"
        self.assertIn("verification failed", self.run_fetch(
            "--verify-file", str(candidate), "--output", str(snapshot), ok=False).stderr)
        self.manifest.write_text(
            "seed_tag=test-v1\n" +
            metadata("seed", "stage1_seed.kir", self.data["stage1_seed.kir"]) +
            metadata("bitcode", "stage1_seed.bc", data))
        self.run_fetch("--verify-file", str(candidate), "--output", str(snapshot))
        self.assertEqual(snapshot.read_bytes(), data)
        candidate.write_bytes(b"x" * len(data))
        self.assertIn("verification failed", self.run_fetch(
            "--verify-file", str(candidate), "--output", str(snapshot), ok=False).stderr)
        self.assertFalse(snapshot.exists())

    def test_actual_manifest_matches_tracked_seeds(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        from fetch_bootstrap_seeds import manifest_fields, seed_specs
        manifest = ROOT / "bootstrap/SEED_MANIFEST.txt"
        fields = manifest_fields(manifest)
        specs = seed_specs(fields)
        if not all((manifest.parent / name).is_file() for name, _, _ in specs):
            self.skipTest("tracked seed assets are absent")
        command = [sys.executable, str(SCRIPT), "--manifest", str(manifest),
                   "--seed-dir", str(manifest.parent), "--verify-only"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
