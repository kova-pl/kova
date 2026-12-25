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
        self.data = {"stage1_seed.cbpir": b"seed-cbpir", "stage1_seed.bc": b"seed-bc"}
        for name, data in self.data.items():
            (self.assets / name).write_bytes(data)
        self.manifest.write_text("seed_tag=test-v1\nseed_url_template=https://example.invalid/{tag}/{filename}\n" +
                                 metadata("cbpir", "stage1_seed.cbpir", self.data["stage1_seed.cbpir"]) +
                                 metadata("bitcode", "stage1_seed.bc", self.data["stage1_seed.bc"]))
        self.env = os.environ.copy()
        for key in (
            "KOVA_BOOTSTRAP_SEED_DIR",
            "KOVA_SEED_DIR",
            "KOVA_SEED_BASE_URL",
            "KEEL_GLOBAL_CACHE_DIR",
            "GH_TOKEN",
            "GITHUB_TOKEN",
        ):
            self.env.pop(key, None)
        self.env["KEEL_GLOBAL_CACHE_DIR"] = str(self.root / "cache")
        self.env["KOVA_SEED_BASE_URL"] = self.assets.as_uri()
        self.env["KOVA_SEED_RETRY_DELAY"] = "0"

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
        (directory / "stage1_seed.cbpir").write_bytes(b"corrupt")
        self.assertIn("verification failed", self.run_fetch(ok=False).stderr)
        self.assertEqual((directory / "stage1_seed.cbpir").read_bytes(), b"corrupt")

    def test_bad_digest_does_not_poison_cache(self):
        (self.assets / "stage1_seed.cbpir").write_bytes(b"x" * len(self.data["stage1_seed.cbpir"]))
        self.assertIn("verification failed", self.run_fetch(ok=False).stderr)
        self.assertEqual(list((self.root / "cache/seeds/test-v1").iterdir()), [])

    def test_bad_size_does_not_poison_cache(self):
        (self.assets / "stage1_seed.cbpir").write_bytes(b"wrong size")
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

        self.env.pop("KOVA_SEED_DIR", None)
        self.env["KOVA_BOOTSTRAP_SEED_DIR"] = str(self.assets)
        self.env.pop("HOME", None)
        self.env.pop("USERPROFILE", None)
        self.run_fetch()
        self.assertEqual(Handler.requests, 0)

    def test_sha256_bootstrap_seeds_cache_makes_no_requests(self):
        fake_home = self.root / "home"
        digest = hashlib.sha256(self.data["stage1_seed.bc"]).hexdigest()
        sha_dir = fake_home / ".cache" / "kova" / "bootstrap-seeds" / digest
        sha_dir.mkdir(parents=True)
        for name, data in self.data.items():
            (sha_dir / name).write_bytes(data)
        self.env["HOME"] = str(fake_home)
        self.env["USERPROFILE"] = str(fake_home)
        self.env["KOVA_SEED_BASE_URL"] = "http://127.0.0.1:1"
        resolved = Path(self.run_fetch().stdout.strip())
        self.assertEqual(resolved, sha_dir.resolve())

    def test_transient_http_error_retries_and_succeeds(self):
        payloads = self.data
        class FlakyHandler(http.server.BaseHTTPRequestHandler):
            attempts = {}
            def do_GET(self):
                name = self.path.lstrip("/")
                count = type(self).attempts.get(name, 0) + 1
                type(self).attempts[name] = count
                if count == 1:
                    self.send_error(503)
                    return
                body = payloads[name]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env["KOVA_SEED_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        directory = Path(self.run_fetch().stdout.strip())
        self.assertEqual((directory / "stage1_seed.bc").read_bytes(), self.data["stage1_seed.bc"])
        self.assertEqual(FlakyHandler.attempts["stage1_seed.bc"], 2)
        self.assertEqual(FlakyHandler.attempts["stage1_seed.cbpir"], 2)

    def test_permanent_http_404_fails_without_retry(self):
        class MissingHandler(http.server.BaseHTTPRequestHandler):
            requests = 0
            def do_GET(self):
                type(self).requests += 1
                self.send_error(404)
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MissingHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env["KOVA_SEED_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        self.run_fetch(ok=False)
        self.assertEqual(MissingHandler.requests, 1)

    def test_optional_runtime_seed(self):
        data = b"runtime bitcode"
        (self.assets / "kova_rt_seed.bc").write_bytes(data)
        with self.manifest.open("a") as stream:
            stream.write(metadata("rt_bitcode", "kova_rt_seed.bc", data))
        self.run_fetch("--seed-dir", str(self.assets), "--verify-only")
        (self.assets / "kova_rt_seed.bc").write_bytes(b"bad")
        self.run_fetch("--seed-dir", str(self.assets), "--verify-only", ok=False)

    def test_renamed_manifest_assets_are_returned(self):
        for old, new in (("stage1_seed.cbpir", "renamed.cbpir"), ("stage1_seed.bc", "renamed.bc")):
            (self.assets / old).rename(self.assets / new)
            self.manifest.write_text(self.manifest.read_text().replace(old, new))
        (self.assets / "stage1_seed.bc").write_bytes(b"stale")
        paths = json.loads(self.run_fetch("--seed-dir", str(self.assets), "--format", "json").stdout)
        self.assertEqual(paths, {"bitcode": str((self.assets / "renamed.bc").resolve()),
                                 "cbpir": str((self.assets / "renamed.cbpir").resolve())})

    def test_legacy_seed_manifest_falls_back_to_cbpir_output(self):
        manifest = self.manifest.read_text().replace("cbpir_", "seed_")
        self.manifest.write_text(manifest)
        paths = json.loads(self.run_fetch("--seed-dir", str(self.assets), "--format", "json").stdout)
        self.assertEqual(paths["cbpir"], str((self.assets / "stage1_seed.cbpir").resolve()))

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
            metadata("cbpir", "stage1_seed.cbpir", self.data["stage1_seed.cbpir"]) +
            metadata("bitcode", "stage1_seed.bc", data))
        self.run_fetch("--verify-file", str(candidate), "--output", str(snapshot))
        self.assertEqual(snapshot.read_bytes(), data)
        candidate.write_bytes(b"x" * len(data))
        self.assertIn("verification failed", self.run_fetch(
            "--verify-file", str(candidate), "--output", str(snapshot), ok=False).stderr)
        self.assertFalse(snapshot.exists())

    def test_actual_manifest_metadata_is_valid_and_published(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        from fetch_bootstrap_seeds import manifest_fields, seed_specs
        manifest = ROOT / "bootstrap/SEED_MANIFEST.txt"
        fields = manifest_fields(manifest)
        specs = seed_specs(fields)
        self.assertEqual(fields.get("release_status"), "published")
        self.assertIn("{tag}", fields.get("seed_url_template", ""))
        self.assertIn("{filename}", fields.get("seed_url_template", ""))
        self.assertGreaterEqual(len(specs), 2)
        if all((manifest.parent / name).is_file() for name, _, _ in specs):
            command = [sys.executable, str(SCRIPT), "--manifest", str(manifest),
                       "--seed-dir", str(manifest.parent), "--verify-only"]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
