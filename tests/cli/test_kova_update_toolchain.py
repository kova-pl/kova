#! verify_cmd: python3 -B -m unittest tests/cli/test_kova_update_toolchain.py && git diff --check
"""Offline and mock-server coverage for ``kova update``."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "local-dev" / "kova"))


def make_archive(directory: Path) -> tuple[Path, str]:
    payload = directory / "toolchain" / "bin" / "kova"
    payload.parent.mkdir(parents=True)
    payload.write_text("mock toolchain\n", encoding="utf-8")
    archive = directory / "toolchain.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(payload.parent.parent, arcname="toolchain")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def make_zip_archive(directory: Path) -> tuple[Path, str]:
    payload = directory / "zip-toolchain" / "bin" / "kova"
    payload.parent.mkdir(parents=True)
    payload.write_text("mock zip toolchain\n", encoding="utf-8")
    archive = directory / "toolchain.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.write(payload, "toolchain/bin/kova")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def run_update(project: Path, cache: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    command = [
        str(KOVA),
        "update",
        "--project",
        str(project),
        "--cache-dir",
        str(cache),
        "--target",
        "test-target",
        "--json",
        *extra,
    ]
    return subprocess.run(command, text=True, capture_output=True, check=False)


@unittest.skipUnless(KOVA.is_file(), "requires a built kova executable")
class ToolchainUpdateTest(unittest.TestCase):
    def test_offline_archive_uses_toolchain_pin_and_verifies_sha256(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text(
                'Mod {name: "app", version: "0.1.0", toolchain: "v0.5.x"}\n',
                encoding="utf-8",
            )
            archive, digest = make_archive(root)
            result = run_update(
                project,
                root / "cache",
                "--offline",
                "--archive",
                str(archive),
                "--sha256",
                digest,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"version":"v0.5.x"', result.stdout)
            self.assertTrue((root / "cache" / "v0.5.x" / "test-target" / "toolchain" / "bin" / "kova").is_file())
            current = json.loads((root / "cache" / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(current["version"], "v0.5.x")
            self.assertEqual(current["channel"], "release")
            selected = run_update(project, root / "cache", "--offline")
            self.assertEqual(selected.returncode, 0, selected.stderr)
            self.assertIn('"path":', selected.stdout)

    def test_zip_archive_extracts_with_zip_tool(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_zip_archive(root)
            result = run_update(project, root / "cache", "--offline", "--archive", str(archive), "--sha256", digest)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "cache" / "v0.5.0" / "test-target" / "toolchain" / "bin" / "kova").is_file())

    def test_mock_release_metadata_downloads_and_verifies_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path == "/release":
                        body = json.dumps(
                            {
                                "tag_name": "v0.5.2",
                                "assets": [
                                    {
                                        "name": "kova-linux-arm64.tar.gz",
                                        "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/wrong.tar.gz",
                                        "digest": "sha256:" + "0" * 64,
                                    },
                                    {
                                        "name": "kova-test-target.tar.gz",
                                        "archive_url": f"http://127.0.0.1:{self.server.server_port}/toolchain.tar.gz",
                                        "digest": f"sha256:{digest}",
                                    }
                                ],
                            }
                        ).encode()
                    elif self.path == "/toolchain.tar.gz":
                        body = archive.read_bytes()
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--metadata-url",
                    f"http://127.0.0.1:{server.server_port}/release",
                    "--sha256",
                    digest,
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"version":"v0.5.2"', result.stdout)
            selected = run_update(project, root / "cache", "--offline")
            self.assertEqual(selected.returncode, 0, selected.stderr)
            self.assertIn('"version":"v0.5.2"', selected.stdout)

    def test_ghcr_uses_matching_layer_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            layer_digest = digest
            config_digest = "1" * 64

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path.endswith("/manifests/v0.5.0"):
                        body = json.dumps({
                            "config": {"digest": f"sha256:{config_digest}"},
                            "layers": [
                                {"digest": "sha256:" + "2" * 64, "title": "linux-arm64"},
                                {"digest": f"sha256:{layer_digest}", "title": "test-target"},
                            ],
                        }).encode()
                    elif self.path.endswith(f"/blobs/sha256:{layer_digest}"):
                        body = archive.read_bytes()
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--source",
                    "ghcr",
                    "--base-url",
                    f"http://127.0.0.1:{server.server_port}",
                    "--version",
                    "v0.5.0",
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "cache" / "v0.5.0" / "test-target" / "toolchain" / "bin" / "kova").is_file())

    def test_ghcr_rejects_missing_target_layer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path.endswith("/manifests/v0.5.0"):
                        body = json.dumps({
                            "layers": [{"digest": "sha256:" + "2" * 64, "title": "linux-arm64"}],
                        }).encode()
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--source",
                    "ghcr",
                    "--base-url",
                    f"http://127.0.0.1:{server.server_port}",
                    "--version",
                    "v0.5.0",
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("target layer not found", result.stderr)

    def test_json_output_escapes_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            escaped_target = 'target"\\line\n'
            result = run_update(
                project,
                root / "cache",
                "--target",
                escaped_target,
                "--offline",
                "--archive",
                str(archive),
                "--sha256",
                digest,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["target"], escaped_target)

    def test_digest_mismatch_does_not_extract_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, _digest = make_archive(root)
            result = run_update(
                project,
                root / "cache",
                "--offline",
                "--archive",
                str(archive),
                "--sha256",
                "0" * 64,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SHA-256 mismatch", result.stderr)
            self.assertFalse((root / "cache" / "v0.5.0" / "test-target" / "toolchain").exists())

    def test_offline_current_marker_must_match_exact_selector(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text(
                'Mod {name: "app", version: "0.1.0", toolchain: "v0.5.0"}\n',
                encoding="utf-8",
            )
            cache = root / "cache"
            cache.mkdir()
            (cache / "current.json").write_text(
                json.dumps({"version": "v0.5.2", "target": "test-target", "path": str(root / "toolchain")}),
                encoding="utf-8",
            )
            result = run_update(project, cache, "--offline")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--offline requires --archive FILE", result.stderr)

    def test_offline_legacy_release_marker_reuses_current_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text(
                'Mod {name: "app", version: "0.1.0", toolchain: "v0.5.0"}\n',
                encoding="utf-8",
            )
            cache = root / "cache"
            cache.mkdir()
            (cache / "current.json").write_text(
                json.dumps({
                    "version": "v0.5.0",
                    "target": "test-target",
                    "path": str(root / "release-toolchain"),
                }),
                encoding="utf-8",
            )

            result = run_update(project, cache, "--offline")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"version":"v0.5.0"', result.stdout)

    def test_offline_nightly_channel_reuses_current_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text(
                'Mod {name: "app", version: "0.1.0"}\n',
                encoding="utf-8",
            )
            cache = root / "cache"
            cache.mkdir()
            (cache / "current.json").write_text(
                json.dumps({
                    "version": "nightly-2026-12-22",
                    "target": "test-target",
                    "channel": "nightly",
                    "path": str(root / "toolchain"),
                }),
                encoding="utf-8",
            )

            result = run_update(project, cache, "--channel", "nightly", "--offline")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"version":"nightly-2026-12-22"', result.stdout)

    def test_offline_nightly_channel_does_not_reuse_release_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text(
                'Mod {name: "app", version: "0.1.0"}\n',
                encoding="utf-8",
            )
            cache = root / "cache"
            cache.mkdir()
            (cache / "v0.5.0").mkdir()
            (cache / "v0.5.0" / "test-target.json").write_text(
                json.dumps({
                    "version": "v0.5.0",
                    "target": "test-target",
                    "channel": "release",
                    "path": str(root / "release-toolchain"),
                }),
                encoding="utf-8",
            )

            result = run_update(project, cache, "--channel", "nightly", "--offline")

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--offline requires --archive FILE", result.stderr)


if __name__ == "__main__":
    unittest.main()
