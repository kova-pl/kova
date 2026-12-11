import hashlib
import http.server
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
        self.run_fetch("--seed-dir", str(self.assets), "--verify-only")
        (self.assets / "kova_rt_seed.bc").write_bytes(b"bad")
        self.run_fetch("--seed-dir", str(self.assets), "--verify-only", ok=False)

    def test_actual_manifest_matches_tracked_seeds(self):
        command = [sys.executable, str(SCRIPT), "--manifest", str(ROOT / "bootstrap/SEED_MANIFEST.txt")]
        if (ROOT / "bootstrap/stage1_seed.bc").is_file() and (ROOT / "bootstrap/stage1_seed.kir").is_file():
            command += ["--seed-dir", str(ROOT / "bootstrap"), "--verify-only"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
